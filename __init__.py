"""明日方舟陪玩插件 —— 宿主接线层（**纯路由**）。

本文件只允许做五件事（``docs/01-architecture.md`` §5.1）：

  ① ``@neko_plugin`` 类声明与 ``__init__`` 里存引用；
  ② 三个 lifecycle 钩子（构造 / 销毁 / **配置热更新**，**永不抛错**——钩子抛错会被宿主判
     ``startup-failed``；``config_change`` 抛错还会被宿主**回滚配置**）；
  ③ 每个 entry 一行转调 ``CompanionService``；
  ④ ``Outcome → Ok/Err`` 的固定映射（:meth:`_reply`，全文件唯一一处）；
  ⑤ 配置读取（``startup`` 读一次；``config_change`` **直接用宿主传入的 ``new_config``**，
     不再走 IPC 重读，见 :meth:`on_config_change`）。

**禁止**：故障归因 ``if``、用户文案字符串、``ctypes``、``EngineError`` 之外的业务 ``except``。
判据很硬：这里出现的每一个中文字符串都只应该是"服务层没起来"这类**接线级**兜底；
任何"因为 A 所以 B"的判断都属于 service，不属于本文件。

``engine_root``（= ``data_path("maa")`` 的绝对路径）**只进日志，不进 entry 的 ``data``**：
``data`` 是模型读得到的地方，绝对路径会带出用户名与目录结构（A1898 ②）。
用户要"把引擎包放哪"这句话由 service 的错误文案负责说（``render_error`` 的 ``engine_root``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

from plugin.sdk.plugin import (
    Err,
    NekoPluginBase,
    Ok,
    SdkError,
    lifecycle,
    llm_tool,
    neko_plugin,
    plugin_entry,
    ui,
    unwrap_or,
)

from .companion import CompanionService
from .companion.knowledge import KnowledgeBase, looks_like_stage_code
from .companion.logic import CompanionLogic
from .companion.sanitize import PATH_PLACEHOLDER, sanitize_maa_text, trace_safe
from .companion.service import (
    STATE_LABEL,
    normalize_operator_names,
    parse_inline_limit_bytes,
    resolve_connect_params,
)
from .maa.errors import EngineError
from .maa.provision import KNOWN_RELEASES, platform_key
from .maa.runtime import MaaRuntime

logger = logging.getLogger(__name__)
trace_logger = logging.getLogger("arknights_plugin.trace")
# 宿主默认插件文件 handler 只收 INFO+；发 DEBUG 会让开关打开后仍看不到日志。
trace_logger.setLevel(logging.INFO)
_KNOWLEDGE: Final = KnowledgeBase.load_default()

_MUST_CALL_FIRST: Final = (
    "回答任何关于当前画面、账号状态或关卡进度的问题之前，必须先调用本工具并拿到返回，"
    "不得凭记忆或游戏常识回答；工具返回“未接入”就如实说不知道。"
)

# --- store 键（缓存口径与旧版一致，便于老用户升级后仍有记忆） ---
STORE_OPERATORS: Final = "operators_cache"
STORE_DEPOT: Final = "depot_cache"
STORE_LAST_STAGE: Final = "last_stage"

# --- 入口超时预算（秒） ---
# 取值口径见 docs/01-architecture.md §5.2：宿主 [plugin_runtime].timeout 上限 300；
# 280 是"贴着 300 留余量"，非引用值。
TIMEOUT_CAPTURE: Final = 30
TIMEOUT_RECOGNIZE: Final = 60
TIMEOUT_RECONNECT: Final = 45
TIMEOUT_REPAIR: Final = 280

# --- 引擎自身的两个超时（秒）---
# 这两个数不属于"入口预算"，它们是 `MaaRuntime` 的**内部**超时，但决定用户体感：
#
# * `LOAD_TIMEOUT`：`dlopen` + `AsstLoadResource` + `AsstCreateEx` 的整体上限。远端/被杀软
#   扫的机器上 20s 会假失败（引擎其实在装），60s 与"装载单飞"配套（同一时刻只有一条
#   `maa-load` 线程，超时只是**放弃等待**，线程继续跑完就落 LOADED）；
# * `CONNECT_TIMEOUT`：一次 `AsstAsyncConnect` 的上限。15s 是"真连上但回执慢"与"端口填错
#   要尽快说"之间的折中；30s 只会把"端口填错"变成半分钟黑屏。
#
# 之所以在**接线层**显式传而不是全指望 runtime 默认值：这两个数是产品口径，不是实现细节，
# 写在这里读代码的人一眼能看到；`MaaRuntime` 的默认值与之保持一致（两边同时改）。
LOAD_TIMEOUT: Final = 60.0
CONNECT_TIMEOUT: Final = 15.0

# 装载落定的**追加等待**上限（秒），见 :meth:`_settle_load`。
#
# 为什么不是 0（不等）：`LOAD_TIMEOUT` 到了只是"放弃等待"，线程还在跑。不等就等于把
# "装好了但没连"留给用户手动点修复 —— 那正是 A1898 ⑦ 要收的口子。
# 为什么不是 None（无限等）：驱动协程会被一次永不返回的等待挂住，而且关停时
# `_cancel_driver` 的取消传不进去（驱动停不下来 = 关停顺序全乱）。
# 120 = 60s（首次装载上限）再给一倍余量：杀软首扫 / 慢盘上 60s 明显不够，
# 但超过两分钟基本是"卡死"而不是"慢"，那时该由状态（unpacked + load_inflight）
# 让用户看见，而不是让协程继续傻等。
LOAD_SETTLE_BUDGET: Final = 120.0

# --- 生命周期预算（秒）---
# 宿主 per-plugin 优雅关停预算 1.5s（host.py:2410-2423），而**钩子内部没有任何超时**
# —— 也就是说"钩子跑了多久"直接吃宿主预算。总预算由 cancel_download + destroy + 0.2s 余量派生。
# 超闸只记 warning 并返回 Ok（钩子永不抛错）。
CANCEL_GRACE: Final = 0.3
DESTROY_TIMEOUT: Final = 0.4
SHUTDOWN_BUDGET: Final = round(CANCEL_GRACE + DESTROY_TIMEOUT + 0.2, 6)
# 配置 IPC 的读超时。startup 钩子里只剩这一件 I/O，冷盘时它决定钩子墙钟。
CONFIG_DUMP_TIMEOUT: Final = 3.0
# ``ctx.images.upload`` 的超时（秒）。宿主默认 3s **含解码**，大图（1~2 MiB 的 PNG）
# 在慢盘/软解压机器上会擦线超时 → 表现成"明明能上传，插件却总走落盘降级"（A1898 ⑦）。
# 10s 是"够解码 + 不把入口拖死"的折中；上传失败只降级不报错，所以宁可给宽一点。
UPLOAD_TIMEOUT: Final = 10.0

# 允许从配置里读的键（白名单：配置是外部输入，不整包透传）。
# 后两个键（连接配置名 / 连接 extras）由 `CompanionService.handle_reconnect()` 与
# `_connect_quietly()` 共同使用，解析规则只有一份：`companion.service.resolve_connect_params`。
_CONFIG_KEYS: Final = (
    "adb_address",
    "adb_path",
    "adb_connect_config",
    "adb_connect_extras",
    "verbose_diagnostics",
    "debug_trace",
    "max_inline_image_mb",
    "use_env_proxy",
    "kb_mirror_urls",
)

# ``boot_error`` 的**总**长度预算（含 ``"<类名>: "`` 前缀，不是只算摘要）。
# 类名必须算进来：否则 ``"CompanionServiceInitError: " + 160 字摘要`` 能到 190+，
# 而 :meth:`ArknightsNekoCompanion._boot` 的注释说的是 160 —— 注释与实际不符本身
# 就是下一轮复审的入口。
_BOOT_ERROR_LIMIT: Final = 160


class _StoreBridge:
    """把 ``self.store``（返回 ``Result``）桥接成普通 async KV。

    为什么需要这层：``store.get`` 返回的是 ``Result`` 包装，业务层不该知道 SDK 的结果类型。
    """

    __slots__ = ("_store",)

    def __init__(self, plugin_store: Any) -> None:
        self._store = plugin_store

    async def get(self, key: str, default: Any = None) -> Any:
        if self._store is None:
            return default
        return unwrap_or(await self._store.get(key), default)

    async def set(self, key: str, value: Any) -> None:
        if self._store is None:
            return
        unwrap_or(await self._store.set(key, value), None)


@neko_plugin
class ArknightsNekoCompanion(NekoPluginBase):
    """明日方舟陪玩插件（plugin_id = ``arknights_plugin``）。"""

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._runtime: MaaRuntime | None = None
        self._service: CompanionService | None = None
        self._config: dict[str, Any] = {}
        self._store = _StoreBridge(getattr(self, "store", None))
        # 驱动协程（``_bootstrap_and_connect``）的引用。**必须持引用**：事件循环对 task 只持
        # 弱引用，不存就可能被 GC 掉（表现是"引导跑到一半就没了"）；关停时也要能取消它。
        self._driver_task: asyncio.Task[None] | None = None
        # 引导闸：只在事件循环线程上写（单写者），所以不需要锁。
        self._booted = False
        self._config_ready = False
        # 最近一次引导失败的**结构化**原因（`类型: 摘要`，总长 ≤ `_BOOT_ERROR_LIMIT`）。
        # 生成规则只有一处（:func:`_describe_boot_failure`）：OSError 族只出 errno/winerror
        # 数字，其余走 `sanitize_maa_text`（先折叠路径、后截断），摘要为空时退成类名。
        # 这是**纵深防御**：当前引导路径上没有任何一处会抛带绝对路径的异常，
        # 但 `data` 是模型读得到的地方，将来谁加一句 open()/mkdir() 就轮到它兜。
        # 用途只有一个：`arknights_status` 在 service 没起来时仍能说出"卡在哪"，
        # 而不是回那句"引擎还没准备好" —— 后者把"构造失败"和"还没开始"混为一谈。
        # **它是 data 字段，不是文案**：不许拼进聊天文本（那里只有猫娘的话）。
        self._boot_error: str | None = None

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    @lifecycle(id="startup")
    async def on_startup(self, **_: Any) -> Any:
        """**只读配置**，不构造 runtime/service、不引导。

        为什么把引导从这里挪走：宿主把 ``startup`` 跑在一次性的 ``asyncio.run()`` 里
        （``host.py:1327``），钩子一返回就取消剩余任务并关循环。原先在这里
        ``create_task`` 起的下载任务**必然在第一秒被取消**，落 ``absent`` + ``cancelled``。
        真正的引导点改成 :meth:`_on_command_loop_start`（常驻循环，``host.py:1571-1592``），
        入口侧再用 :meth:`_ensure_bootstrapped` 兜底（老宿主上钩子不存在时仍然能用）。

        **永不抛错**：钩子抛错会被宿主判 ``startup-failed``；所有失败都收敛成
        ``state`` + ``last_error``，由 ``arknights_status`` 呈现。
        """
        try:
            config = await self._read_config()
            if config is None:
                # **读失败不固化** ``_config_ready``（A1898 ③）：下发成 True 之后
                # ``_boot_steps`` 就再也不会重读，``{}`` 会被固化成"用户什么都没配"，
                # 于是 ``adb_address`` 变空、重连回"没告诉我地址"—— 而根因只是一次 IPC 抖动。
                # 保持 False，下一次入口（:meth:`_boot_steps`）会再试一次。
                logger.warning(
                    "config unreadable at startup; keeping current values (%s keys) "
                    "and retrying on the next entry",
                    len(self._config),
                )
            else:
                self._config = config
                self._config_ready = True
        except Exception:  # noqa: BLE001 - 钩子绝不能把异常交给宿主
            logger.exception("config read failed at startup; plugin stays degraded")
        return Ok(self._startup_data())

    async def _on_command_loop_start(self) -> None:
        """宿主常驻命令循环启动时被 await（``host.py:1571-1592``，SDK 未公开声明）。

        这是**唯一**能在长命循环里挂东西的官方挂载点（宿主内置插件也在用）。
        纪律有两条，缺一条就等于把这个钩子变成新的启动超时源：

        * **只 ``create_task`` 后立即 return**：它 await 期间 downlink 还没就绪
          （``host.py:1585-1592``），耗时会直接拖住整个插件上行；
        * **永不抛错**：宿主虽然有 ``except``，但异常日志会把"配置/磁盘"类问题
          伪装成钩子自身故障。
        """
        try:
            await self._boot()
        except Exception:  # noqa: BLE001 - 钩子抛错只会换一个更差的失败模式
            logger.exception("boot on command loop failed; plugin stays degraded")

    @lifecycle(id="config_change")
    async def on_config_change(
        self,
        old_config: Any = None,
        new_config: Any = None,
        mode: str = "temporary",
        **_: Any,
    ) -> Any:
        """宿主热更新配置：**直接用宿主递过来的 ``new_config``**（``host.py:1103`` 以关键字调用）。

        这一钩子解决的是"A1865 ③"：旧版只在 ``startup`` 读一次配置，于是在插件设置页改了
        ``adb_address`` 之后，``arknights_reconnect`` 仍然拿旧值去连 —— 用户会认为"改了没用"。

        四条纪律：

        * **不重读 IPC**（A1898 ③）：宿主已经把**深合并后的** ``_effective_config`` 放在
          ``new_config`` 里递进来了，再 ``config.dump()`` 一次是白吃一次 IPC —— 而且
          ``dump()`` 失败时旧实现会拿 ``{}`` 把整份配置清空（用户所有设置一起丢）；
        * **永不抛错**：handler 抛错宿主会**回滚配置**并把本次更新判失败
          （``host.py:764-770``）；一次磁盘抖动不该让用户刚改的设置被撤销；
        * **只换配置，不重建**：runtime / service 都不重建。``adb_*`` 与两个派生配置
          （``verbose_diagnostics`` / ``max_inline_image_mb``）在 service 侧都是**现读**
          ``config_get()`` 的（``CompanionService._verbose_now`` / ``._inline_limit_bytes``），
          所以这里改一次 ``self._config`` 就全线生效；重建 service 反而会丢掉
          ``_last_push_key`` 这类节流状态；
        * **不承诺落盘**：``mode="permanent"`` 的持久化宿主还没实现（``host.py:775-792``
          直接回 ``permanent_not_implemented``），我们只回报"这个进程里已生效"。

        **``new_config`` 是深合并结果，不是增量**：整体删掉的键**不会**从 ``new_config``
        里消失（宿主把 manifest 默认值、用户配置、本次增量合在一起），所以"删掉一个配置项"
        这种改动**只能靠重载插件**（进程重启 → ``startup`` 重读）。README 的配置段写明这条。

        ``old_config`` / ``new_config`` / ``mode`` 是按宿主签名收下的：宿主**以关键字**传入，
        少一个参数就直接 ``TypeError``（那会被宿主记成 handler 失败并回滚配置）。
        """
        applied = False
        try:
            if isinstance(new_config, Mapping):
                incoming = _config_from_dump(new_config)
                if not incoming and self._config:
                    # 空表 + 我们手上还有值 → 当作"载荷不可用"，**不覆盖**。
                    # 深合并语义下这不可能是"用户清空了所有项"（那些键会带着旧值过来），
                    # 所以只可能是宿主/替身没给全 —— 这一条就是"别用空字典清空配置"的守门。
                    logger.warning(
                        "config_change: new_config yields no whitelisted keys; keeping current "
                        "values (mode=%s)",
                        mode,
                    )
                else:
                    self._config = incoming
                    self._config_ready = True
                    applied = True
            else:
                # 拿不到可用载荷（老宿主/替身）时**保持现状**：宁可这次改动不生效，
                # 也不能把用户已有的配置换成空字典。
                logger.warning(
                    "config_change: no usable new_config (%s); keeping current values (mode=%s)",
                    type(new_config).__name__,
                    mode,
                )
        except Exception:  # noqa: BLE001 - 钩子抛错会让宿主回滚配置
            logger.warning(
                "config_change: applying new_config failed; keeping previous config (mode=%s)",
                mode,
                exc_info=True,
            )
        return Ok({"config_keys": sorted(self._config), "mode": mode, "applied": applied})

    @lifecycle(id="shutdown")
    async def on_shutdown(self, **_: Any) -> Any:
        """带**总闸**的关停：``cancel_download(grace=0.3)`` → ``destroy()``，总预算 0.9s。

        顺序不可换（理由见 :meth:`_shutdown_inner`）。外层 ``wait_for`` 是必须的：
        钩子内部原来没有任何超时，而宿主只有 1.5s 就会 ``terminate()`` —— 超时后宿主
        杀掉整个进程，比我们自己"放弃等待 + 记一条 warning"要糟得多。
        """
        try:
            await asyncio.wait_for(self._shutdown_inner(), timeout=SHUTDOWN_BUDGET)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "on_shutdown exceeded %.2fs budget; returning anyway "
                "(partial teardown left to daemon threads / process exit)",
                SHUTDOWN_BUDGET,
            )
            # 超闸意味着 `destroy()` 被取消在半路：`AsstStop/AsstDestroy` 可能一条都没发。
            # 只记日志就返回，等于把 C 线程连同回调留给宿主 `terminate()`。
            # 这里补一次**不等待**的原生销毁（不占预算、不抛错），保证 handle 至少被
            # delete 一次、状态落 ABSENT。
            self._destroy_runtime_nowait()
        except Exception:  # noqa: BLE001 - shutdown 钩子必须能返回
            logger.warning("on_shutdown failed", exc_info=True)
            self._destroy_runtime_nowait()
        self._cancel_driver()
        self._service = None
        self._runtime = None
        self._booted = False
        self._config_ready = False
        return Ok({"state": "stopped"})

    def _cancel_driver(self) -> None:
        """取消驱动协程。**不 await、不占关停预算、跨循环安全。**

        为什么不 await：``_bootstrap_and_connect`` 里 ``await runtime.download_task`` 等的是
        **上一代事件循环**里的 task，取消后它的收尾不在本循环里跑得完；等它只会吃掉宿主
        那 1.5s 的关停预算（真正的收尾是 ``_shutdown_inner`` 的 ``cancel_download`` +
        ``destroy``）。

        为什么要吞 ``RuntimeError``：那个 task 属于上一代循环，``cancel()`` 若需要
        ``call_soon`` 就会撞上 ``Event loop is closed``（L06 的三代循环就是这种场景）。
        取消是尽力而为，不是关停的成败判据。
        """
        driver, self._driver_task = self._driver_task, None
        if driver is None or driver.done():
            return
        try:
            driver.cancel()
        except RuntimeError:
            logger.debug("driver task cancel hit a closed loop", exc_info=True)

    def _destroy_runtime_nowait(self) -> None:
        """超闸 / 钩子异常时的兜底销毁：**不等待、不抛错、可重复调用**。

        只在 `on_shutdown` 的失败分支调用。正常路径的 `destroy()` 已经在预算内跑完，
        这里会被 `_teardown_in_progress` 短路；异常路径上它保证 handle 至少被
        ``delete`` 一次、状态落 `ABSENT`，而不是把 C 线程留给宿主 ``terminate()``。
        """
        runtime = self._runtime
        if runtime is None:
            return
        destroy_nowait = getattr(runtime, "destroy_nowait", None)
        if destroy_nowait is None:      # 只可能出现在测试替身上
            return
        try:
            destroy_nowait()
        except Exception:  # noqa: BLE001 - 兜底路径本身不能再抛
            logger.warning("destroy_nowait failed during shutdown", exc_info=True)

    async def _shutdown_inner(self) -> None:
        """真正的关停序列。**先取消下载并 await 收尾，再销毁实例。**

        只 ``cancel()`` 不 ``await`` 的话，``CancelledError`` 会在 ``finally`` 的清理
        还没跑完时被下一次 ``bootstrap`` 覆盖，半包残留 → 下次校验直接 mismatch。
        """
        runtime = self._runtime
        if runtime is None:
            return
        try:
            await runtime.cancel_download(grace=CANCEL_GRACE)
        except Exception:  # noqa: BLE001 - shutdown 钩子必须能返回
            logger.warning("cancel_download failed during shutdown", exc_info=True)
        try:
            await runtime.destroy()      # 契约：destroy() 永不抛错
        except Exception:  # noqa: BLE001
            logger.warning("destroy failed during shutdown", exc_info=True)

    # ------------------------------------------------------------------
    # 入口 1：截图
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_capture",
        timeout=TIMEOUT_CAPTURE,
        name="截图",
        description="截取当前游戏画面并推到聊天窗（小图内联，大图先上传；也可另存到缓存目录）。",
    )
    @llm_tool(
        name="arknights_capture",
        description=_MUST_CALL_FIRST
        + "截取明日方舟当前游戏画面看看。用户说「现在什么样 / 帮我看一眼 / 截个图」时使用。"
        "这一步只读，不会替用户点任何按钮。画面数值必须逐位核对，看不清就明确询问用户。",
        timeout=TIMEOUT_CAPTURE,
        parameters={
            "type": "object",
            "properties": {
                "save": {
                    "type": "boolean",
                    "description": "是否另外存一份到缓存目录并返回路径，默认 false。",
                }
            },
        },
    )
    async def arknights_capture(self, save: bool = False, **_: Any) -> Any:
        save_flag = _as_bool(save, False)
        args = {"save": save_flag}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_capture", args=args)
        outcome = await service.handle_capture(save=save_flag)
        return self._trace_call("arknights_capture", args, outcome)

    # ------------------------------------------------------------------
    # 入口 2：引擎状态
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_status",
        name="引擎状态",
        description="查看引擎七态、下载进度、设备连接与最近一次故障码。**恒成功**（查状态本身不会失败）。",
    )
    @llm_tool(
        name="arknights_status",
        description=_MUST_CALL_FIRST
        + "查引擎现在走到哪一步（七态 / 下载进度 / 设备连接 / 最近一次故障码）。"
        "用户问「下到哪了 / 好没好 / 为什么还用不了 / 卡在哪」时先调它。"
        "只读：不会替你重连、不会重下引擎、不碰设备。"
        "本插件目前不提供干员列表与仓库数据，不得编造或推测。",
        timeout=TIMEOUT_CAPTURE,
        parameters={"type": "object", "properties": {}},
    )
    async def arknights_status(self, **_: Any) -> Any:
        """引擎状态：**恒成功**，即使 service 根本没起来。

        为什么不能走 `_no_service()`：这个入口是用户/模型唯一能"看见卡在哪"的地方，
        回一句"引擎还没准备好"等于把原因藏起来。service 缺失时改为直接读 runtime 的
        状态快照（`state` / `last_error`）并附上 `boot_error` —— 构造失败与"还没开始"
        在 data 里必须可区分。

        **[A1865 ②] 它同时是 `@llm_tool`**：模型侧只认 `@llm_tool`（宿主文档
        `docs/zh-CN/plugins/tool-calling.md:5-11` 明确两套 API 不合并），而"查进度/查卡点"
        恰恰是模型最需要自己做的一件事 —— 首次下载那几分钟里，不注册它，模型只能靠
        "截一张图然后失败"间接拿到进度。`reconnect` / `engine_repair` **故意不注册**：
        那两条会给模型"强制断链"和"重下 295 MB"的权限，与只读陪玩的边界冲突。
        """
        args: dict[str, Any] = {}
        service = await self._ready_service()
        if service is not None:
            outcome = await service.handle_status()
            return self._trace_call("arknights_status", args, outcome)
        data = dict(self._startup_data())
        data["service_ready"] = False
        data["boot_error"] = self._boot_error
        data["source"] = "plugin_boot_snapshot"
        data["data_freshness"] = "live_snapshot_at_call"
        if self._trace_now():
            trace_logger.info("entry=arknights_status args={} degraded=True")
            trace_logger.info(
                "A7 reply tool=arknights_status outcome.ok=True data=%s", trace_safe(data)
            )
        return Ok(data)

    # ------------------------------------------------------------------
    # 入口 3：关卡分析
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_analyze_stage",
        timeout=TIMEOUT_RECOGNIZE,
        name="关卡分析",
        description="给一个关卡代号就能分析（章节归属 + 我的知识边界）；不给代号只能给通用建议。"
        "**本轮没有接画面识别**，不会截图。",
    )
    @llm_tool(
        name="arknights_analyze_stage",
        description=_MUST_CALL_FIRST
        + "分析某一关怎么打、卡在哪。用户提到具体关卡（如 1-7）或说自己卡关时使用。"
        "只读，不会代打，也不会截图；未接入的画面识别能力不得当成已完成。",
        timeout=TIMEOUT_RECOGNIZE,
        parameters={
            "type": "object",
            "properties": {
                "stage": {
                    "type": "string",
                    "description": "关卡代号，如 1-7 / CE-5 / PR-A-2；留空只能给通用建议（本轮没接画面识别）。",
                },
                "concern": {"type": "string", "description": "用户的具体顾虑，如「漏怪」「撑不住」。"},
            },
        },
    )
    async def arknights_analyze_stage(self, stage: str = "", concern: str = "", **_: Any) -> Any:
        stage_text = str(stage) if stage is not None else ""
        concern_text = str(concern) if concern is not None else ""
        args = {
            "stage_len": len(stage_text),
            "stage_shaped": looks_like_stage_code(stage_text),
            "concern_present": bool(concern_text.strip()),
        }
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_analyze_stage", args=args)
        outcome = await service.handle_analyze_stage(stage=stage, concern=concern)
        return self._trace_call("arknights_analyze_stage", args, outcome)

    # ------------------------------------------------------------------
    # 入口 4：肉鸽建议
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_roguelike_advice",
        timeout=TIMEOUT_CAPTURE,
        name="肉鸽建议",
        description="集成战略（肉鸽）的启发式建议，最多三条。**纯静态知识，不联网、不读设备**。",
    )
    @llm_tool(
        name="arknights_roguelike_advice",
        description=_MUST_CALL_FIRST
        + "给集成战略/肉鸽局的构筑建议。用户说「肉鸽怎么走 / 这个主题选谁」时使用。"
        "只给思路，不碰设备。current_operators 只能填用户亲口说过的干员名，"
        "不得根据常识、记忆或猜测自行补全；未核实的名字不得当成真实干员。",
        timeout=TIMEOUT_CAPTURE,
        parameters={
            "type": "object",
            "properties": {
                "theme": {"type": "string", "description": "主题名，不确定就留空。"},
                "current_operators": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "仅填用户亲口说过的当前干员名；不得自行补全，未知就留空。",
                },
                "hope": {"type": "integer", "description": "当前希望值；不知道就别填。"},
                "layer": {"type": "integer", "description": "当前层数；不知道就别填。"},
            },
        },
    )
    async def arknights_roguelike_advice(
        self,
        theme: str = "",
        current_operators: list[str] | str | None = None,
        hope: int | None = None,
        layer: int | None = None,
        **_: Any,
    ) -> Any:
        normalized_operators = normalize_operator_names(current_operators)
        known_operators = tuple(
            op for op in normalized_operators if _KNOWLEDGE.operator(op) is not None
        )
        args = {
            "theme_present": bool(str(theme or "").strip()),
            "operators_count": len(normalized_operators),
            "known_operators": known_operators,
            "unknown_count": len(normalized_operators) - len(known_operators),
            "hope": hope,
            "layer": layer,
        }
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_roguelike_advice", args=args)
        outcome = await service.handle_roguelike_advice(
            theme=theme,
            # 入参整形必须在**进 service 之前**（A1865 ⑬-1）：schema 声明的是 array，但模型
            # 经常给一个逗号串，而 ``tuple("银灰,能天使")`` 会把 2 个干员拆成 6 个"干员"。
            # 切分实现只有一份（`normalize_operator_names`），入口与 service 共用 ——
            # 两份规则迟早分叉，那会让"串写法"和"list 写法"给出不同的建议。
            current_operators=normalized_operators,
            hope=hope,
            layer=layer,
        )
        return self._trace_call("arknights_roguelike_advice", args, outcome)

    # ------------------------------------------------------------------
    # 入口 5：陪玩记忆
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_memory",
        name="陪玩记忆",
        description="汇总陪玩记忆：**最近分析过的关卡**（干员 / 仓库识别本轮未接，那两个字段恒为 null）。"
        "本插件目前不提供干员列表与仓库数据，不要列举或推测用户拥有的干员/材料。"
        "读失败一律回落 null，不报错。",
    )
    async def arknights_memory(self, **_: Any) -> Any:
        args: dict[str, Any] = {}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_memory", args=args)
        outcome = await service.handle_memory()
        return self._trace_call("arknights_memory", args, outcome)

    # ------------------------------------------------------------------
    # 入口 6：重连
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_reconnect",
        timeout=TIMEOUT_RECONNECT,
        name="重新连接",
        description="按配置里的 adb_address 重连设备。地址为空会明确说「没去连」，绝不回落 5555。",
    )
    async def arknights_reconnect(self, **_: Any) -> Any:
        args: dict[str, Any] = {}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_reconnect", args=args)
        outcome = await service.handle_reconnect()
        return self._trace_call("arknights_reconnect", args, outcome)

    # ------------------------------------------------------------------
    # 入口 7：引擎修复
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_engine_repair",
        timeout=TIMEOUT_REPAIR,
        name="修复引擎",
        description="重试 / 强制重下 / 卡住时恢复引擎。**不接受 URL、不接受路径**（安全边界）。"
        "只 kick 一次并回报快照，进度由后台任务上报。",
    )
    async def arknights_engine_repair(self, clean: bool = False, **_: Any) -> Any:
        clean_flag = _as_bool(clean, False)
        args = {"clean": clean_flag}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_engine_repair", args=args)
        outcome = await service.handle_engine_repair(clean=clean_flag)
        return self._trace_call("arknights_engine_repair", args, outcome)

    # ------------------------------------------------------------------
    # Hosted UI 只读面板上下文（与 plugin.toml [[plugin.ui.panel]] context="dashboard" 对应）
    # ------------------------------------------------------------------
    @ui.context(id="dashboard", title="yui 陪玩")
    async def dashboard_context(self) -> dict[str, Any]:
        """向 Hosted UI 面板提供只读陪玩快照（纯只读、不触发引导或设备动作）。"""
        service = self._service
        if service is not None:
            return await service.build_dashboard_context()
        state = _state_value(self._runtime)
        return {
            "service_ready": False,
            "engine": {
                "state": state,
                "state_label": STATE_LABEL.get(state, state),
                "state_text": "",
                "download_progress": None,
                "progress_phase": None,
                "device_connected": False,
                "device_resolution": "",
                "error_code": None,
                "boot_error": self._boot_error,
            },
            "last_screenshot": None,
            "stage_analysis": None,
            "roguelike_advice": None,
            "memory": {
                "last_stage": None,
                "operators_ready": False,
                "depot_ready": False,
                "state": state,
            },
        }

    # ------------------------------------------------------------------
    # 知识库查询与同步入口（第一层 GameData 确定性查询，禁止凭记忆报数）
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_find_operator",
        timeout=15,
        name="查找干员",
        description="按中文名、外号、外文名或干员 ID 查找匹配干员（阿米娅会返回全部形态）。",
    )
    @llm_tool(
        name="arknights_find_operator",
        description=_MUST_CALL_FIRST
        + "在本地明日方舟结构化知识库中按名字/外号/外文名查找干员 ID 与职业（同名异形态如阿米娅会全部列出）。",
        timeout=15,
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "干员中文名、外号、外文名或 char_id。"},
            },
            "required": ["name"],
        },
    )
    async def arknights_find_operator(self, name: str = "", **_: Any) -> Any:
        args = {"name_len": len(str(name or ""))}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_find_operator", args=args)
        outcome = await service.handle_find_operator(name=name)
        return self._trace_call("arknights_find_operator", args, outcome)

    @plugin_entry(
        id="arknights_get_operator",
        timeout=15,
        name="查询干员详情",
        description="按干员 ID 或名字查询精确数值、技能、模组、养成材料与 Markdown 干员卡片。",
    )
    @llm_tool(
        name="arknights_get_operator",
        description=_MUST_CALL_FIRST
        + "从本地结构化知识库查询干员精确面板（支持按精英阶段与等级线性插值）、天赋、技能、模组与材料；"
        "回答干员数值时只能引用本工具返回的数据，不得凭记忆报数。",
        timeout=15,
        parameters={
            "type": "object",
            "properties": {
                "operator": {"type": "string", "description": "干员 char_id 或中文名/外号。"},
                "elite": {"type": "integer", "description": "可选，精英阶段（0/1/2）；默认最高阶段。"},
                "level": {"type": "integer", "description": "可选，该精英阶段内等级；默认满级。"},
            },
            "required": ["operator"],
        },
    )
    async def arknights_get_operator(
        self,
        operator: str = "",
        elite: int | None = None,
        level: int | None = None,
        **_: Any,
    ) -> Any:
        args = {"operator_len": len(str(operator or "")), "elite": elite, "level": level}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_get_operator", args=args)
        outcome = await service.handle_get_operator(operator=operator, elite=elite, level=level)
        return self._trace_call("arknights_get_operator", args, outcome)

    @plugin_entry(
        id="arknights_stage_enemies",
        timeout=30,
        name="查询关卡敌人",
        description="按关卡代号（如 1-7）或关卡 ID（如 main_01-07）查询关卡消耗、掉落与敌人战斗数值。",
    )
    @llm_tool(
        name="arknights_stage_enemies",
        description=_MUST_CALL_FIRST
        + "从本地结构化知识库查询指定关卡的理智消耗、掉落物与敌人图鉴/战斗数值（按需单拉单关 JSON）；"
        "不得凭记忆编造敌人血量/防御/法抗。",
        timeout=30,
        parameters={
            "type": "object",
            "properties": {
                "stage": {"type": "string", "description": "关卡代号（如 1-7 / CE-5）或 stageId（如 main_01-07）。"},
            },
            "required": ["stage"],
        },
    )
    async def arknights_stage_enemies(self, stage: str = "", **_: Any) -> Any:
        args = {"stage_len": len(str(stage or ""))}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_stage_enemies", args=args)
        outcome = await service.handle_stage_enemies(stage=stage)
        return self._trace_call("arknights_stage_enemies", args, outcome)

    @plugin_entry(
        id="arknights_material_stages",
        timeout=15,
        name="查询材料刷取关卡",
        description="按材料名或材料 ID 查询可掉落该材料的关卡及理智消耗（不含实测掉率统计）。",
    )
    @llm_tool(
        name="arknights_material_stages",
        description=_MUST_CALL_FIRST
        + "从本地结构化知识库查询养成材料的掉落关卡与理智消耗；游戏原始数据不含实测掉率与期望理智，不得编造。",
        timeout=15,
        parameters={
            "type": "object",
            "properties": {
                "material": {"type": "string", "description": "材料中文名（如 固源岩）或 item_id（如 30012）。"},
            },
            "required": ["material"],
        },
    )
    async def arknights_material_stages(self, material: str = "", **_: Any) -> Any:
        args = {"material_len": len(str(material or ""))}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_material_stages", args=args)
        outcome = await service.handle_material_stages(material=material)
        return self._trace_call("arknights_material_stages", args, outcome)

    @plugin_entry(
        id="arknights_kb_sync",
        timeout=TIMEOUT_REPAIR,
        name="同步明日方舟知识库",
        description="检查官方版本并从 GameData 主源/热备源增量拉取数据，重建本地 SQLite 知识库与干员卡片。",
    )
    async def arknights_kb_sync(self, force: bool = False, **_: Any) -> Any:
        force_flag = _as_bool(force, False)
        args = {"force": force_flag}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_kb_sync", args=args)
        outcome = await service.handle_kb_sync(force=force_flag)
        return self._trace_call("arknights_kb_sync", args, outcome)

    @plugin_entry(
        id="arknights_search_lore",
        timeout=15,
        name="检索设定与档案",
        description="检索本地缓存的 PRTS 干员档案、语音、泰拉大典与黑话词条（带页面链接、oldid 与 CC BY-NC-SA 4.0 署名）。",
    )
    @llm_tool(
        name="arknights_search_lore",
        description=_MUST_CALL_FIRST
        + "在本地 PRTS 设定/档案/语音/黑话分块库中检索背景设定与玩家术语（非数值查询）；"
        "引用时请保留来源页与 CC BY-NC-SA 4.0 署名说明。",
        timeout=15,
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "设定关键词、干员名、泰拉大典词条或黑话。"},
                "limit": {"type": "integer", "description": "返回条数上限（1–10，默认 5）。"},
            },
            "required": ["query"],
        },
    )
    async def arknights_search_lore(self, query: str = "", limit: int = 5, **_: Any) -> Any:
        args = {"query_len": len(str(query or "")), "limit": limit}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_search_lore", args=args)
        outcome = await service.handle_search_lore(query=query, limit=limit)
        return self._trace_call("arknights_search_lore", args, outcome)

    @plugin_entry(
        id="arknights_stage_copilots",
        timeout=20,
        name="查询社区参考作业",
        description="按关卡代号或 stageId 低频按需查询 MAA 作业站前 3 条热度社区作业（标明作者与出处，非最优配队）。",
    )
    @llm_tool(
        name="arknights_stage_copilots",
        description=_MUST_CALL_FIRST
        + "低频按需查询 MAA 作业站的热门社区自动作战作业（干员阵容与打法说明）；"
        "回答时必须注明作者与来源，并说明这是社区自动作业参考、非官方最优配队。",
        timeout=20,
        parameters={
            "type": "object",
            "properties": {
                "stage": {"type": "string", "description": "关卡代号（如 1-7）或关卡 ID（如 main_01-07）。"},
                "limit": {"type": "integer", "description": "返回作业条数（1–5，默认 3）。"},
            },
            "required": ["stage"],
        },
    )
    async def arknights_stage_copilots(self, stage: str = "", limit: int = 3, **_: Any) -> Any:
        args = {"stage_len": len(str(stage or "")), "limit": limit}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_stage_copilots", args=args)
        outcome = await service.handle_stage_copilots(stage=stage, limit=limit)
        return self._trace_call("arknights_stage_copilots", args, outcome)

    @plugin_entry(
        id="arknights_prts_sync",
        timeout=TIMEOUT_REPAIR,
        name="同步 PRTS 设定缓存",
        description="礼貌串行拉取 PRTS 干员档案/语音或指定词条到本地 RAG 缓存（≥1.5s 限速、maxlag=5、遇 403 即停）。",
    )
    async def arknights_prts_sync(
        self,
        titles: list[str] | str | None = None,
        category: str = "Category:干员",
        limit: int = 10,
        **_: Any,
    ) -> Any:
        args = {"has_titles": bool(titles), "category": str(category or ""), "limit": limit}
        service = await self._ready_service()
        if service is None:
            return self._no_service(tool_name="arknights_prts_sync", args=args)
        outcome = await service.handle_prts_sync(titles=titles, category=category, limit=limit)
        return self._trace_call("arknights_prts_sync", args, outcome)

    # ------------------------------------------------------------------
    # 接线辅助（**不含业务判断**：只做 Ok/Err 映射与兜底）
    # ------------------------------------------------------------------
    def _trace_now(self) -> bool:
        """``debug_trace`` 现读，热更新立即生效；只有显式 true 才打开。"""
        return self._config.get("debug_trace") is True

    def _trace_call(self, tool_name: str, args: Mapping[str, Any], outcome: Any) -> Any:
        """七个入口共用的入参/出口打点；关闭时不做任何脱敏或字符串拼接。"""
        if self._trace_now():
            trace_logger.info(
                "entry=%s args=%s", tool_name, trace_safe(args)
            )
        return self._reply(outcome, tool_name=tool_name)

    def _reply(self, outcome: Any, *, tool_name: str = "unknown") -> Any:
        """``Outcome → Ok/Err`` 的**唯一**映射点。

        ``ok`` 为假时把 service 已经生成好的 ``user_text``（已脱敏、已是猫娘语气）
        直接交给 ``SdkError``；本文件**不加工**这段文字。
        """
        if outcome.ok:
            data = outcome.to_entry_dict()
            if self._trace_now():
                trace_logger.info(
                    "A7 reply tool=%s outcome.ok=True data=%s", tool_name, trace_safe(data)
                )
            return Ok(data)
        text = getattr(outcome, "user_text", "") or "这一步没成喵，再试一次看看。"
        if self._trace_now():
            trace_logger.info(
                "A7 reply tool=%s outcome.ok=False error=%s", tool_name, trace_safe(text)
            )
        return Err(SdkError(text))

    def _no_service(
        self, *, tool_name: str = "unknown", args: Mapping[str, Any] | None = None
    ) -> Any:
        """服务层没起来的兜底（引导极早期失败时）。**只有这一句文案**。"""
        text = "引擎还没准备好喵，先调一次 arknights_status（或点「引擎状态」）看看卡在哪。"
        if self._trace_now():
            trace_logger.info("A8 service unavailable after fallback; returning no-service")
            trace_logger.info("entry=%s args=%s", tool_name, trace_safe(args or {}))
            trace_logger.info(
                "A7 reply tool=%s outcome.ok=False error=%s", tool_name, trace_safe(text)
            )
        return Err(SdkError(text))

    async def _ready_service(self) -> CompanionService | None:
        """取 service；还没有就先兜底引导一次。

        存在理由：``_on_command_loop_start`` 是宿主**内部**约定（``getattr`` 取，SDK 未
        公开声明）。它若哪天被改名，引导就永远不会发生 —— 用户看到的是"插件装了但什么
        都不做"。这条兜底保证"钩子没了也能用"，代价只是第一个入口慢一次
        （``_boot`` 只构造对象 + ``create_task``，不等下载）。
        """
        if self._service is None:
            if self._trace_now():
                trace_logger.info("A8 service not started; using lazy bootstrap fallback")
            await self._ensure_bootstrapped()
        return self._service

    async def _ensure_bootstrapped(self) -> None:
        """兜底入口：**只在还没构造过 runtime 时**引导一次。异常不外抛。"""
        if self._runtime is not None or self._booted:
            return
        try:
            await self._boot()
        except Exception:  # noqa: BLE001 - 入口侧兜底不许把接线故障变成业务失败
            logger.exception("lazy boot failed; entries keep returning no-service")

    async def _boot(self) -> None:
        """一次引导的**闸门**：成功才关闸，失败必须回退，绝不允许"静默死"。

        `_booted` 必须在第一个 await 之前置位（否则两个协程会各自构造一个 runtime，
        各持一把 `asyncio.Lock`），但"置位后构造失败"如果不回退，就会把一次偶发失败
        （`data_path()` 抛 OSError、`CompanionService` 构造抛异常、配置读 IPC 抖动）
        固化成"永远不再重试" —— 之后每个入口都只说"引擎还没准备好"，连原因都不再产生。
        所以闸的写法是：**先关、失败再开**，而不是"关了就不管"。

        引导成功后的形态见 :meth:`_boot_steps`。
        """
        if self._booted:
            return
        self._booted = True
        try:
            await self._boot_steps()
            self._boot_error = None
        except BaseException as exc:
            # 连带清掉半成品：只回退闸门而留着 `_runtime`，`_ensure_bootstrapped`
            # 的前置判断（runtime is not None）会直接返回，失败依旧被固化。
            self._runtime = None
            self._service = None
            self._booted = False
            # 只留类型 + **消毒过的**摘要，总长 ≤ `_BOOT_ERROR_LIMIT`：
            # 这个字段会进 ``arknights_status`` 的 ``data``（模型读得到），所以脱敏、
            # 顺序（先折叠后截断）与空结果兜底都在 :func:`_describe_boot_failure` 里，
            # 与 service 侧共用同一把消毒刀。别在这里再拼字符串 —— 拼法一分叉，
            # "总长 160" 这条口径就只对其中一条路成立。
            self._boot_error = _describe_boot_failure(exc)
            raise

    async def _boot_steps(self) -> None:
        """构造 runtime / service，然后**起驱动协程就返回**（绝不等下载）。

        只由 :meth:`_boot` 调用；闸与失败回退都在那里，这里只做正向构造。

        ``asyncio.Lock`` 的循环归属（``maa/runtime.py`` 的 ``_connect_lock``）：它在
        **这里**出生，而这里要么是常驻命令循环（钩子）、要么是入口所在的同一个循环，
        所以锁与使用者同循环 —— 这正是必须离开 startup 的一次性循环的原因。
        """
        if not self._config_ready:
            # startup 正常路径已经读过；走到这里说明钩子/startup 顺序异常（老宿主）或
            # startup 那次读**失败**了（A1898 ③：失败不固化 ready，这里就是重试点）。
            # 关于耗时（A1865 ⑬-4 的复核结论）：``config.dump()`` 走的是宿主**进程内**读
            # （``context.py::_get_local_config_payload``：先读缓存 ``_effective_config``，
            # 再读本地配置），只有本地读失败/形状不对才退化到 IPC
            # （``_send_request_and_wait_async``）。所以正常路径**不碰下行通道**，
            # 这里的墙钟是毫秒级；最坏情况是"本地配置读坏了"多等一次
            # ``CONFIG_DUMP_TIMEOUT``（3s）——而那一刻走 IPC 兜底本来就是想要的。
            config = await self._read_config()
            if config is not None:
                self._config = config
                self._config_ready = True
            else:
                # 读不到就**用当前值继续**（首次为空表），且不置 ready：下一次入口再试。
                logger.warning(
                    "config unreadable during boot; continuing with current values (%s keys)",
                    len(self._config),
                )

        data_dir = Path(self.data_path())
        engine_root = Path(self.data_path("maa"))     # 唯一权威位置（不探测别处）
        cache_dir = Path(self.cache_path("maa"))
        # 绝对路径**只进日志**（A1898 ②/⑧）：entry 的 ``data`` 是模型读得到的地方，
        # 而这里带出用户名与目录结构。用户侧"包该放哪"由 service 的错误文案负责说。
        logger.info("arknights engine root: %s", engine_root)

        # `use_env_proxy`（A1865 ④）：是否沿用 `HTTP(S)_PROXY`/`ALL_PROXY` 下载引擎。
        # **必须能力探测**：runtime 的构造签名一旦没有这个形参，硬传就是 TypeError →
        # 引导整体失败（比"代理不生效"糟得多）。探测写法与 `connect_forced` / `purge` 一致。
        extra_runtime_kwargs: dict[str, Any] = {}
        if _accepts_kwarg(MaaRuntime, "use_env_proxy"):
            extra_runtime_kwargs["use_env_proxy"] = _as_bool(
                self._config.get("use_env_proxy"), True   # 读不到/非法 → 默认尊重代理
            )
        if _accepts_kwarg(MaaRuntime, "trace_enabled"):
            extra_runtime_kwargs["trace_enabled"] = self._trace_now

        runtime = MaaRuntime(
            engine_root=engine_root,
            user_dir=engine_root,                     # MAA 的日志/调试图落在引擎目录里
            data_dir=data_dir,
            cache_dir=cache_dir,
            release=KNOWN_RELEASES.get(platform_key()),   # 不支持的平台为 None → PlatformUnsupported
            progress_sink=self._on_progress,
            load_timeout=LOAD_TIMEOUT,                # 装载上限 60s（见常量处的口径）
            connect_timeout=CONNECT_TIMEOUT,          # 单次连接上限 15s
            destroy_timeout=DESTROY_TIMEOUT,          # 关停预算 0.4s（宿主只有 1.5s）
            cancel_grace=CANCEL_GRACE,                # 取消下载时等 worker 收尾的宽限
            **extra_runtime_kwargs,
        )
        self._runtime = runtime
        # 构造失败的回退统一由 `_boot` 的 `except BaseException` 负责（清 runtime/service、
        # 复位闸门、记 `boot_error`）。这里不再做第二份——两份回退迟早会漏改一份。
        self._service = CompanionService(
            runtime=runtime,
            logic=CompanionLogic(),
            push=self.push_message,                   # 同步可调用对象，service 不 await 它
            cache_dir=cache_dir,
            data_dir=data_dir,
            engine_root=engine_root,
            upload_image=self._upload_image,
            store_get=self._store.get,
            store_set=self._store.set,                # 陪玩记忆的唯一写路径（last_stage）
            config_get=lambda: self._config,
            verbose_diagnostics=bool(self._config.get("verbose_diagnostics", False)),
            max_inline_image_bytes=_inline_limit_bytes(self._config),
            load_timeout=LOAD_TIMEOUT,
        )
        # 只起不 await：``bootstrap()`` 起完后台下载任务就返回，但**下载完成之后**
        # 还要 auto-connect，那是另一个可能要跑几分钟的等待，同样不能压在这里。
        # **必须存引用**：事件循环对 task 只持弱引用（不存就可能被 GC 掉），关停时也靠它取消。
        self._driver_task = asyncio.create_task(
            self._bootstrap_and_connect(), name="arknights-bootstrap"
        )
        # 让步**一次**，让驱动协程跑到它的第一个挂起点：``bootstrap()`` 在"缺引擎"这条
        # 路上是同步的（起完 ``create_task`` 就返回 ``DOWNLOADING``），所以这一让之后
        # ``download_task`` 已经真实存在、并且**属于当前循环**。
        # 为什么值得这一次让步：只 ``create_task`` 的话，钩子返回时我们只是"把任务排进了
        # 队列"，``download_task`` 仍是 ``None``、状态仍是 ``absent`` —— 引导是否真的开始
        # 了在外部**不可观测**，而这正是上一轮"启动看着成功、下载其实从没发生"的形态。
        # 墙钟代价是一次循环让步（微秒级），远低于钩子 0.2s 的纪律。
        await asyncio.sleep(0)

    async def _bootstrap_and_connect(self) -> None:
        """驱动协程：``bootstrap()`` → **跟随**下载任务 → 完成后静默连接。

        三条必须遵守的协议（否则会和 ``arknights_engine_repair`` 打架）：

        1. **只观测，从不 cancel、从不 force**：``cancel_download`` / ``bootstrap(force=True)``
           只属于 repair 路径；
        2. 用 ``asyncio.wait`` 而不是 ``await task``：repair 会 ``task.cancel()``，直接
           ``await`` 会把 ``CancelledError`` 抛进本协程，表现成"插件自己取消自己"；
        3. 全方法吞异常只记日志：本协程没有 await 它的调用方，漏一个异常就是一条
           ``Task exception was never retrieved``，而那时插件看着"什么也没发生"。
        """
        try:
            runtime = self._runtime
            if runtime is None:
                return
            await runtime.bootstrap()                 # 起后台任务后立即返回
            loop = asyncio.get_running_loop()
            # 计时基准挂在**每一次 None 窗口**上，不能挂在协程开头：repair 通常在下载跑了
            # 几十秒/几分钟之后才发生，若按"启动 +2s"算，之后的窗口全部漏掉，驱动直接
            # break，于是"引擎修好了、但永远不自动连接"。
            none_since: float | None = None
            while True:
                task = runtime.download_task
                if task is None:
                    # repair 的 `cancel_download()` → `bootstrap(force=True)` 之间有一个
                    # **None 窗口**（先清字段、再建新任务）。状态还在下载/校验/解压时，
                    # 认定"正在重启"，给这个窗口 2s 的宽限（正常是毫秒级）。
                    if _state_value(runtime) not in ("downloading", "verified", "unpacked"):
                        break
                    if none_since is None:
                        none_since = loop.time()
                    if loop.time() - none_since >= 2.0:
                        # 静默 break 会让真机上的"没自动连接"和旧行为无法区分：
                        # 记一条 warning，至少日志里能看出是窗口超限而不是正常结束。
                        logger.warning(
                            "download task stayed absent for %.1fs while state=%s; "
                            "giving up following it (repair window too slow?)",
                            loop.time() - none_since,
                            _state_value(runtime),
                        )
                        break
                    await asyncio.sleep(0.02)
                    continue
                none_since = None                     # 新任务到了：窗口结束，计时归零
                await asyncio.wait({task})            # 只观测，不传递取消
                if task.done() and not task.cancelled():
                    # 消费一次结果/异常，避免后台任务的异常变成 "never retrieved"。
                    with contextlib.suppress(BaseException):
                        task.exception()
                if runtime.download_task is task:
                    break
            # **装载超时后的"晚到成功"要有人接手**（A1898 ⑦ 的另一半）：`_run_provision`
            # 在 load 等待超时（60s）后**立刻结束**——线程仍会跑完并自己把状态推到
            # `loaded`/`failed`，但那时本协程已经跳出 while 循环，于是"装好了却永远不连"，
            # 用户停在 `unpacked` 直到手动点一次修复。
            # 位置不可挪到循环里：那个窗口正是循环**结束之后**才出现的。
            await self._settle_load(runtime)
            if _state_value(runtime) in ("loaded", "ready"):
                await self._connect_quietly(runtime)
        except asyncio.CancelledError:
            # 宿主关关停时会取消这个任务：安静退出，不给关停路径添噪。
            raise
        except Exception:  # noqa: BLE001 - 驱动协程不许把异常留给 GC
            logger.warning("bootstrap driver failed", exc_info=True)

    async def _settle_load(self, runtime: MaaRuntime) -> None:
        """装载还在飞时**再等一次**：``state=unpacked`` + ``load_inflight`` → 等它落定。

        为什么需要（A1898 ⑦）：装载等待有 60s 上限（``LOAD_TIMEOUT``），超时只是**放弃
        等待**，``maa-load`` 线程会继续跑完并把状态推到 ``loaded`` / ``failed``。而
        ``_run_provision`` 一超时就返回，驱动协程随即跳出 while 循环 —— **"晚到的成功"
        没人接手**，用户停在 ``unpacked``（磁盘上齐备、就是没连）直到手动点修复。

        四条纪律：

        * **纯观测**：``wait_load_settled`` 不推状态、不发 C 调用、不自己 connect；
        * **能力探测**（与 ``connect_forced`` / ``purge`` 同一套纪律）：老 runtime / 测试
          替身没有这个方法就跳过 —— 硬调是 ``AttributeError``，会把"晚到的成功"变成
          "驱动协程挂了"；
        * **必须有界**：``timeout=LOAD_SETTLE_BUDGET``。``timeout=None`` 是永久挂住；
          而且这个方法必须能**被取消**（关停走 ``_cancel_driver``），它对 ``wait_for``
          的包装做了 shield，所以取消我们不会误伤那条装载线程；
        * **失败不在这里报**：真因已由 runtime 公布进 ``state`` / ``last_error``，
          这里只等"落定"这个事实，醒不醒得来都不影响下一入口读快照。
        """
        if _state_value(runtime) != "unpacked" or not getattr(runtime, "load_inflight", False):
            return
        settle = getattr(runtime, "wait_load_settled", None)
        if settle is None:
            logger.info("runtime has no wait_load_settled; leaving load to publish its own state")
            return
        if not _accepts_kwarg(settle, "timeout"):
            # **不能**退化成就地 ``await settle()``：没有 timeout 形参的实现默认无限等，
            # 那等于拿驱动协程换一次可能永不返回的等待（清单里"不要 timeout=None"的同一条）。
            logger.warning(
                "wait_load_settled has no timeout parameter; skipping settle wait "
                "(state=%s stays observable via arknights_status)",
                _state_value(runtime),
            )
            return
        settled = await settle(timeout=LOAD_SETTLE_BUDGET)
        if not settled:
            logger.warning(
                "load still in flight after %.0fs; leaving state=%s for the next entry",
                LOAD_SETTLE_BUDGET,
                _state_value(runtime),
            )

    async def _connect_quietly(self, runtime: MaaRuntime) -> None:
        """启动期连接：失败只记日志（``state`` 留在 ``loaded``，不是 ``failed``）。

        ``adb_connect_config`` / ``adb_connect_extras`` 与 ``arknights_reconnect`` 走
        **同一个解析函数**（``resolve_connect_params``）：启动时连上用的是哪条连接路径，
        之后重连不能换成另一条 —— 否则 MuMu12 用户会看到"启动好好的，点一次重连就变慢"。

        **不使用 ``force``**：启动期要的就是幂等。宿主热重载时 ``bootstrap()`` 可能被
        重复调用，此时"已经在 READY 且参数没变"应当什么都不做 —— 强制重连等于白断一次链。
        ``force`` 只属于用户显式点重连那条路（``CompanionService.handle_reconnect``）。
        """
        config = self._config
        connect_config, extras = resolve_connect_params(config)
        try:
            await runtime.connect(
                address=str(config.get("adb_address", "") or ""),
                adb_path=str(config.get("adb_path", "") or ""),
                config=connect_config,
                extras=extras,
            )
        except EngineError as exc:
            logger.info("startup connect not established: %s", exc)

    async def _read_config(self) -> dict[str, Any] | None:
        """读配置。业务段可能是 ``[arknights]``，也可能平铺；两种都认，只取白名单键。

        **失败返回 ``None``，不返回 ``{}``**（A1898 ③）。这是本轮最要紧的一处语义：
        ``{}`` 与"用户把每一项都清空了"不可区分，而旧实现的 ``except`` 把它当成功，
        于是 dump 超时一次就把整份配置清空（``adb_address`` 变空、重连回"没告诉我地址"）。
        调用方的契约是：``None`` → **保留旧值**（并记 warning），不是"回落空配置"。

        ``dump()`` 显式传 ``timeout=3.0``：它是 startup 钩子里**唯一**的 I/O，宿主那边
        等的是"钩子结果"而不是"配置回来没有"，所以这条超时就是钩子墙钟的上限。
        """
        try:
            dumped = await self.config.dump(timeout=CONFIG_DUMP_TIMEOUT)
        except Exception:  # noqa: BLE001 - 配置 IPC 抖动不该连坐整个插件启动
            logger.warning("config.dump() failed; keeping previous config", exc_info=True)
            return None
        if not isinstance(dumped, Mapping):
            logger.warning(
                "config.dump() returned %s, not a mapping; keeping previous config",
                type(dumped).__name__,
            )
            return None
        return _config_from_dump(dumped)

    def _on_progress(self, percent: int, message: str) -> None:
        """``progress_sink``：**只记日志**，不留状态。

        **不调 ``report_status``**：该 API 的签名与可用时机在本仓没有核实过，
        宁可少一次上报，也不猜着调（猜错的表现是 startup 期间一条莫名异常）。
        真正的进度呈现走 ``arknights_status`` → ``runtime.download_progress``。

        这里原本还有一个 ``self._last_progress = percent``：**全仓无人读**，而它让
        "进度到底有没有到用户面前"看起来像已经接好了 —— 实际数字只停在入口快照里
        （A1898 ⑦）。所以删掉，不接线：要接就接到 ``report_status``，那需要先核实签名，
        在核实之前"没有这个字段"才是诚实的形态。
        """
        logger.debug("engine progress %s%% %s", percent, message)

    async def _upload_image(self, data: bytes, mime: str) -> Mapping[str, Any]:
        """``ctx.images.upload`` 的薄包装。**只在 entry 路径上被调用**（钩子里不可用）。

        ``timeout=UPLOAD_TIMEOUT``（10s，A1898 ⑦）：宿主默认 3s **含解码**，1~2 MiB 的图
        在慢盘上会擦线超时，而超时在 service 侧等价于"上传失败 → 落盘降级"，用户看到的是
        "图没进聊天窗"。**能力探测**是必须的：老 SDK 的 ``upload`` 没有这个形参，硬传就是
        ``TypeError``，同样被吞成"上传失败"——比"沿用 3s 默认值"糟得多（那是必然失败而非偶发）。
        """
        kwargs: dict[str, Any] = {"mime": mime}
        if _accepts_kwarg(self.ctx.images.upload, "timeout"):
            kwargs["timeout"] = UPLOAD_TIMEOUT
        return await self.ctx.images.upload(data, **kwargs)

    def _startup_data(self) -> dict[str, Any]:
        """startup / status 的兜底载荷：只回**结构化**字段，不回文案、不回路径。

        **不含 ``engine_root``**（A1898 ②/⑧）：它是绝对路径，而 ``data`` 是模型读得到的
        地方（会带出用户名与目录结构）。引擎位置只进日志（:meth:`_boot_steps`），
        用户侧"包该放哪"由 service 的错误文案说。

        **本方法自己绝不能再抛**：``on_startup`` 的 ``try`` 包住的是配置读取，
        而本方法在 ``try`` **之外**执行 —— 这里一旦抛出，异常会越过钩子直接落到宿主，
        结果就是 ``startup-failed``。这正是"钩子永不抛错"最容易被绕过的一条缝。
        所以它只读**已经在内存里的属性**（``_runtime`` / ``_service`` / ``_config`` /
        ``_boot_error``），**不调用任何宿主 API**（``data_path()`` 那类会抛）
        —— 原先那个 ``data_path("maa")`` 调用是跟着 ``engine_root`` 字段一起删掉的。
        """
        runtime = self._runtime
        return {
            "state": _state_value(runtime),
            "service_ready": self._service is not None,
            "config_keys": sorted(self._config),
            "boot_error": self._boot_error,
        }


def _config_from_dump(dumped: Mapping[str, Any]) -> dict[str, Any]:
    """从**宿主给的配置字典**里挑出白名单键（业务段 ``[arknights]`` 或平铺，两种都认）。

    单独抽成函数是为了让"从 ``config.dump()`` 读"与"用宿主递进来的 ``new_config``"
    走**同一份过滤规则**（A1898 ③）：两份白名单迟早分叉，而分叉的表现是"设置页改了
    某一项，热更新之后它自己消失了"——这种 bug 极难归因。
    """
    section = dumped.get("arknights")
    source = section if isinstance(section, Mapping) else dumped
    return {key: source[key] for key in _CONFIG_KEYS if source.get(key) is not None}


def _as_bool(value: Any, default: bool) -> bool:
    """配置值 → ``bool``。**只认明确的布尔语义**，其余回 ``default``。

    为什么不直接 ``bool(value)``：TOML 里写成 ``use_env_proxy = "false"``（带引号）时
    ``bool("false")`` 是 ``True`` —— 用户写了 false 却拿到 true，是典型"改了没反应"的坑。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("true", "1", "yes", "on"):
            return True
        if token in ("false", "0", "no", "off"):
            return False
        return default
    if isinstance(value, int):
        return bool(value)
    return default


