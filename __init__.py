"""明日方舟陪玩插件 —— 宿主接线层（**纯路由**）。

本文件只允许做五件事（``docs/01-architecture.md`` §5.1）：

  ① ``@neko_plugin`` 类声明与 ``__init__`` 里存引用；
  ② 三个 lifecycle 钩子（构造 / 销毁 / **配置热更新**，**永不抛错**——钩子抛错会被宿主判
     ``startup-failed``；``config_change`` 抛错还会被宿主**回滚配置**）；
  ③ 每个 entry 一行转调 ``CompanionService``；
  ④ ``Outcome → Ok/Err`` 的固定映射（:meth:`_reply`，全文件唯一一处）；
  ⑤ 配置读取（``startup`` 读一次；``config_change`` 时重读，见 :meth:`on_config_change`）。

**禁止**：故障归因 ``if``、用户文案字符串、``ctypes``、``EngineError`` 之外的业务 ``except``。
判据很硬：这里出现的每一个中文字符串都只应该是"服务层没起来"这类**接线级**兜底；
任何"因为 A 所以 B"的判断都属于 service，不属于本文件。

``data`` 里的 ``engine_root`` 是**真实**的 ``data_path("maa")`` 绝对路径：
手动放置引擎时用户要照着它去放（D6 的唯一口径），不许写"去找你本机的 MAA"。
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
    unwrap_or,
)

from .companion import CompanionService
from .companion.logic import CompanionLogic
from .companion.service import normalize_operator_names, resolve_connect_params
from .maa.errors import EngineError
from .maa.provision import KNOWN_RELEASES, platform_key
from .maa.runtime import MaaRuntime

logger = logging.getLogger(__name__)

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

# --- 生命周期预算（秒）---
# 宿主 per-plugin 优雅关停预算 1.5s（host.py:2410-2423），而**钩子内部没有任何超时**
# —— 也就是说"钩子跑了多久"直接吃宿主预算。0.9 = cancel_download(0.3) + destroy(0.4)
# + 余量 0.2。超闸只记 warning 并返回 Ok（钩子永不抛错）。
SHUTDOWN_BUDGET: Final = 0.9
CANCEL_GRACE: Final = 0.3
DESTROY_TIMEOUT: Final = 0.4
# 配置 IPC 的读超时。startup 钩子里只剩这一件 I/O，冷盘时它决定钩子墙钟。
CONFIG_DUMP_TIMEOUT: Final = 3.0

# 允许从配置里读的键（白名单：配置是外部输入，不整包透传）。
# 后两个键（连接配置名 / 连接 extras）由 `CompanionService.handle_reconnect()` 与
# `_connect_quietly()` 共同使用，解析规则只有一份：`companion.service.resolve_connect_params`。
_CONFIG_KEYS: Final = (
    "adb_address",
    "adb_path",
    "adb_connect_config",
    "adb_connect_extras",
    "verbose_diagnostics",
    "max_inline_image_mb",
    "use_env_proxy",
)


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
    """明日方舟陪玩插件（plugin_id = ``arknights_neko_plugin``）。"""

    def __init__(self, ctx: Any) -> None:
        super().__init__(ctx)
        self._runtime: MaaRuntime | None = None
        self._service: CompanionService | None = None
        self._config: dict[str, Any] = {}
        self._store = _StoreBridge(getattr(self, "store", None))
        self._last_progress: int | None = None
        # 驱动协程（``_bootstrap_and_connect``）的引用。**必须持引用**：事件循环对 task 只持
        # 弱引用，不存就可能被 GC 掉（表现是"引导跑到一半就没了"）；关停时也要能取消它。
        self._driver_task: asyncio.Task[None] | None = None
        # 引导闸：只在事件循环线程上写（单写者），所以不需要锁。
        self._booted = False
        self._config_ready = False
        # 最近一次引导失败的**结构化**原因（`类型: 摘要`，不含路径细节）。
        # 用途只有一个：`arknights_status` 在 service 没起来时仍能说出"卡在哪"，
        # 而不是回那句"引擎还没准备好" —— 后者把"构造失败"和"还没开始"混为一谈。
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
            self._config = await self._read_config()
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
        """宿主热更新配置时**重读配置**（``host.py:748-773`` 以 kwargs 调 handler）。

        这一钩子解决的是"A1865 ③"：旧版只在 ``startup`` 读一次配置，于是在插件设置页改了
        ``adb_address`` 之后，``arknights_reconnect`` 仍然拿旧值去连 —— 用户会认为"改了没用"。

        三条纪律：

        * **永不抛错**：handler 抛错宿主会**回滚配置**并把本次更新判失败
          （``host.py:764-770``）；一次磁盘抖动不该让用户刚改的设置被撤销；
        * **只重读，不重建**：runtime / service 都不重建。``adb_*`` 与两个派生配置
          （``verbose_diagnostics`` / ``max_inline_image_mb``）在 service 侧都是**现读**
          ``config_get()`` 的（``CompanionService._verbose_now`` / ``._inline_limit_bytes``），
          所以这里改一次 ``self._config`` 就全线生效；重建 service 反而会丢掉
          ``_last_push_key`` 这类节流状态；
        * **不承诺落盘**：``mode="permanent"`` 的持久化宿主还没实现（``host.py:775-792``
          直接回 ``permanent_not_implemented``），我们只回报"这个进程里已生效"。

        **直接改 ``plugin.toml`` 不会走这里** —— 那条路是重载插件（进程重启，``startup``
        重读）。README 的配置段已写明这个区别。

        ``old_config`` / ``new_config`` / ``mode`` 是按宿主签名收下的：宿主**以关键字**传入，
        少一个参数就直接 ``TypeError``（那会被宿主记成 handler 失败并回滚配置）。
        """
        try:
            self._config = await self._read_config()
            self._config_ready = True
        except Exception:  # noqa: BLE001 - 钩子抛错会让宿主回滚配置
            logger.warning(
                "config_change: re-read failed; keeping previous config (mode=%s)", mode, exc_info=True
            )
        return Ok({"config_keys": sorted(self._config), "mode": mode})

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
        description="截取明日方舟当前游戏画面看看。用户说「现在什么样 / 帮我看一眼 / 截个图」时使用。"
        "这一步只读，不会替用户点任何按钮。",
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
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_capture(save=bool(save)))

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
        description="查引擎现在走到哪一步（七态 / 下载进度 / 设备连接 / 最近一次故障码）。"
        "用户问「下到哪了 / 好没好 / 为什么还用不了 / 卡在哪」时先调它。"
        "只读：不会替你重连、不会重下引擎、不碰设备。",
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
        service = await self._ready_service()
        if service is not None:
            return self._reply(await service.handle_status())
        data = dict(self._startup_data())
        data["service_ready"] = False
        data["boot_error"] = self._boot_error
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
        description="分析某一关怎么打、卡在哪。用户提到具体关卡（如 1-7）或说自己卡关时使用。"
        "只读，不会代打，也不会截图。",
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
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_analyze_stage(stage=stage, concern=concern))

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
        description="给集成战略/肉鸽局的构筑建议。用户说「肉鸽怎么走 / 这个主题选谁」时使用。"
        "只给思路，不碰设备。",
        timeout=TIMEOUT_CAPTURE,
        parameters={
            "type": "object",
            "properties": {
                "theme": {"type": "string", "description": "主题名，不确定就留空。"},
                "current_operators": {"type": "array", "items": {"type": "string"},
                                      "description": "当前手上的干员（名字）。"},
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
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_roguelike_advice(
            theme=theme,
            # 入参整形必须在**进 service 之前**（A1865 ⑬-1）：schema 声明的是 array，但模型
            # 经常给一个逗号串，而 ``tuple("银灰,能天使")`` 会把 2 个干员拆成 6 个"干员"。
            # 切分实现只有一份（`normalize_operator_names`），入口与 service 共用 ——
            # 两份规则迟早分叉，那会让"串写法"和"list 写法"给出不同的建议。
            current_operators=normalize_operator_names(current_operators),
            hope=hope,
            layer=layer,
        ))

    # ------------------------------------------------------------------
    # 入口 5：陪玩记忆
    # ------------------------------------------------------------------
    @plugin_entry(
        id="arknights_memory",
        name="陪玩记忆",
        description="汇总陪玩记忆：**最近分析过的关卡**（干员 / 仓库识别本轮未接，那两个字段恒为 null）。"
        "读失败一律回落 null，不报错。",
    )
    async def arknights_memory(self, **_: Any) -> Any:
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_memory())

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
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_reconnect())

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
        service = await self._ready_service()
        if service is None:
            return self._no_service()
        return self._reply(await service.handle_engine_repair(clean=bool(clean)))

    # ------------------------------------------------------------------
    # 接线辅助（**不含业务判断**：只做 Ok/Err 映射与兜底）
    # ------------------------------------------------------------------
    def _reply(self, outcome: Any) -> Any:
        """``Outcome → Ok/Err`` 的**唯一**映射点。

        ``ok`` 为假时把 service 已经生成好的 ``user_text``（已脱敏、已是猫娘语气）
        直接交给 ``SdkError``；本文件**不加工**这段文字。
        """
        if outcome.ok:
            return Ok(outcome.to_entry_dict())
        text = getattr(outcome, "user_text", "") or "这一步没成喵，再试一次看看。"
        return Err(SdkError(text))

    def _no_service(self) -> Any:
        """服务层没起来的兜底（引导极早期失败时）。**只有这一句文案**。"""
        return Err(SdkError("引擎还没准备好喵，先调一次 arknights_status（或点「引擎状态」）看看卡在哪。"))

    async def _ready_service(self) -> CompanionService | None:
        """取 service；还没有就先兜底引导一次。

        存在理由：``_on_command_loop_start`` 是宿主**内部**约定（``getattr`` 取，SDK 未
        公开声明）。它若哪天被改名，引导就永远不会发生 —— 用户看到的是"插件装了但什么
        都不做"。这条兜底保证"钩子没了也能用"，代价只是第一个入口慢一次
        （``_boot`` 只构造对象 + ``create_task``，不等下载）。
        """
        if self._service is None:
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
            # 只留类型 + 摘要（截断），不写绝对路径：这个字段会进 status 的 data。
            self._boot_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            raise

    async def _boot_steps(self) -> None:
        """构造 runtime / service，然后**起驱动协程就返回**（绝不等下载）。

        只由 :meth:`_boot` 调用；闸与失败回退都在那里，这里只做正向构造。

        ``asyncio.Lock`` 的循环归属（``maa/runtime.py`` 的 ``_connect_lock``）：它在
        **这里**出生，而这里要么是常驻命令循环（钩子）、要么是入口所在的同一个循环，
        所以锁与使用者同循环 —— 这正是必须离开 startup 的一次性循环的原因。
        """
        if not self._config_ready:
            # startup 正常路径已经读过；走到这里说明钩子/startup 顺序异常（老宿主）。
            # 关于耗时（A1865 ⑬-4 的复核结论）：``config.dump()`` 走的是宿主**进程内**读
            # （``context.py::_get_local_config_payload``：先读缓存 ``_effective_config``，
            # 再读本地配置），只有本地读失败/形状不对才退化到 IPC
            # （``_send_request_and_wait_async``）。所以正常路径**不碰下行通道**，
            # 这里的墙钟是毫秒级；最坏情况是"本地配置读坏了"多等一次
            # ``CONFIG_DUMP_TIMEOUT``（3s）——而那一刻走 IPC 兜底本来就是想要的。
            self._config = await self._read_config()
            self._config_ready = True

        data_dir = Path(self.data_path())
        engine_root = Path(self.data_path("maa"))     # 唯一权威位置（不探测别处）
        cache_dir = Path(self.cache_path("maa"))

        # `use_env_proxy`（A1865 ④）：是否沿用 `HTTP(S)_PROXY`/`ALL_PROXY` 下载引擎。
        # **必须能力探测**：runtime 的构造签名一旦没有这个形参，硬传就是 TypeError →
        # 引导整体失败（比"代理不生效"糟得多）。探测写法与 `connect_forced` / `purge` 一致。
        extra_runtime_kwargs: dict[str, Any] = {}
        if _accepts_kwarg(MaaRuntime, "use_env_proxy"):
            extra_runtime_kwargs["use_env_proxy"] = _as_bool(
                self._config.get("use_env_proxy"), True   # 读不到/非法 → 默认尊重代理
            )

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
            if _state_value(runtime) in ("loaded", "ready"):
                await self._connect_quietly(runtime)
        except asyncio.CancelledError:
            # 宿主关关停时会取消这个任务：安静退出，不给关停路径添噪。
            raise
        except Exception:  # noqa: BLE001 - 驱动协程不许把异常留给 GC
            logger.warning("bootstrap driver failed", exc_info=True)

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

    async def _read_config(self) -> dict[str, Any]:
        """读配置。业务段可能是 ``[arknights]``，也可能平铺；两种都认，只取白名单键。

        ``dump()`` 显式传 ``timeout=3.0``：它是 startup 钩子里**唯一**的 I/O，宿主那边
        等的是"钩子结果"而不是"配置回来没有"，所以这条超时就是钩子墙钟的上限。
        """
        try:
            dumped = await self.config.dump(timeout=CONFIG_DUMP_TIMEOUT)
        except Exception:  # noqa: BLE001 - 配置 IPC 抖动不该连坐整个插件启动
            logger.warning("config.dump() failed; using defaults", exc_info=True)
            return {}
        if not isinstance(dumped, Mapping):
            return {}
        section = dumped.get("arknights")
        source = section if isinstance(section, Mapping) else dumped
        return {key: source[key] for key in _CONFIG_KEYS if source.get(key) is not None}

    def _on_progress(self, percent: int, message: str) -> None:
        """``progress_sink``：只记录 + 记日志。

        **不调 ``report_status``**：该 API 的签名与可用时机在本仓没有核实过，
        宁可少一次上报，也不猜着调（猜错的表现是 startup 期间一条莫名异常）。
        真正的进度呈现走 ``arknights_status`` → ``runtime.download_progress``。
        """
        self._last_progress = percent if isinstance(percent, int) else None
        logger.debug("engine progress %s%% %s", percent, message)

    async def _upload_image(self, data: bytes, mime: str) -> Mapping[str, Any]:
        """``ctx.images.upload`` 的薄包装。**只在 entry 路径上被调用**（钩子里不可用）。"""
        return await self.ctx.images.upload(data, mime=mime)

    def _startup_data(self) -> dict[str, Any]:
        """startup 的返回载荷：只回**结构化**字段，不回文案、不回路径细节。

        **本方法自己绝不能再抛**：``on_startup`` 的 ``try`` 包住的是 ``_boot()``，
        而本方法在 ``try`` **之外**执行 —— 如果这里因为 ``data_path()`` 不可用而抛，
        那个异常会越过钩子直接落到宿主，结果就是 ``startup-failed``。
        这正是"钩子永不抛错"最容易被绕过的一条缝。
        """
        runtime = self._runtime
        try:
            engine_root = str(Path(self.data_path("maa")))
        except Exception:  # noqa: BLE001 - 宿主 API 不可用时只丢这个字段
            logger.warning("data_path('maa') unavailable while reporting startup", exc_info=True)
            engine_root = ""
        return {
            "state": _state_value(runtime),
            "engine_root": engine_root,
            "service_ready": self._service is not None,
            "config_keys": sorted(self._config),
            "boot_error": self._boot_error,
        }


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


def _inline_limit_bytes(config: Mapping[str, Any]) -> int:
    """``max_inline_image_mb`` → 字节。缺省/非法一律回落 2 MB（**不放大也不缩小**）。"""
    default = 2 * 1024 * 1024
    raw = config.get("max_inline_image_mb", 2)
    try:
        megabytes = float(raw)
    except (TypeError, ValueError):
        logger.warning("max_inline_image_mb=%r 不是数字，回落 2 MB", raw)
        return default
    if megabytes <= 0:
        logger.warning("max_inline_image_mb=%r 非正，回落 2 MB", raw)
        return default
    return int(megabytes * 1024 * 1024)