def _accepts_kwarg(target: Any, name: str) -> bool:
    """``target`` 的构造签名是否接受关键字 ``name``（**能力探测**）。

    用于"新参数只在支持它的实现上才下发"：本文件不能假设 ``MaaRuntime`` 一定有某个形参
    —— 硬传没有的 keyword 是 ``TypeError``，而它在引导路径上等于"插件起不来"，
    比"功能不生效"糟得多。写法与 ``getattr(port, "connect_forced", None)`` 同一套纪律。

    探测失败（内建/带装饰器的对象拿不到签名）一律返回 ``False``：宁可不生效，不许炸。
    """
    try:
        return name in inspect.signature(target).parameters
    except (TypeError, ValueError):     # pragma: no cover - 只可能是内建/动态对象
        return False


def _state_value(runtime: MaaRuntime | None) -> str:
    """``EngineState`` 的字符串值。**只读 ``.value``**（不比较枚举成员，也不 import 语义）。"""
    if runtime is None:
        return "absent"
    value = getattr(runtime.state, "value", None)
    return value if isinstance(value, str) else "absent"


def _describe_boot_failure(exc: BaseException) -> str:
    """把引导失败压成 ``<类名>: <摘要>``，**总长 ≤** :data:`_BOOT_ERROR_LIMIT`。

    这是**纵深防御**，不是在补一个现存泄漏：当前 ``_boot_steps`` 里会抛错的点很少
    （``data_path()`` / ``cache_path()`` 只做路径拼接；``MaaRuntime(...)`` 与
    ``CompanionService(...)`` 构造只存 ``Path``；``_read_config`` 吞掉所有异常），
    没有哪条已知路径会抛出带绝对路径的异常。但引导里只要将来多一句 ``open()`` /
    ``Path.mkdir()`` / ``subprocess``，``PermissionError`` / ``FileNotFoundError``
    就会把 ``C:\\Users\\<名字>\\…`` 带进 ``arknights_status`` 的 ``data`` ——
    而 ``data`` 是**模型读得到**的地方（A1898 ②）。所以这里按"它一定会带路径"来防。

    但它**不能被砍成"只有类名"**：``boot_error`` 是 ``arknights_status`` 在
    service 没起来时唯一能回答"为什么没起来"的通道，砍光了用户就被推回那句
    "引擎还没准备好"。可诊断性要留，泄漏不能留 —— 所以下面分两条路：

    * ``OSError`` 这一族**不读 ``str(exc)``**：它们的路径在结构上就在
      ``exc.filename`` 里，靠 :func:`sanitize_maa_text` 的正则去折叠等于"赌白名单
      长期正确"（那张表被后人误伤一次就是真泄漏）。改成只出 ``errno`` /
      ``winerror`` 两个**纯数字**——排障真正要的就是 ``WinError 5/32/3`` 的区别，
      唯一损失的是"人话"，不是可诊断性。
    * 其余异常走 :func:`sanitize_maa_text`（字符白名单 + 路径折叠 + 截断），
      并且**只要认出过路径就截尾**（``<路径>`` 之后一律砍掉，理由见下文）。
      **顺序不可换**：必须先把完整原文喂进去、再截断 —— 反过来
      ``sanitize(str(exc)[:160])`` 会先把长路径切成半截盘符，形态规则就匹配不到，
      剩下的半截照样漏（正是 ``sanitize_maa_text`` docstring 里写死的口径）。

    sanitize 后正文为空时要兜底成类名：它的白名单只放行 ASCII 可见字符 + CJK/假名/
    谚文，俄语/泰语/希腊语的系统文案会被**整段**清空，退化成 ``"OSError: "``
    这种读不出任何信息的半截尾巴。

    **为什么截尾而不是继续精修正则**：``sanitize_maa_text`` 的路径折叠是"逐 token 顺延"
    —— 一个 token 只有含 ``/`` 或反斜杠时才继续算"路径还在延续"，而**路径里可以有空格**
    （``C:\\Users\\Zhang San`` 是合法的主目录名）。空格一断，后半段就变成普通 token
    原样留下：实测 ``RuntimeError("failed: C:\\Users\\Zhang San")`` 折成
    ``'failed: <路径> San'``，用户名尾段照漏。要把这条路修干净只能改那条正则的断句
    规则，而它被 8 处复用（``why`` / ``detail`` / 连接配置 / 截图文件名 …），改它等于
    改别人的断言。所以这里换一个**有界**的做法：只要 sanitize 认出过路径，就把
    ``<路径>`` 之后的内容**整段砍掉**。代价可枚举（丢掉 "for reading" 这类尾注，
    可诊断性略降），风险不可枚举（漏用户名）—— 这个交换划算。

    本函数在 ``except`` 分支里被调用，**自己绝不能再抛**：一抛就会盖掉原始异常，
    ``_boot`` 的 ``raise`` 换成另一个异常，排障线索整条丢失。
    """
    name = type(exc).__name__
    detail = ""
    try:
        if isinstance(exc, OSError):
            # 两个数字都可能有缺（裸 ``OSError()`` 既无 errno 也无 winerror），
            # 缺了就少写一个，别留 ``errno=None`` 这种既不像机器码也不像人话的垃圾。
            bits: list[str] = []
            if exc.errno is not None:
                bits.append(f"errno={exc.errno}")
            winerror = getattr(exc, "winerror", None)
            if winerror is not None:
                bits.append(f"winerror={winerror}")
            detail = " ".join(bits)
        else:
            detail = sanitize_maa_text(str(exc), limit=max(0, _BOOT_ERROR_LIMIT - len(name) - 2))
            # 截尾（见 docstring「为什么截尾而不是继续精修正则」）：占位符之后的内容整段砍掉。
            # 截尾只会让字符串更短，所以不会破坏上面"总长 ≤ _BOOT_ERROR_LIMIT"的预算。
            cut = detail.find(PATH_PLACEHOLDER)
            if cut >= 0:
                detail = detail[: cut + len(PATH_PLACEHOLDER)]
    except BaseException:  # noqa: BLE001 - 描述失败不许盖掉原始异常（见 docstring 末段）
        return name
    return f"{name}: {detail}" if detail else name


def _inline_limit_bytes(config: Mapping[str, Any]) -> int:
    """``max_inline_image_mb`` → 字节。缺省/非法一律回落 2 MB（**不放大也不缩小**）。"""
    default = 2 * 1024 * 1024
    raw = config.get("max_inline_image_mb")
    if raw is None:
        return default
    return parse_inline_limit_bytes(raw, default=default)
