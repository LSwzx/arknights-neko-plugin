"""生命周期测试（L 组）：复刻宿主的**三次 `asyncio.run`**，锁死引导时机与循环归属。

运行方式（零依赖，不需要 pytest）::

    python tests/test_lifecycle.py
    python tests/test_lifecycle.py --only L
    python tests/test_lifecycle.py --id L03,L10
    python tests/test_lifecycle.py --list
    python tests/test_lifecycle.py --selftest      # 收集器自检（不是本文件的用例）

------------------------------------------------------------------
为什么这一组必须存在（R5 的病根，一句话版）
------------------------------------------------------------------
宿主把插件的生命周期切成**三个互不相干的事件循环**（`docs`/R5 设计 §1 F1/F2/F3）：

* **loop1** —— `on_startup` 跑在一次性 `asyncio.run()` 里，**钩子一返回，循环就被关掉、
  剩余任务被取消**；
* **loop2** —— 入口跑在常驻循环 `_async_command_loop` 里（宿主还提供了
  `_on_command_loop_start` 钩子，在入口派发**之前**、downlink 就绪**之前**被 await）；
* **loop3** —— `on_shutdown` 又起一次 `asyncio.run()`。

于是"在 startup 里 `create_task` 起下载"必然变成"下载刚起步就被取消"（R5 的实测结论），
而"把 `asyncio.Lock` / `asyncio.Event` / 后台 Task 留到下一个循环"会撞上
`RuntimeError: ... bound to a different event loop` / `ValueError: The future belongs
to a different loop`（R5 设计 §1 F8/F9/F10/F11 的本机实测）。

本组因此**不测"某个方法能不能跑"，只测四件事**：
① 引导在哪一代循环里出生；② 它是不是真的立即返回；③ 跨代操作降级而不是抛错；
④ 关停是不是真的装得进宿主 1.5s 的预算。

------------------------------------------------------------------
三条纪律（越界即错）
------------------------------------------------------------------
1. **断言打到真代码**：真 `__init__.py` 的 `on_startup` / `_on_command_loop_start` /
   `_ensure_bootstrapped` / `on_shutdown` / `_read_config`，真 `maa/runtime.py` 的
   `bootstrap` / `cancel_download` / `_run_provision` / `destroy`。**不替换被测方法本身**。
2. **只替换三个外部边界**（下面每条都在用例里写明）：
   * `plugin.sdk.plugin`（宿主 SDK，本机不存在）→ `tests/_fakesdk.py`；
   * 网络与解压 → `ProvisionPorts(fetcher=...)`（真 `safe_extract`、真 `verify_sha256`
     照跑，因为假 fetcher 交付的是**真 zip + 真 sha256**）；
   * CDLL 那一层 → `wrapper_factory`（沿用 W/R 组的 fake lib，`AsstLoadResource` 等
     调用记录是真的）。
   除此之外 `MaaRuntime(...)` 的构造被包了一层（`_RuntimeFactory`）：它必须注入上面
   两个端口、把超时缩到秒级、并把清单条目换成测试条目 —— **因为 `_boot()` 里那行构造
   没有注入点**，这是本项目里唯一可行的"从外面喂端口"的方式。
3. **不 sleep 判绿**：等条件用 `_until()`（轮询可观测事实），慢网/永久挂起用
   `threading.Event` 门控并在用例收尾**放行**（线程池的线程不是 daemon，忘了放行会让
   测试进程挂在退出阶段 —— 本文件另有 atexit 兜底，双保险）。

**未自动化 / 已知妥协**（如实登记，不藏）
----------------------------------------
* `bootstrap` / `connect` 的调用计数与 `force` 取值靠**只观测地包一层**
  （delegate 给真方法，不改行为）。理由：`force` 不进 C 调用，没有别的可观测面。
  配套的交叉断言是 fake lib 的 `AsstAsyncConnect` 调用数，防止观测层自己撒谎。
* 驱动协程的句柄没有公开名（契约只说"`create_task` 起引导"），L07/L08 因此用
  `asyncio.all_tasks()` 取"钩子创建出来的任务"，**不猜属性名**。
* L11 的 `.unpacking-*` / `.old-*` 残留是**用例手工摆出来的**（模拟"上一轮异常退出"），
  因为要在一次下载里真的产生暂存目录需要注入一个会挂住的 extractor —— 那会把
  "清理"这条断言和"解压"这条链路搅在一起。`.part` 则是真 fetcher 真写出来的。
* L12 只锁"两种段形态都读得到 + 未知键被过滤"。设计稿里"`plugin.<id>` 嵌套读不到"
  刻意**没有**写成断言：那是宿主侧的既成事实，不是本插件的义务（写死会禁止将来
  有人做防御性兼容）。
* **Y01/Y02（manifest 的 `auto_start is True` / `config.example.toml` 不得出现
  `[plugin_runtime]`）刻意没写**：team-lead 已裁决本轮 `plugin.toml` /
  `config.example.toml` 零改动（运行时自启只读 manifest，打包 profile 是 legacy
  死资产）。把一条被否掉的设计固化成测试，比没有测试更糟 —— 将来谁重启这个话头，
  先回来读这一行。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import hashlib
import importlib.util
import inspect
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

# 路径引导是 `_bootstrap` 的 import 期副作用，必须排在其它下划线模块之前。
# 不能"先调函数再 import"：CI 的 `ruff check --ignore-noqa --isolated` 让 noqa 与
# ruff.toml 双双失效，E402 无法抑制（详见 tests/_bootstrap.py）。
import _bootstrap
import _fakelib as F
import _fakesdk as S
import _runner as R
from _runner import case

PLUGIN_ROOT = _bootstrap.PLUGIN_ROOT
PKG = "arknights_plugin"

_GATE_SECONDS = 15.0
"""门控等待上限。远大于任何用例的合理耗时，只用于"线程永远不卡死"。"""


# --------------------------------------------------------------------------- #
# 临时目录：进程退出时才删（断言要在 with 之外看磁盘事实）
# --------------------------------------------------------------------------- #
_TMP_LEFTOVERS: list[str] = []


@atexit.register
def _drop_tmpdirs() -> None:
    for path in _TMP_LEFTOVERS:
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def _tmpdir():
    directory = tempfile.mkdtemp(prefix="neko-l-")
    _TMP_LEFTOVERS.append(directory)
    yield Path(directory)


# --------------------------------------------------------------------------- #
# 加载被测对象：真 `__init__.py` + 真子包（只假宿主 SDK）
# --------------------------------------------------------------------------- #
_MODULES: dict[str, Any] | None = None
_LOAD_ERROR: str | None = None


def _load_plugin_modules() -> dict[str, Any]:
    """把插件根**真的执行一遍**（`__init__.py` 就是被测对象之一）。

    与 S 组的差别只有一处：S 组造"只有 ``__path__``"的占位包把 ``__init__.py`` 绕过去，
    因为 S 组测的是 `companion/*`；L 组测的正是接线层，所以必须
    `spec_from_file_location(..., submodule_search_locations=[PLUGIN_ROOT])` 真执行它，
    并让 `plugin.sdk.plugin` 由 `tests/_fakesdk.py` 顶上。

    ``sys.modules[PKG]`` 先注册再 exec：`__init__.py` 里的相对 import
    （`from .companion import ...`）要靠这个键找到包，否则子模块会被加载成第二份。
    """
    global _MODULES, _LOAD_ERROR
    if _MODULES is not None:
        return _MODULES
    if _LOAD_ERROR is not None:                       # pragma: no cover
        raise R.Blocked(_LOAD_ERROR)
    try:
        S.install()
        spec = importlib.util.spec_from_file_location(
            PKG,
            PLUGIN_ROOT / "__init__.py",
            submodule_search_locations=[str(PLUGIN_ROOT)],
        )
        assert spec is not None and spec.loader is not None, "无法为插件根造 module spec"
        module = importlib.util.module_from_spec(spec)
        sys.modules[PKG] = module
        spec.loader.exec_module(module)
        loaded = {
            "plugin": module,
            "runtime": importlib.import_module(f"{PKG}.maa.runtime"),
            "wrapper": importlib.import_module(f"{PKG}.maa.wrapper"),
            "errors": importlib.import_module(f"{PKG}.maa.errors"),
        }
        # 报告里只要红/绿：被测模块自己的 logger.exception 别把 traceback 灌进输出。
        # （父 logger 的级别会作用到全部子模块，所以一条就够。）
        logging.getLogger(PKG).setLevel(logging.CRITICAL)
    except Exception as exc:                          # noqa: BLE001 - 加载失败按"阻塞"上报
        _LOAD_ERROR = (
            f"无法加载被测对象（{type(exc).__name__}: {exc}）。"
            "L 组依赖 maa/runtime.py、maa/wrapper.py、maa/errors.py 与插件根 __init__.py 真实落盘。"
        )
        raise R.Blocked(_LOAD_ERROR) from exc
    _MODULES = loaded
    return _MODULES


def _P() -> Any:
    """插件根模块（`ArknightsNekoCompanion` 在那里）。"""
    return _load_plugin_modules()["plugin"]


def _M() -> Any:
    """`arknights_plugin.maa.runtime`（**必须**与被测代码同一个模块实例）。"""
    return _load_plugin_modules()["runtime"]


def _W() -> Any:
    return _load_plugin_modules()["wrapper"]


# --------------------------------------------------------------------------- #
# 样本：一个"窄但合法"的引擎包（真 zip、真 sha256、真 safe_extract）
# --------------------------------------------------------------------------- #
_RELEASE_URL = (
    "https://github.com/MaaAssistantArknights/MaaAssistantArknights"
    "/releases/download/v9.9.9/MAA-test-only.zip"
)
_ARCHIVE_NAME = "MAA-test-only.zip"

_PAYLOAD: bytes | None = None
_SPEC: Any = None


def _payload_bytes() -> bytes:
    """`resource/config.json` + 根目录的 `MaaCore.dll`（`ZIP_STORED`，压缩比闸门不掺和）。"""
    global _PAYLOAD
    if _PAYLOAD is None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("resource/config.json", b'{"name":"fake-neko-engine"}')
            archive.writestr("resource/tasks.json", b'{"tasks":[]}')
            archive.writestr("MaaCore.dll", bytes(range(256)) * 8)
        _PAYLOAD = buffer.getvalue()
    return _PAYLOAD


def _spec() -> Any:
    """测试用清单条目。**为什么必须换掉 `_boot()` 传进来的真表**：

    真表的 `sha256` 是上游 295 MB 资产的哈希，假 fetcher 不可能产出它 —— 不换掉
    `verify_archive` 就必然 mismatch，L07/L08 永远到不了 `loaded`。换的是**输入的常量**，
    校验（`verify_sha256`）与解压（`safe_extract`）都还是真代码。
    """
    global _SPEC
    if _SPEC is None:
        payload = _payload_bytes()
        _SPEC = _M().ReleaseSpec(
            version="v9.9.9",
            platform="windows-x64",
            url=_RELEASE_URL,
            sha256=hashlib.sha256(payload).hexdigest(),
            size=len(payload),
            core_hint="MaaCore.dll",
            rel_subtrees=("", "bin", "lib"),
            archive_name=_ARCHIVE_NAME,
        )
    return _SPEC


# --------------------------------------------------------------------------- #
# 假端口：fetcher（网络层）/ extractor（解压层）
# --------------------------------------------------------------------------- #
_ALL_GATES: list[Any] = []
"""所有带门控的假端口（fetcher + extractor）。都只需 `.release()`。"""


@atexit.register
def _release_all_gates() -> None:
    """兜底放行：任何用例忘了 release 都不许把测试进程挂在退出阶段。

    线程池的 worker 不是 daemon，解释器退出时会被 `concurrent.futures` 的
    `threading._register_atexit` 钩子 join —— 而那个钩子**早于**普通 atexit 跑，
    所以"每个用例自己 release"必须真的执行；这里是最后一道保险。
    """
    for gate in _ALL_GATES:
        gate.release()


def _safe_progress(on_progress, done: int, total: int) -> None:
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception:  # noqa: BLE001 - 回调故障/循环已关闭都不得污染被测行为
        pass


class _GatedFetcher:
    """假下载器。形状照 `atomic_download`：**先写 `.part`、成功后 `os.replace`**。

    形状必须照抄真实下载器：L11 要断言"取消后 `.part` 不残留"，如果假 fetcher 直接
    写最终名，那条断言测的就是想象中的库（上一轮的教训）。

    Args:
        payload: 交付的字节。哈希由 :func:`_spec` 现算，所以 `verify_sha256` 会真过。
        hang_calls: 前 N 次调用**真的卡住**（模拟慢网 / 永久挂起），第 N+1 次起立即成功。
            ``None`` = 每次都卡住。卡住用 ``threading.Event`` 且**带超时**：
            线程池的线程不是 daemon。
        commit_after_hang: 卡住的那次被放行后要不要真的落盘。默认 ``True``；
            L08 设 ``False``（那次下载已经被取消，落盘只会和第二次下载抢同一个文件名，
            把"驱动协程有没有被取消"这条断言变成一次偶发的 `PermissionError`）。
            真实的 `atomic_download` 在收到协作取消后也是**放弃落盘**，所以 ``False``
            比 ``True`` 更接近真实取消路径。
    """

    def __init__(
        self,
        payload: bytes,
        *,
        hang_calls: int | None = 1,
        commit_after_hang: bool = True,
    ) -> None:
        self.payload = bytes(payload)
        self.hang_calls = hang_calls
        self.commit_after_hang = commit_after_hang
        self.calls = 0
        self.parts_written = 0
        self.completed = 0
        self._gate = threading.Event()
        self._started = threading.Event()
        self._lock = threading.Lock()
        _ALL_GATES.append(self)

    # -- 观测/控制面 ---------------------------------------------------- #
    def release(self) -> None:
        self._gate.set()

    def wait_started(self, timeout: float = 10.0) -> bool:
        return self._started.wait(timeout)

    def wait_completed(self, count: int = 1, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if self.completed >= count:
                    return True
            time.sleep(0.005)
        return False

    # -- 端口本体 -------------------------------------------------------- #
    def __call__(self, release: Any, target: Any, on_progress: Any) -> Path:
        target = Path(target)
        with self._lock:
            self.calls += 1
            index = self.calls
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        part.write_bytes(self.payload)
        with self._lock:
            self.parts_written += 1
        self._started.set()

        if self.hang_calls is None or index <= self.hang_calls:
            if not self._gate.wait(_GATE_SECONDS):    # pragma: no cover - 超时只是不许挂死
                self._gate.set()
            if not self.commit_after_hang:
                with self._lock:
                    self.completed += 1
                return target

        try:
            os.replace(part, target)
        except OSError:
            # 收尾阶段 runtime 可能已经把 `.part` 清掉了（取消路径的正常行为）。
            # 这里**不抛**：没人再 await 这个 future，抛了只会变成
            # "Future exception was never retrieved" 的噪音。
            with self._lock:
                self.completed += 1
            return target
        _safe_progress(on_progress, len(self.payload), len(self.payload))
        with self._lock:
            self.completed += 1
        return target


def _instant_fetcher() -> _GatedFetcher:
    return _GatedFetcher(_payload_bytes(), hang_calls=0)


def _hanging_fetcher() -> _GatedFetcher:
    return _GatedFetcher(_payload_bytes(), hang_calls=None)


class _GatedExtractor:
    """假解压器：**卡在解压阶段**，把 runtime 留在 `VERIFIED` 上（L13 专用）。

    签名照 `ProvisionPorts.extractor`：``(archive, target_dir, release) -> Path``。
    放行之后真的产出一套最小布局（`resource/` + 核心库），这样万一取消没赶上，
    被测链路也能继续往下走 —— 用例不该因为"假端口不完整"而假红。

    为什么要一个会挂住的 extractor：`VERIFIED` 是取消路径上**唯一**一个"磁盘上还没有
    engine_root"的中间态。取消落在这里时若只降级 `DOWNLOADING`，就会留下
    "verified + cancelled" 的自相矛盾快照（`ensure_ready()` 会按 VERIFIED 报
    `engine_unpacked`，而磁盘上什么都没有）—— L13 守的就是这个分支。
    """

    def __init__(self) -> None:
        self.calls = 0
        self._gate = threading.Event()
        self._started = threading.Event()
        self._lock = threading.Lock()
        _ALL_GATES.append(self)

    def release(self) -> None:
        self._gate.set()

    def wait_started(self, timeout: float = 10.0) -> bool:
        return self._started.wait(timeout)

    def __call__(self, archive: Any, target_dir: Any, release: Any = None) -> Path:
        target = Path(target_dir)
        with self._lock:
            self.calls += 1
        self._started.set()
        if not self._gate.wait(_GATE_SECONDS):        # pragma: no cover - 只是不许挂死
            self._gate.set()
        try:
            (target / "resource").mkdir(parents=True, exist_ok=True)
            (target / "resource" / "config.json").write_bytes(b'{"name":"fake-neko-engine"}')
            (target / "MaaCore.dll").write_bytes(bytes(range(256)) * 8)
        except OSError:
            # 取消之后 runtime 已经把暂存目录删了：这里**不抛**（没人再读这个 future，
            # 抛了只会变成 "Future exception was never retrieved" 的噪音）。
            return target
        return target


# --------------------------------------------------------------------------- #
# 装配：真 runtime + 注入端口（唯一注入点，理由写在这里）
# --------------------------------------------------------------------------- #
class _RuntimeFactory:
    """`MaaRuntime` 的构造器替身：**造的是真对象**，只把外部边界与超时换掉。

    为什么必须有它：修复后的 `_boot()` / 引导钩子里那行 `MaaRuntime(...)` 没有注入点
    （生产代码不该为了测试多开参数），所以只能在模块命名空间上把类换成这个工厂。
    工厂内部 `self.real(**merged)` 造的是**真的** `MaaRuntime`：
    `bootstrap` / `_run_provision` / `cancel_download` / `destroy` 全部是真实现。

    另外它还做两件**只观测**的事：把 `bootstrap` / `connect` 包一层记下调用参数
    （delegate 给真方法，行为不变）。`force` 不进 C 调用，没有别的可观测面；
    交叉断言是 fake lib 的 `AsstAsyncConnect` 计数，防止观测层撒谎。
    """

    def __init__(
        self,
        *,
        fetcher: _GatedFetcher,
        extractor: Any = None,
        fake: Any = None,
        overrides: dict[str, Any] | None = None,
        bootstrap_delay: float = 0.0,
    ) -> None:
        self.real = _M().MaaRuntime
        self.ports_cls = _M().ProvisionPorts
        self.wrapper_cls = _W().MaaCoreWrapper
        self.fake = F.FakeMaaCore() if fake is None else fake
        self.fetcher = fetcher
        self.extractor = extractor
        self.overrides = dict(overrides or {})
        # L15 专用：让 `bootstrap()` 故意变慢，模拟"引擎已在磁盘 → 要装载/校验几十秒"
        # 的那条路径。它只加在**观测层**（spy 的 await 前），真 bootstrap 照旧执行。
        self.bootstrap_delay = float(bootstrap_delay)
        self.instances: list[Any] = []
        self.kwargs: list[dict[str, Any]] = []
        self.bootstrap_calls: list[dict[str, Any]] = []
        self.connect_calls: list[dict[str, Any]] = []

    def wrapper_factory(self, **kwargs: Any) -> Any:
        """只换 CDLL 那一层：`AsstLoadResource` / `AsstCreateEx` 的调用记录都是真的。"""
        return self.wrapper_cls(dll_loader=self.fake.as_loader(), **kwargs)

    def __call__(self, **kwargs: Any) -> Any:
        self.kwargs.append(dict(kwargs))
        merged: dict[str, Any] = dict(kwargs)
        merged.update(
            {
                "release": _spec(),
                "provision_ports": self.ports_cls(fetcher=self.fetcher, extractor=self.extractor),
                "wrapper_factory": self.wrapper_factory,
                "max_image_buffer_bytes": 4 << 20,
                "max_buffer_grow": 8,
                "connect_timeout": 1.0,
                "capture_timeout": 1.0,
                "resolution_grace": 0.05,
                "load_timeout": 10.0,
            }
        )
        merged.update(self.overrides)     # 用例级覆盖放最后（例如把 connect 超时压到 0.3s）
        runtime = self.real(**merged)
        self._instrument(runtime)
        self.instances.append(runtime)
        return runtime

    def _instrument(self, runtime: Any) -> None:
        bootstrap, connect = runtime.bootstrap, runtime.connect

        async def bootstrap_spy(*args: Any, **kwargs: Any) -> Any:
            self.bootstrap_calls.append(dict(kwargs))
            if self.bootstrap_delay:
                await asyncio.sleep(self.bootstrap_delay)
            return await bootstrap(*args, **kwargs)

        async def connect_spy(*args: Any, **kwargs: Any) -> Any:
            self.connect_calls.append(dict(kwargs))
            return await connect(*args, **kwargs)

        runtime.bootstrap = bootstrap_spy
        runtime.connect = connect_spy


_CONFIG: dict[str, Any] = {"adb_address": "127.0.0.1:5555", "adb_connect_config": "General"}
"""L 组的默认配置：**有地址**，否则 `_connect_quietly` 永远走不到"真发 Connect"。"""


def _new_plugin(
    root: Path | str,
    *,
    config: Any = None,
    dump_delay: float = 0.0,
    store: Any = None,
) -> Any:
    ctx = S.FakeCtx(
        root,
        config=_CONFIG if config is None else config,
        dump_delay=dump_delay,
        store=store,
    )
    return _P().ArknightsNekoCompanion(ctx)


@contextlib.contextmanager
def _under_test(
    tmp: Path,
    *,
    fetcher: _GatedFetcher,
    extractor: Any = None,
    config: Any = None,
    dump_delay: float = 0.0,
    overrides: dict[str, Any] | None = None,
    bootstrap_delay: float = 0.0,
    home: str = "home",
    store: Any = None,
):
    """装上工厂 → 造插件 → 用完后**一定**还原命名空间并放行门控。"""
    plugin_module = _P()
    factory = _RuntimeFactory(
        fetcher=fetcher,
        extractor=extractor,
        overrides=overrides,
        bootstrap_delay=bootstrap_delay,
    )
    original = plugin_module.MaaRuntime
    plugin_module.MaaRuntime = factory
    try:
        yield _new_plugin(
            tmp / home, config=config, dump_delay=dump_delay, store=store
        ), factory
    finally:
        plugin_module.MaaRuntime = original
        fetcher.release()


# --------------------------------------------------------------------------- #
# 通用小工具
# --------------------------------------------------------------------------- #
def _state(runtime: Any) -> str:
    """`state` 的字符串值。**只读 `.value`**（与 `__init__._state_value` 同一口径）。"""
    if runtime is None:
        return "absent"
    value = getattr(getattr(runtime, "state", None), "value", None)
    return value if isinstance(value, str) else "absent"


def _err_text(result: Any) -> str:
    error = getattr(result, "error", None)
    return str(error) if error is not None else str(result)


async def _until(cond, *, timeout: float, what: str) -> None:
    """等一个**可观测条件**成立；超时抛 AssertionError（不静默继续）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() >= deadline:
            raise AssertionError(f"等待条件超时（{timeout}s）：{what}")
        await asyncio.sleep(0.005)


def _spawned_tasks() -> list[asyncio.Task]:
    """当前循环里**除自己以外**还活着的任务（钩子创建出来的那批）。"""
    current = asyncio.current_task()
    return [task for task in asyncio.all_tasks() if task is not current and not task.done()]


def _run_phase(fn) -> BaseException | None:
    """跑一个"循环代际"，把异常**收下来**而不是让它中断整条用例。

    L06 的断言是"三段都不抛"，所以必须逐段拿到异常类型再统一判；
    直接让它冒泡只会得到第一条的 traceback。
    """
    try:
        fn()
    except BaseException as exc:                      # noqa: BLE001 - 用例要观察所有失败形态
        return exc
    return None


def _fail_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"


def _pending_calls(runtime: Any) -> int:
    """adapter 当前挂起的 C 异步调用数（`0` = 它没在等任何回调）。"""
    adapter = getattr(runtime, "adapter", None)
    if adapter is None:
        return 0
    return int(adapter.stats().pending_calls)


def _emit_call_ok(runtime: Any, call_id: int) -> None:
    """模拟 C++ 线程投递一条成功的 `AsyncCallInfo`（连接 / 截图共用这一条形状）。

    `adapter._on_thread_event` 是**真**入口（A/W 组也用它注入事件），不是替身：
    它后面走的 json 解析、有界 `deque`、`call_soon_threadsafe`、`_dispatch` 全是真代码。
    """
    payload = {
        "what": "AsyncCallInfo",
        "async_call_id": call_id,
        "details": {"ret": True, "cost": 1},
    }
    runtime.adapter._on_thread_event(0, json.dumps(payload), None)


async def _invoke_with_call(runtime: Any, starter, *, call_id: int, timeout: float = 10.0) -> Any:
    """跑一个"会触发 C 异步调用"的入口，并在它挂起时把终态事件投进去。

    为什么需要它：`adapter.capture()` / `adapter.connect()` 等的终态**只能**来自 C 线程
    回调（`AsyncCallInfo`）。没人投事件，唯一的结局就是 `CaptureTimeout` —— 那不是被测
    行为，而是"用例忘了模拟 C 线程"。所以这里等"挂起数 > 0"再投，投完等它返回。
    """
    task = asyncio.ensure_future(starter())
    try:
        await _until(
            lambda: task.done() or _pending_calls(runtime) > 0,
            timeout=timeout,
            what="入口在等 C 回调（挂起调用注册）",
        )
        if not task.done() and _pending_calls(runtime) > 0:
            _emit_call_ok(runtime, call_id)
        await asyncio.wait({task}, timeout=timeout)
        assert task.done(), f"投递终态事件后入口仍未返回（等了 {timeout}s）"
        return task.result()
    finally:
        if not task.done():  # pragma: no cover - 失败路径也别把任务留给循环收尾
            task.cancel()


async def _drive_connect(runtime: Any, factory: _RuntimeFactory, *, timeout: float = 30.0) -> None:
    """等引导链把引擎装起来，并在 `connect` 挂起时把终态事件投进去。"""
    await _until(
        lambda: _pending_calls(runtime) > 0 or _state(runtime) in ("ready", "failed"),
        timeout=timeout,
        what="引擎装载完成并进入连接等待",
    )
    if _pending_calls(runtime) > 0:
        _emit_call_ok(runtime, factory.fake.connect_returns)
    await _until(
        lambda: _state(runtime) in ("ready", "failed"),
        timeout=timeout,
        what="连接拿到终态（READY / FAILED）",
    )


def _engine_root(plugin: Any) -> Path:
    return Path(plugin.data_path("maa"))


def _cache_root(plugin: Any) -> Path:
    return Path(plugin.cache_path("maa"))


async def _wait_state(plugin: Any, want: str, *, timeout: float = 15.0) -> None:
    """等 runtime 状态到 `want`（用例里既能被 `asyncio.run` 用、也能被别的 phase 复用）。"""
    runtime = plugin._runtime
    await _until(lambda: _state(runtime) == want, timeout=timeout, what=f"状态到 {want}")


def _install_engine(plugin: Any) -> Path:
    """在 hook 之前把一套「看起来已安装」的引擎摆到磁盘上（lib + `resource/` + 标记）。

    为什么要这个：`bootstrap()` 看到布局齐全会直接 `UNPACKED → _load_engine() → LOADED`，
    于是 runtime 手里有**真** wrapper + **真** handle。
    `destroy_nowait()` 只在 `wrapper is not None and handle` 时才记
    `destroy_nowait_calls += 1`，也只有这条路上它才会真的发 `AsstStop/AsstDestroy` ——
    L09 要断的就是这条「有实例」的兜底（无实例时它走 `close()` 分支，计数本来就是 0）。
    """
    root = _engine_root(plugin)
    root.mkdir(parents=True, exist_ok=True)
    (root / "MaaCore.dll").write_bytes(bytes(range(256)) * 8)
    (root / "resource").mkdir(exist_ok=True)
    (root / "resource" / "config.json").write_bytes(b'{"name":"fake-neko-engine"}')
    (root / "engine.json").write_text(
        json.dumps(
            {
                "source": "manual",
                "version": "unknown",
                "sha256": None,
                "written_at": "2026-01-01T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    return root


# --------------------------------------------------------------------------- #
# L01 · startup 不产生后台任务
# --------------------------------------------------------------------------- #
async def _l01_phase(plugin: Any) -> tuple[Any, list[asyncio.Task]]:
    result = await plugin.on_startup()
    pending = _spawned_tasks()
    return result, pending


@case("L01", "lifecycle", "startup")
def test_l01_startup_spawns_no_background_task():
    """L01 · `on_startup` 只读配置：**不构造 runtime、不起后台任务**。

    上游契约：`asyncio.run()` 在钩子返回后**立刻关循环并取消剩余任务**，所以 startup 里
    `create_task` 出来的下载任务必死（R5 设计 F1/F19）。症状是"首次下载刚起步就被取消"。

    断言三条，缺一不可：
      ① 返回 `Ok` 且 `data.state == "absent"`、`service_ready is False`（如实报告"还没起"）；
      ② `_runtime` 仍是 `None`（或至少 `download_task is None`）——"没起任务"这件事
         必须能从**状态**上看到，而不是靠"我在代码里没写 create_task"；
      ③ 钩子返回时循环里**没有**除自己以外的活任务 —— 这一条才是"任务会被取消"的直接否证。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, factory):
            result, pending = asyncio.run(_l01_phase(plugin))
            runtime = getattr(plugin, "_runtime", None)
            task = getattr(runtime, "download_task", None)

            assert isinstance(result, S.Ok), (
                f"on_startup 的返回值不是 Ok：{result!r} —— 钩子抛错/返回 Err 会被宿主判 startup-failed"
            )
            data = result.value if isinstance(result.value, dict) else {}
            assert data.get("state") == "absent", (
                f"startup 的 data.state 应为 'absent'，实际 {data.get('state')!r}"
                "（没构造 runtime 时状态就是 absent；写别的值等于撒谎）"
            )
            assert data.get("service_ready") is False, (
                f"startup 的 data.service_ready 应为 False，实际 {data.get('service_ready')!r}"
            )

            assert factory.instances == [], (
                "on_startup 里仍然构造了 MaaRuntime（引导必须挪到常驻循环的钩子里）"
            )
            assert runtime is None or task is None, (
                "on_startup 起了一个后台引导任务：它会在这个一次性循环关闭时被取消（首次下载必死）"
            )
            assert pending == [], (
                f"on_startup 返回时循环里还有活任务 {[t.get_name() for t in pending]} —— "
                "宿主 `asyncio.run()` 收尾会取消它们，等于任务从没被起过"
            )


# --------------------------------------------------------------------------- #
# L02 · startup 不拖时间
# --------------------------------------------------------------------------- #
@case("L02", "lifecycle", "startup", "budget")
def test_l02_startup_does_not_stall():
    """L02 · 假 `config.dump` 故意 sleep 0.1s，`on_startup` 墙钟必须 < 2s。

    为什么拿 `config.dump` 当标尺：它是 startup 里**唯一**还剩的 IO（构造对象不算）。
    只要有人把"校验/解压/装载"塞回钩子里，这里的墙钟就会越过 2s —— 而 2s 是设计
    给的 startup 预算（宿主外层 30s、per-plugin 关停 1.5s 都不是瓶颈，钩子自己才是）。

    配套断言：`config.dump` 必须**真的被调过一次**。否则"什么都不做"的实现也能过，
    而"什么都不做"恰恰是这条用例的反面。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), dump_delay=0.1) as (plugin, _factory):
            started = time.perf_counter()
            result = asyncio.run(plugin.on_startup())
            cost = time.perf_counter() - started

            assert isinstance(result, S.Ok), f"on_startup 没有返回 Ok：{result!r}"
            assert plugin.config.calls == 1, (
                f"config.dump() 被调了 {plugin.config.calls} 次（应为 1）—— "
                "startup 必须读配置，否则下面的墙钟数字没有意义"
            )
            assert cost < 2.0, (
                f"on_startup 墙钟 {cost:.2f}s ≥ 2s：钩子里还有阻塞动作（配置 0.1s + 构造应当远小于 1s）"
            )


# --------------------------------------------------------------------------- #
# L03 · 钩子在常驻循环里起引导
# --------------------------------------------------------------------------- #
async def _l03_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    await plugin._on_command_loop_start()
    cost = loop.time() - started

    runtime = getattr(plugin, "_runtime", None)
    task = getattr(runtime, "download_task", None)
    seen = {
        "cost": cost,
        "runtime": runtime,
        "task": task,
        "task_loop_is_current": task is not None and task.get_loop() is loop,
        # **结构判据**（A1920）：fetcher 卡在门控上，下载**不可能**结束；所以"钩子返回时
        # 任务还没 done"是"钩子没有等下载"的直接证据 —— 与机器多快无关。
        # 墙钟只是兜底（见断言处的说明）：0.5s 那种阈值在有人并行跑 suite 的机器上会假红
        # （实测同一棵树 0.09~0.83s）。
        "task_pending": task is not None and not task.done(),
        "bootstrap_calls": len(factory.bootstrap_calls),
        "state": _state(runtime),
        "service": getattr(plugin, "_service", None),
        "instances": len(factory.instances),
    }
    if runtime is not None:
        await runtime.cancel_download()      # 收尾：不把 pending 任务留给循环关闭
    return seen


@case("L03", "lifecycle", "command-loop")
def test_l03_hook_starts_bootstrap_on_resident_loop():
    """L03 · `_on_command_loop_start`：构造 runtime/service，`create_task` 起引导后**立即返回**。

    宿主在 `_async_command_loop` 开头 await 这个钩子（入口派发之前、downlink 就绪之前），
    而这就是**唯一**活得比 startup 久的循环（R5 设计 F2/F6）。所以引导任务必须在这里出生。

    断言：
      ① `_runtime` 与 `_service` 都构造好了（契约：钩子负责构造，入口只负责用）；
      ② `download_task` 非 None，且 `task.get_loop() is asyncio.get_running_loop()`
         —— **循环归属**才是这条用例的正题：任务属于别的循环 = 后面所有 await 都会
         `ValueError: The future belongs to a different loop`；
      ③ **结构判据（主）**：钩子返回时 `download_task` **还没 done**（fetcher 卡在门控上，
         下载不可能结束）—— "钩子没有等下载"的直接证据，与机器快慢无关；
         另一半是 `bootstrap()` 确实被调过（否则"没等"只是因为压根没引导）；
      ④ `_ensure_bootstrapped` 存在（入口兜底的名字，契约里写死了）；
      ⑤ **宽松墙钟兜底**：钩子墙钟 **< 2.0s**，只用来抓"真的阻塞了几秒"这种退化。

    **为什么不再用 0.5s**（A1920 实测）：0.5s 是"钩子里没等下载"的**代理指标**，它测的
    其实是"这台机器此刻有多闲"。云雨在同一棵树上连跑时撞到 `0.59s / 0.83s`（同机有人并行
    跑 suite），随后 5 次全绿（`0.09 / 0.10 / 0.37 / 0.09 / 0.10`）—— 那是负载抖动，不是回归。
    结构判据（③）才是意图，墙钟只做"数量级"兜底，不跟调度抖动抢毫秒。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, factory):
            assert hasattr(plugin, "_ensure_bootstrapped"), (
                "缺少 `_ensure_bootstrapped()`：老宿主没有 `_on_command_loop_start` 钩子时，"
                "第一个入口必须能懒引导，否则这个插件在老宿主上永远停在 absent"
            )
            assert hasattr(plugin, "_on_command_loop_start"), (
                "缺少 `_on_command_loop_start()`：宿主的常驻循环钩子（F6）"
            )
            seen = asyncio.run(_l03_phase(plugin, factory))

            assert seen["instances"] == 1, (
                f"钩子里构造了 {seen['instances']} 个 MaaRuntime（应恰好 1 个）"
            )
            assert seen["runtime"] is not None, "钩子没有构造 runtime"
            assert seen["service"] is not None, (
                "钩子没有构造 CompanionService —— 入口会在第一个用户请求上拿到 _no_service()"
            )
            assert seen["task"] is not None, (
                "钩子没有起后台引导任务（`download_task` 仍是 None）"
            )
            assert seen["task_loop_is_current"] is True, (
                "引导任务的循环不是当前常驻循环：宿主关掉 startup 循环后它会被取消，"
                "而跨循环 await 它会抛 ValueError（R5 设计 F10）"
            )
            assert seen["state"] == "downloading", (
                f"引导起来之后状态应是 'downloading'，实际 {seen['state']!r}"
            )
            # ③ 主判据（结构）：钩子返回时下载**还没完** → 它没等下载
            assert seen["task_pending"] is True, (
                "钩子返回时 `download_task` 已经 done —— fetcher 卡在门控上，"
                "任务本不可能结束，唯一解释是钩子 await 了它（或等它收尾）"
            )
            assert seen["bootstrap_calls"] >= 1, (
                "`bootstrap()` 一次都没被调 —— 那「没等下载」只是因为压根没引导，"
                "这条用例会变成空转"
            )
            # ⑤ 兜底（宽松墙钟）：只抓"真的阻塞了几秒"
            assert seen["cost"] < 2.0, (
                f"钩子墙钟 {seen['cost']:.2f}s ≥ 2.0s：钩子里真的阻塞了（它 await 期间"
                "宿主上行还没就绪，整个插件上行被拖住）—— 松阈值只放过调度抖动，"
                "放过不了「等下载」这种秒级退化"
            )


# --------------------------------------------------------------------------- #
# L04 · 钩子幂等
# --------------------------------------------------------------------------- #
async def _l04_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    first_task = runtime.download_task
    await plugin._on_command_loop_start()      # 宿主热重载/重复 init 时可能被再 await 一次
    second_task = runtime.download_task
    seen = {
        "same_runtime": plugin._runtime is runtime,
        "first_task": first_task,
        "second_task": second_task,
        "instances": len(factory.instances),
        "state": _state(runtime),
    }
    await runtime.cancel_download()
    return seen


async def _l04_concurrent_phase(plugin: Any) -> None:
    """10 个协程**在同一轮**里抢 `_ensure_bootstrapped()`（含让出点）。

    `_boot()` 的闸必须写在第一个 await **之前**才有这个效果；如果谁把闸挪到
    `await self._read_config()` 之后，10 个协程就会各造一个 runtime。
    """
    gate = asyncio.Event()

    async def one() -> None:
        await gate.wait()               # 10 个协程尽量同时起跑
        await plugin._ensure_bootstrapped()

    tasks = [asyncio.ensure_future(one()) for _ in range(10)]
    gate.set()
    await asyncio.wait(tasks, timeout=20.0)
    for task in tasks:
        if not task.done():             # pragma: no cover - 兜底，别留 pending
            task.cancel()
    leftover = [task for task in tasks if task.cancelled()]
    assert not leftover, f"并发兜底引导有 {len(leftover)} 个协程没跑完（闸把某个协程挂住了？）"


@case("L04", "lifecycle", "command-loop", "idempotent")
def test_l04_hook_is_idempotent():
    """L04 · 幂等：两次钩子 + 10 并发兜底引导，`MaaRuntime` 与 `bootstrap` 都只发生 1 次/实例。

    幂等为什么是硬要求：宿主热重载、`_on_command_loop_start` 被重复 await 都会走到这里。
    第二次再起一个下载任务 = 两个下载器往同一个 `engine_root` 里写，`safe_extract` 的
    `mkdir(exist_ok=False)` 会直接失败，且 `.part` 互相覆盖（半包 → 下次 hash mismatch）。

    两段断言（第二段是 sandbox 真机 e_gate 的加强版，`[FACT]` 引它作佐证）：

    * **段一**：连调两次钩子 → `bootstrap` 计数 == 1、runtime 只 1 个、两次拿到的
      `download_task` 是**同一个对象**（不是"又起了一个恰好同名的"）；
    * **段二**：换一个新例（没调过钩子），让 **10 个协程在同一轮里**同时进
      `_ensure_bootstrapped()`（`config.dump` 带 10ms 延迟，制造真实让出点）→
      仍然只多造 **1** 个 runtime、只多调 **1** 次 bootstrap。
      这条比"两个协程先后到"强得多：它锁的是"闸在第一个 await 之前"。

    **测不出**的形态（如实登记）：如果实现把闸写在 `await _read_config()` 之后，段二会红；
    但如果它只在**同一协程**里连调两次才异常，段二测不出 —— 那种形态由段一覆盖。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, factory):
            seen = asyncio.run(_l04_phase(plugin, factory))

            assert seen["instances"] == 1, (
                f"两次钩子造了 {seen['instances']} 个 MaaRuntime（应 1 个）"
            )
            assert seen["same_runtime"] is True, "第二次钩子把 runtime 换掉了（会丢掉正在跑的下载）"
            assert len(factory.bootstrap_calls) == 1, (
                f"bootstrap 被调了 {len(factory.bootstrap_calls)} 次（应 1 次）："
                "第二次钩子必须早退，不能重新引导"
            )
            assert seen["first_task"] is not None and seen["first_task"] is seen["second_task"], (
                "两次钩子拿到的 `download_task` 不是同一个任务 —— 第二次又起了一次下载"
            )
            assert seen["state"] == "downloading", f"状态应停在 downloading，实际 {seen['state']!r}"

        # 段二：10 并发兜底引导（新实例、真实让出点）
        with _under_test(
            tmp,
            fetcher=_hanging_fetcher(),
            dump_delay=0.01,
            home="home-concurrent",
        ) as (other, factory2):
            before_instances = len(factory2.instances)
            before_bootstrap = len(factory2.bootstrap_calls)
            asyncio.run(_l04_concurrent_phase(other))

            created = len(factory2.instances) - before_instances
            booted = len(factory2.bootstrap_calls) - before_bootstrap
            assert created == 1, (
                f"10 个并发 `_ensure_bootstrapped()` 造出了 {created} 个 MaaRuntime（应 1 个）："
                "幂等闸必须在**第一个 await 之前**置位（`_booted = True` 要写在"
                " `await self._boot_steps()` / `await self._read_config()` 之前）"
            )
            assert booted == 1, (
                f"10 个并发兜底引导调了 {booted} 次 bootstrap（应 1 次）"
            )
            runtime = other._runtime
            assert runtime is not None and runtime.download_task is not None, (
                "并发兜底之后仍应恰有 1 个下载任务"
            )
            asyncio.run(runtime.cancel_download())


# --------------------------------------------------------------------------- #
# L05 · 入口不阻塞（下载中）+ 入口懒引导兜底
# --------------------------------------------------------------------------- #
async def _l05_phase(plugin: Any, plugin2: Any) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    await _until(lambda: _state(runtime) == "downloading", timeout=10.0, what="首次下载进入 downloading")

    started = time.perf_counter()
    captured = await plugin.arknights_capture(save=False)
    capture_cost = time.perf_counter() - started

    # 兜底路径：**没调过钩子**的实例，直接调 entry（老宿主 / 钩子被重命名时唯一的路）
    started = time.perf_counter()
    fallback = await plugin2.arknights_status()
    fallback_cost = time.perf_counter() - started
    runtime2 = getattr(plugin2, "_runtime", None)

    seen = {
        "capture": captured,
        "capture_cost": capture_cost,
        "fallback": fallback,
        "fallback_cost": fallback_cost,
        "runtime2": runtime2,
        "task2": getattr(runtime2, "download_task", None),
        "state2": _state(runtime2),
        "state": _state(runtime),
    }
    await runtime.cancel_download()
    if runtime2 is not None:
        await runtime2.cancel_download()
    return seen


@case("L05", "lifecycle", "entry", "no-block")
def test_l05_entry_does_not_block_while_downloading():
    """L05 · 下载进行中调 `arknights_capture`：**< 0.2s 返回 Err**，文案带进度/状态。

    两件事一起锁：

    ① **不阻塞**：慢网下 295 MB 可能要好几分钟。入口一旦去等下载，280s 的 entry 预算
       会被打穿、用户还会以为插件卡死。`ensure_ready()` 在 `DOWNLOADING` 时快速失败，
       这条用例把"快"量化成 0.2s。
    ② **懒引导兜底**：第二个插件实例**不调钩子**、直接调 `arknights_status`。
       修复后每个 entry 在用到 service 前都会 `_ensure_bootstrapped()`，所以这里必须
       看到 runtime 被就地构造、下载被起来。没有这一步，老宿主（没有
       `_on_command_loop_start` 钩子）上的插件会永远停在 `absent` —— 而且**没有任何报错**。

    文案断言只看"带不带进度/状态"，不看具体措辞（措辞归 S 组）。进度 `None` 与 `0`
    必须可区分（`render_error` 的既有纪律），所以这里接受 `%` 或 `进度` 两者之一。
    """
    with _tmpdir() as tmp:
        fetcher = _hanging_fetcher()
        with _under_test(tmp, fetcher=fetcher) as (plugin, _factory):
            other = _new_plugin(tmp / "home2")
            seen = asyncio.run(_l05_phase(plugin, other))

            assert seen["capture_cost"] < 0.2, (
                f"下载中 arknights_capture 花了 {seen['capture_cost']:.3f}s（应 < 0.2s）："
                "入口在等下载 —— 慢网下这就是「卡死」"
            )
            assert isinstance(seen["capture"], S.Err), (
                f"下载中截图应返回 Err（引擎还没就绪），实际 {seen['capture']!r}"
            )
            text = _err_text(seen["capture"])
            assert "%" in text or "进度" in text, (
                f"下载中失败的文案没有带进度/状态：{text!r} —— "
                "用户看到「失败了」却不知道正在下载 3%，只会反复重试"
            )

            assert isinstance(seen["fallback"], S.Ok), (
                f"没调钩子的实例调 arknights_status 没有返回 Ok：{seen['fallback']!r} "
                "（status 恒成功；返回 Err 说明 service 根本没被懒引导出来）"
            )
            assert seen["runtime2"] is not None, (
                "入口没有走 `_ensure_bootstrapped()` 兜底：runtime 仍未被构造 —— "
                "老宿主（无 `_on_command_loop_start`）上这个插件永远停在 absent"
            )
            assert seen["task2"] is not None, (
                "入口兜底构造了 runtime 但没有起引导任务（download_task 仍是 None）"
            )
            assert seen["state2"] == "downloading", (
                f"兜底引导后状态应为 downloading，实际 {seen['state2']!r}"
            )


# --------------------------------------------------------------------------- #
# L06 · 跨代循环不炸
# --------------------------------------------------------------------------- #
async def _l06_gen2(plugin: Any, factory: _RuntimeFactory, seen: dict[str, Any]) -> None:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    seen["runtime"] = runtime
    seen["service"] = plugin._service
    seen["spawned"] = _spawned_tasks()

    await _drive_connect(runtime, factory, timeout=30.0)
    seen["state_after_connect"] = _state(runtime)
    seen["adapter"] = runtime.adapter

    seen["entries"] = [
        ("arknights_status", await plugin.arknights_status()),
        (
            "arknights_capture",
            await _invoke_with_call(
                runtime,
                lambda: plugin.arknights_capture(),
                call_id=factory.fake.screencap_returns,
            ),
        ),
        ("arknights_memory", await plugin.arknights_memory()),
        ("arknights_roguelike_advice", await plugin.arknights_roguelike_advice(theme="")),
        ("arknights_analyze_stage", await plugin.arknights_analyze_stage(stage="1-7")),
    ]


@case("L06", "lifecycle", "loops", "cross-generation")
def test_l06_three_loop_generations_do_not_blow_up():
    """L06 · 复刻宿主三代循环：loop1=startup、loop2=钩子+5 个 entry、loop3=shutdown。

    这是本组最重要的一条：前五条各测一个点，这条测**它们串起来还成不成立**。
    任何"把 `asyncio.Lock` / `Event` / 后台 Task 留到下一代循环"的写法都会在这里
    以 `RuntimeError` / `ValueError` 的形式炸出来（R5 设计 F8~F11 的本机实测）。

    断言：
      ① 三段**都不抛** `RuntimeError` / `ValueError`（其它异常也一并判红，但会写明类型）；
      ② loop2 里引擎真的起来了（`state == "ready"`）、5 个 entry 都拿到 Result；
      ③ `adapter.stats().loop_binds == 1`：**绑定一次且只有一次**。>1 说明有代码在
         loop3（或 loop1）里又碰了 adapter —— 那正是"跨循环 Future 不可用"的入口。
         （`loop_binds` 是 `maa/adapter.py` 的公开计数；R5 设计 §3 把它当作单写者判据。）
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher()) as (plugin, factory):
            seen: dict[str, Any] = {}
            errors: dict[str, BaseException] = {}

            for name, phase in (
                ("loop1/startup", lambda: asyncio.run(plugin.on_startup())),
                ("loop2/entries", lambda: asyncio.run(_l06_gen2(plugin, factory, seen))),
                ("loop3/shutdown", lambda: asyncio.run(plugin.on_shutdown())),
            ):
                exc = _run_phase(phase)
                if exc is not None:
                    errors[name] = exc

            assert not errors, "跨代循环抛异常了：" + "；".join(
                f"{name} → {_fail_text(exc)}" for name, exc in errors.items()
            )

            assert seen.get("service") is not None, "loop2 里钩子没有把 service 构造出来"
            assert seen.get("state_after_connect") == "ready", (
                f"loop2 里引擎应到 ready（下载完成 → 装载 → 自动连接），实际 "
                f"{seen.get('state_after_connect')!r}（下载是否走完？）"
            )

            for name, result in seen.get("entries", []):
                assert isinstance(result, (S.Ok, S.Err)), (
                    f"entry {name} 没有返回 Result：{result!r}（跨循环把入口打挂了？）"
                )
            results = dict(seen.get("entries", []))
            assert isinstance(results.get("arknights_capture"), S.Ok), (
                f"ready 状态下截图失败了：{results.get('arknights_capture')!r}"
            )

            adapter = seen.get("adapter")
            assert adapter is not None, "loop2 结束时没有 adapter（引擎没装载？）"
            binds = adapter.stats().loop_binds
            assert binds == 1, (
                f"adapter.stats().loop_binds == {binds}（应为 1）：有代码在别的循环代里又碰了 "
                "adapter。跨循环 Future 不可用，>1 就是 `ValueError: The future belongs to a "
                "different loop` 的前兆"
            )


# --------------------------------------------------------------------------- #
# L07 · 下载完成自动连接
# --------------------------------------------------------------------------- #
async def _l07_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    spawned = _spawned_tasks()
    runtime = plugin._runtime
    await _drive_connect(runtime, factory, timeout=30.0)
    if spawned:
        await asyncio.wait(spawned, timeout=10.0)
    provision = runtime.download_task
    drivers = [task for task in spawned if task is not provision]
    return {
        "state": _state(runtime),
        "drivers": drivers,
        "done": all(task.done() for task in drivers),
        "cancelled": [task for task in drivers if task.cancelled()],
        "exceptions": [
            task.exception()
            for task in drivers
            if task.done() and not task.cancelled()
        ],
    }


@case("L07", "lifecycle", "bootstrap", "auto-connect")
def test_l07_download_completion_connects_automatically():
    """L07 · 下载 → 校验 → 解压 → 装载走完之后，**自动连一次**（`force=False`）。

    为什么必须自动连：用户视角"下载完成 == 能用了"。不补这一步，他要等到下一次
    `bootstrap()` 才拿到可用引擎，中途点截图会看到"引擎没就绪"，而进度条已经 100%。

    断言：
      ① 引导链收敛后 `state == "ready"`（`loaded → ready` 只能由 `connect` 完成）；
      ② `connect` 调用恰好 **1** 次，且 `force is False`（启动期要幂等；`force` 只属于
         用户显式点的 `arknights_reconnect`）；
      ③ fake lib 的 `AsstAsyncConnect` 计数也是 1 —— 这条是 ② 的交叉校验：② 靠的是
         "只观测地包一层"，③ 才是 C 层真的发了一次连接；
      ④ 钩子起的驱动协程已经**正常结束**（不 cancelled、无异常）。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher()) as (plugin, factory):
            seen = asyncio.run(_l07_phase(plugin, factory))

            assert seen["state"] == "ready", (
                f"下载完成 + 连接成功后 state 应是 'ready'，实际 {seen['state']!r}"
                "（没自动连？还是连接被别的东西打断了？）"
            )
            assert len(factory.connect_calls) == 1, (
                f"connect 被调了 {len(factory.connect_calls)} 次（应 1 次）："
                "启动期连接必须幂等，多连一次等于白断一条链路"
            )
            force = factory.connect_calls[0].get("force", False)
            assert force is False, (
                f"启动期连接传了 force={force!r}：`force` 只属于用户显式点重连那条路"
            )
            assert factory.fake.calls_of("AsstAsyncConnect") == 1, (
                f"fake lib 的 AsstAsyncConnect 调用数是 {factory.fake.calls_of('AsstAsyncConnect')}"
                "（应 1）：C 层没有真的发一次连接"
            )

            assert seen["done"] is True, "钩子起的驱动协程没有结束（卡在等下载？）"
            assert seen["cancelled"] == [], "驱动协程被取消了（宿主不会取消它，是它自己撞上了取消除）"
            assert all(exc is None for exc in seen["exceptions"]), (
                f"驱动协程抛异常了：{[_fail_text(e) for e in seen['exceptions'] if e]}"
            )

# --------------------------------------------------------------------------- #
# L08 · repair 不自伤驱动协程
# --------------------------------------------------------------------------- #
async def _l08_phase(plugin: Any, factory: _RuntimeFactory, seen: dict[str, Any]) -> None:
    await plugin._on_command_loop_start()
    spawned = _spawned_tasks()
    runtime = plugin._runtime
    await _until(
        lambda: _state(runtime) == "downloading" and factory.fetcher.calls >= 1,
        timeout=10.0,
        what="首次下载真的开始",
    )
    seen["first_task"] = runtime.download_task
    # 下载任务本身**应该**被 repair 取消（那是 `bootstrap(force=True)` 的职责），
    # 所以它不能算进"驱动协程"那一批：按身份把它摘出去，剩下的才是钩子起的驱动协程。
    drivers = [task for task in spawned if task is not seen["first_task"]]
    seen["drivers"] = drivers

    # ★ 本条用例的另一半价值：把 repair 推到**驱动启动 2.2s 之后**。
    #   真实场景里 repair 总是在下载跑了几十秒/几分钟之后才被点；若实现把「宽限预算」
    #   算在协程开头（`restart_deadline = start + 2.0`），那之后的 None 窗口全部漏兜 →
    #   驱动 break → 引擎修好了却永不自动连接。窗口落在 2s 内的用例（repair 紧接着 hook）
    #   在那种实现上也是绿的，区分不了新旧 —— 所以这 2.2s 不是「等下载」，是「越过预算」。
    await asyncio.sleep(2.2)

    # 下载途中用户点了"修复引擎"：`bootstrap(force=True)` 会 cancel 旧任务再起新任务
    seen["repair"] = await plugin.arknights_engine_repair(clean=False)
    seen["second_task"] = runtime.download_task
    seen["task_changed"] = seen["second_task"] is not seen["first_task"]

    # 放行那个被取消的下载线程：runtime 的下载执行器是 `max_workers=1`，卡住的线程会
    # 挡住第二次下载（真实下载器会响应协作取消，假 fetcher 只能靠门控放行）。
    factory.fetcher.release()

    # 等**状态事实**落地，而不是只等驱动协程：第二次下载的 `_run_provision` 末段自己会
    # `_load_engine()`，所以 `loaded` 可能晚于驱动协程结束（驱动协程只负责"跟随 + 连接"）。
    # 拿 driver 当"下载完成"的信号会把"下载还在飞"误判成失败。
    await _until(
        lambda: _state(runtime) in ("loaded", "ready", "failed", "absent"),
        timeout=30.0,
        what="repair 之后引擎装载落地（loaded / ready / failed / absent）",
    )
    if drivers:
        await asyncio.wait(drivers, timeout=5.0)      # 只做收尾，不作为"跟随成功"的证据
    seen["state"] = _state(runtime)
    seen["cancelled"] = [task for task in drivers if task.cancelled()]
    seen["exceptions"] = [
        task.exception() for task in drivers if task.done() and not task.cancelled()
    ]


@case("L08", "lifecycle", "repair", "cancellation")
def test_l08_repair_does_not_cancel_driver_coroutine():
    """L08 · 下载中 `arknights_engine_repair(clean=False)`：驱动协程**不许被取消**。

    病根：驱动协程如果写 `await task`，`bootstrap(force=True)` 内部的
    `cancel_download()` 会 `task.cancel()`，那个取消**会传进 await 方**，于是驱动协程
    以 `CancelledError` 结束 —— 表现成"插件自己取消自己"：后续的自动连接再也不会发生，
    而日志里只有一条看不出因果的取消。正确写法是 `asyncio.wait({task})`（只观测）。

    断言：
      ① repair 确实换掉了下载任务（否则这条用例没测到取消路径）；
      ② 钩子起的驱动协程**没有一个是 cancelled**、且都没有抛异常；
      ③ `connect` **恰 1 次**（不是"至多 1 次"）：repair 之后"新下载完成 → 自动连接"
         已是本轮裁决的契约（设计 §2 协议 ④ 收窄后）。上界断言对"到底连没连"没有
         区分力 —— `0 <= 1` 恒真，正是这条用例原来的盲区；
      ④ 最终状态是 `loaded`（没有事件注入，连接超时留在 LOADED —— 这是"可重试"的正常态）。

    **本用例不覆盖的一条**（写清楚，别让绿显得比它实际更强）：设计 §2 协议 ① 说驱动协程
    要"变了就重等"，即 repair 之后应当**跟随新的下载任务**、下载完成后自动连接。当前实现
    会在 `cancel_download()` 把 `_download_task` 置 None 的那一刻让驱动协程 `break` 掉
    （见回传给 neko-plugin-dev 的实测：`drivers done right after repair: [True]`），
    于是 repair 之后的自动连接**不会发生**（设备要靠用户手动重连）。
    这里只断"不蹦"，不断"跟随"——后者是行为缺口，不是本轮 team-lead 给的契约。
    """
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_GatedFetcher(_payload_bytes(), hang_calls=1, commit_after_hang=False),
            overrides={"connect_timeout": 0.3},
        ) as (plugin, factory):
            seen: dict[str, Any] = {}
            exc = _run_phase(lambda: asyncio.run(_l08_phase(plugin, factory, seen)))
            assert exc is None, f"repair 期间整条链抛出来了：{_fail_text(exc)}"

            assert isinstance(seen.get("repair"), (S.Ok, S.Err)), (
                f"arknights_engine_repair 没有返回 Result：{seen.get('repair')!r}"
            )
            assert seen.get("task_changed") is True, (
                "repair 没有换掉下载任务：`bootstrap(force=True)` 应当取消旧任务并起新任务，"
                "否则这条用例根本没走到取消路径"
            )
            assert seen.get("cancelled") == [], (
                "驱动协程被取消了：它在 `await task`（或 `await shield(task)`），"
                "于是 repair 里的 `task.cancel()` 把它一起带走了 —— 后面的自动连接永远不会发生"
            )
            assert all(item is None for item in seen.get("exceptions", [])), (
                f"驱动协程抛异常了：{[_fail_text(e) for e in seen.get('exceptions', []) if e]}"
            )
            assert len(factory.connect_calls) == 1, (
                f"repair 之后 connect 应为 1 次，实际 {len(factory.connect_calls)}："
                "0 = 驱动协程没跟随新下载（宽限预算算在协程开头的典型症状）；"
                ">1 = repair 顺手多连了一次设备（它只该修引擎）"
            )
            # 交叉校验：观测层（spy）说连了一次，C 层真的发了一次吗
            assert factory.fake.calls_of("AsstAsyncConnect") == 1, (
                f"fake lib 的 AsstAsyncConnect 是 {factory.fake.calls_of('AsstAsyncConnect')} 次（应 1）"
            )
            assert seen.get("state") == "loaded", (
                f"最终状态应是 'loaded'（连接失败留在 LOADED 可重试），实际 {seen.get('state')!r}"
            )


# --------------------------------------------------------------------------- #
# L09 · 关停预算
# --------------------------------------------------------------------------- #
@case("L09", "lifecycle", "shutdown", "budget")
def test_l09_shutdown_fits_in_budget():
    """L09 · `destroy` 故意 sleep 10s：`on_shutdown` 墙钟必须 **< 1.0s**，返回 `Ok`。

    宿主给每个插件 **1.5s** 优雅关停，超了就 `terminate()` → 0.5s join → `kill()`
    （R5 设计 F12），而且**钩子内部没有任何超时**。所以钩子必须自己装得下：
    总闸 0.9s（cancel 0.3 + destroy 0.4 + 余量 0.2）。

    为了让"闸门真的存在"可证伪，这里把 `destroy` 换成"睡 10 秒"（契约明确允许替换
    fake runtime 方法）：
      * 没有闸门 → 墙钟 10s → 红；
      * 有闸门 → 墙钟 ≈0.9s（`SHUTDOWN_BUDGET`）返回 `Ok({"state": "stopped"})` → 绿。

    **阈值取 1.2s 而不是 1.0s**：闸本身是 0.9s，本机实测 0.906s，1.0s 只剩 0.094s 余量，
    CI 抖动就会偶发红。1.2s 仍然能抓住这条用例针对的东西（10s 那类**没有闸**的实现），
    只是不再跟调度抖动抢毫秒。

    另外两条构造口径也在这里断：`destroy_timeout=0.4`（内层预算）与 `cancel_grace`
    必须真的从 `__init__.py` 传下去 —— 它们是这条预算的**唯一**实现手段，靠默认值
    （5.0s）永远装不进 1.5s。

    **断言来源必须是隔离的**（审查用变异证实过这一条，很重要）：这里把
    `runtime.cancel_download` 换成一个 **no-op 替身**（记录被调过、立即返回、不碰状态）。
    否则 `state == absent` 会被 `cancel_download` 自己那条
    `if to_absent and state is DOWNLOADING: set ABSENT` 满足 —— 于是
    "超闸兜底"看起来有覆盖、其实没有（删掉 `destroy_nowait()` 末尾的 `_set_state`
    仍然全绿）。隔离之后，**唯一**能把状态推到 `absent` 的只剩下超闸兜底那条路。
    同理 `destroy()` 也换成 sleep 10s 的替身：本用例只关心"超闸之后补了什么"，
    不关心正常路径怎么拆（那是 R 组的事）。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, factory):
            # 先把引擎摆到磁盘上：让 runtime 手里有真 wrapper + 真 handle，
            # 这样超闸兜底走的是「有实例」那条路（`destroy_nowait_calls == 1`）。
            _install_engine(plugin)
            asyncio.run(plugin._on_command_loop_start())
            runtime = plugin._runtime
            assert runtime is not None, "钩子没有构造 runtime，这条预算断言就没有对象"
            boot_exc = _run_phase(lambda: asyncio.run(_wait_state(plugin, "loaded")))
            assert boot_exc is None, (
                f"前置不成立：引擎应装载到 loaded，实际 {_state(runtime)!r}（{boot_exc!r}）"
            )

            destroyed: list[float] = []
            nowait_calls: list[str] = []

            async def slow_destroy() -> None:
                destroyed.append(time.perf_counter())
                await asyncio.sleep(10.0)

            runtime.destroy = slow_destroy
            # 把 `cancel_download` 换成 no-op：它自带
            # `if to_absent and state is DOWNLOADING: set ABSENT`，留着它，下面那条
            # `state == absent` 就会被**它**满足，超闸兜底反而测不到（审查的变异实证）。
            cancel_calls: list[str] = []

            async def noop_cancel_download(*_args: Any, **_kwargs: Any) -> None:
                cancel_calls.append("cancel_download")

            runtime.cancel_download = noop_cancel_download
            # 超闸兜底的**观测层**（delegate 给真方法，只记一次调用）：
            # `on_shutdown` 在 TimeoutError 分支里必须补一次"不等待的原生销毁"，
            # 否则 `AsstStop/AsstDestroy` 一条都没发，C 线程留给宿主 terminate()。
            real_nowait = runtime.destroy_nowait

            def nowait_spy() -> None:
                nowait_calls.append("destroy_nowait")
                real_nowait()

            runtime.destroy_nowait = nowait_spy

            started = time.perf_counter()
            result = asyncio.run(plugin.on_shutdown())
            cost = time.perf_counter() - started

            assert destroyed, "on_shutdown 根本没有调 destroy()（预算断言无从谈起）"
            assert isinstance(result, S.Ok), (
                f"on_shutdown 没有返回 Ok：{result!r} —— 钩子抛错会被宿主判关停失败"
            )
            data = result.value if isinstance(result.value, dict) else {}
            assert data.get("state") == "stopped", (
                f"shutdown 的 data.state 应为 'stopped'，实际 {data.get('state')!r}"
            )
            assert cost < 1.2, (
                f"on_shutdown 墙钟 {cost:.2f}s ≥ 1.2s：总闸没生效（闸 0.9s；宿主只给 1.5s，"
                "超时会被 terminate/kill，下载中的半包就留下来了）"
            )

            # 超闸之后**必须**补一次不等待的销毁，并把状态从半路推到 ABSENT。
            # （这一条 supersede 了 team-lead 早先"超时路径不断言 abscent"的口径：
            #   dev 随后实现了 `_destroy_runtime_nowait()` 并在其 docstring 里写明
            #   "保证 handle 至少被 delete 一次、状态落 ABSENT" —— 契约已升级。）
            assert cancel_calls, "on_shutdown 没有走 cancel_download（关停顺序变了？）"
            assert nowait_calls, (
                "总闸超时后没有调用 `destroy_nowait()`：`destroy()` 被取消在半路，"
                "`AsstStop/AsstDestroy` 可能一条都没发，C 线程会活到宿主 terminate()"
            )
            # 本场景**已装载实例**（引擎预置在磁盘上 → LOADED），所以那个计数器必须 +1：
            # `destroy_nowait_calls` 只在 `wrapper is not None and handle` 时才加；无实例时
            # 它走 `close()` 分支、计数保持 0 —— 那是另一条正确路径，两者别混成一个断言。
            stats = runtime.lifecycle_stats
            assert stats.get("destroy_nowait_calls") == 1, (
                f"有实例场景下 destroy_nowait_calls 应为 1，实际 {stats.get('destroy_nowait_calls')!r}"
            )
            # 计数修复的可断言形式：超闸兜底**不许**污染 `destroy_abandoned`
            #（那个计数器的语义是「确认存活但放弃了等待」）。
            assert stats.get("destroy_abandoned") == 0, (
                f"超闸兜底把 destroy_abandoned 记成了 {stats.get('destroy_abandoned')!r} —— "
                "会给真机复盘错误信号"
            )
            assert _state(runtime) == "absent", (
                f"超闸兜底后状态应落 'absent'，实际 {_state(runtime)!r} —— "
                "状态停在 downloading/verified 会让下一次 bootstrap 以为还有引擎在飞"
            )

            kwargs = factory.kwargs[0] if factory.kwargs else {}
            assert kwargs.get("destroy_timeout") == 0.4, (
                f"构造 runtime 时没有传 destroy_timeout=0.4（实际 {kwargs.get('destroy_timeout')!r}）："
                "默认 5.0s 单这一段就装不进 1.5s"
            )
            assert "cancel_grace" in kwargs, (
                "构造 runtime 时没有传 cancel_grace：跨循环取消的宽限默认 5.0s，"
                "关停时等它等于把预算交给运气"
            )


# --------------------------------------------------------------------------- #
# L10 · 跨循环 cancel 降级
# --------------------------------------------------------------------------- #
def _swallow_pending_destroyed(loop: Any, context: dict[str, Any]) -> None:
    """只吞掉"Task was destroyed but it is pending!"这一种噪音。

    L10 **故意**把属于已关闭循环的 pending 任务留在那里（那就是宿主"循环代际结束"的
    真实形态），默认 handler 会在 GC 时打一行警告。其余上下文照旧交给默认 handler ——
    不能让这条豁免顺手掩盖真正的错误。
    """
    if "Task was destroyed but it is pending" in str(context.get("message", "")):
        return
    loop.default_exception_handler(context)


async def _l10_phase(runtime: Any, seen: dict[str, Any]) -> None:
    try:
        await runtime.cancel_download()
    except BaseException as exc:                      # noqa: BLE001 - 用例要观察"抛了什么"
        seen["raised"] = exc
    seen["state"] = _state(runtime)
    seen["download_task"] = runtime.download_task


@case("L10", "lifecycle", "cross-loop", "cancel")
def test_l10_cross_loop_cancel_degrades_instead_of_raising():
    """L10 · 下载任务属于**已关闭的循环**时，`cancel_download()` 不许抛，状态落 `absent`。

    这就是宿主真实的三代循环：loop2（常驻循环）里起的下载任务，到 loop3（shutdown 的
    新 `asyncio.run`）里已经"属于一个关掉的循环"。此时
    `await task` → `ValueError: The future belongs to a different loop`、
    `task.cancel()` → `RuntimeError: Event loop is closed`（R5 设计 F10/F11 实测）。

    正确行为是**降级**：不 await、只置协作取消标记 + 尽力 `cancel()`，把状态推到
    `absent`、清 `.part`。断言：
      ① `cancel_download()` 一个异常都不抛（ValueError / RuntimeError 都算违约）；
      ② `state == "absent"`、`download_task is None`；
      ③ `cancel_download` 的签名里 `grace` 默认仍是 **5.0**（新增参数不许改默认值：
         默认值一变，既有 R 组的取消语义就悄悄变了）。

    **本用例的形态 vs 真机触发概率**（审稿人指出，采纳）：这里用"手工 `loop.close()` 且
    刻意不 cancel 任务"制造 pending 任务，这是**代码真会走到**的分支（不是假绿）；但真实
    宿主里 `asyncio.run` 收尾会 cancel + gather 所有 pending 任务并跑完它们的 finally，
    所以 shutdown 时 `cancel_download` 多半看到 `task.done() is True`，走的是"已完成"
    分支。也就是说：**降级分支真机触发概率低于本用例暗示的**，它防的是"循环已经被关掉
    而我们还在里面 await"这种异常时序（崩溃/中断路径）。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, _factory):
            loop2 = asyncio.new_event_loop()
            loop2.set_exception_handler(_swallow_pending_destroyed)
            runtime = None
            try:
                loop2.run_until_complete(plugin._on_command_loop_start())
                runtime = plugin._runtime
                assert runtime is not None, "loop2 里钩子没有构造 runtime"
                # 让下载任务真的跑起来（进入 `await shield(future)`）
                loop2.run_until_complete(asyncio.sleep(0.05))
                task = runtime.download_task
                assert task is not None and not task.done(), "loop2 结束时下载任务应当还活着"
                assert task.get_loop() is loop2, "下载任务不属于 loop2，前置不成立"
            finally:
                # **刻意不取消、不 gather**：模拟宿主"循环代际结束"——任务对象还在，
                # 循环已经没了。这正是跨循环降级要处理的那个状态。
                loop2.close()

            assert runtime is not None
            seen: dict[str, Any] = {}
            exc = _run_phase(lambda: asyncio.run(_l10_phase(runtime, seen)))
            assert exc is None, f"loop3 里整段抛出来了：{_fail_text(exc)}"

            raised = seen.get("raised")
            assert raised is None, (
                f"跨循环 cancel_download 抛了 {type(raised).__name__}: {raised} —— "
                "契约是降级（不 await、只置标记 + 尽力 cancel），不是把宿主关停打挂"
            )
            assert seen.get("state") == "absent", (
                f"取消后状态应落 'absent'，实际 {seen.get('state')!r}"
            )
            assert seen.get("download_task") is None, "取消后 `download_task` 应为 None"

            signature = inspect.signature(runtime.cancel_download)
            grace = signature.parameters.get("grace")
            assert grace is not None, "`cancel_download()` 没有 `grace` 参数（关停侧的取消宽限无从设置）"
            assert grace.default == 5.0, (
                f"`cancel_download(grace=...)` 的默认值变成了 {grace.default!r}（应为 5.0）："
                "默认值只许新增参数、不许改语义"
            )


# --------------------------------------------------------------------------- #
# L11 · 残留清理
# --------------------------------------------------------------------------- #
async def _l11_phase(plugin: Any) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    await _until(lambda: _state(runtime) == "downloading", timeout=10.0, what="进入 downloading")

    engine_root = _engine_root(plugin)
    cache_dir = _cache_root(plugin)
    await _until(
        lambda: bool(list(cache_dir.glob("*.part"))),
        timeout=10.0,
        what="假 fetcher 真的写出了 `.part`",
    )
    # 手工摆两份"上一轮异常退出"的暂存目录（见模块 docstring 的妥协说明）
    parent = engine_root.parent
    parent.mkdir(parents=True, exist_ok=True)
    leftovers = [
        parent / f"{engine_root.name}.unpacking-deadbeef",
        parent / f"{engine_root.name}.old-cafebabe",
    ]
    for leftover in leftovers:
        leftover.mkdir(parents=True, exist_ok=True)

    # `grace` 走关键字：顺便证明这个新参数真的接得住（写错名字就是 TypeError）
    await runtime.cancel_download(grace=0.3)
    return {
        "engine_root": engine_root,
        "cache_dir": cache_dir,
        "leftovers": leftovers,
        "state": _state(runtime),
    }


@case("L11", "lifecycle", "cleanup")
def test_l11_cancel_cleans_staging_and_converges():
    """L11 · 取消之后：暂存目录必须立刻清、半包**最终**必须清（而不是"立刻"）。

    残留的两种后果都是真的：
      * `*.part` / `*.lock` 留着 → 下一次下载以为"有进度可续"，读到的是拼接过的字节；
      * `*.unpacking-*` / `*.old-*` 留着 → `safe_extract` 的 `mkdir(exist_ok=False)`
        直接失败，或者占着一份 295 MB 的盘。

    **三类残留的时间语义不一样，断言必须分开写**（这条是 sandbox 实测 + 设计口径）：

    ① `.unpacking-*` / `.old-*`：**取消返回时就该没**。它们从来没有"worker 持有句柄"
       的理由，删不掉就是 bug。
    ② `.part`：取消返回时**允许还在**。原因是冻结在代码注释里的"有界泄漏"：worker 可能
       正打开着这个文件（Windows 删不掉），而 `_cleanup_partials` 用
       `contextlib.suppress(OSError)` 静默吞了。设计已明确"worker 在飞则跳过删除是**故意**
       的"，所以这里只断"至多一个"，然后把硬断言挪到 worker 收尾之后 → ③。
    ③ worker 收尾后：`*.part` / `*.lock` 必须为 0（那是"下次下载前一定干净"的可观测代理）。

    如果将来把①也放宽、"什么都在 worker 收尾后才查"，这条用例就会退化成"取消之后什么都
    不断言"—— 所以三类必须分开。
    `.part` 是真 fetcher 真写出来的；`.unpacking-*` / `.old-*` 是用例摆出来的（见 docstring）。
    """
    with _tmpdir() as tmp:
        fetcher = _hanging_fetcher()
        with _under_test(tmp, fetcher=fetcher) as (plugin, _factory):
            seen = asyncio.run(_l11_phase(plugin))
            engine_root = seen["engine_root"]
            cache_dir = seen["cache_dir"]
            parent = engine_root.parent

            def staging_residue() -> list[str]:
                found = [p.name for p in parent.glob(f"{engine_root.name}.unpacking-*")]
                found += [p.name for p in parent.glob(f"{engine_root.name}.old-*")]
                return found

            def partial_residue() -> list[str]:
                if not cache_dir.is_dir():
                    return []
                return [p.name for p in cache_dir.glob("*.part")]

            def lock_residue() -> list[str]:
                if not cache_dir.is_dir():
                    return []
                return [p.name for p in cache_dir.glob("*.lock")]

            # ① 暂存目录：取消返回时就必须干净（没有"worker 持有句柄"的借口）
            assert staging_residue() == [], (
                f"cancel_download() 返回后仍有暂存目录残留：{staging_residue()} —— "
                "下一次 safe_extract 的 mkdir(exist_ok=False) 会直接失败"
            )

            # ② 半包：允许"worker 在飞"导致的一次跳过，但**不准多于一个**
            assert len(partial_residue()) <= 1, (
                f"cancel_download() 返回后有 {len(partial_residue())} 个 `.part`："
                f"{partial_residue()} —— 至多一个（worker 可能正持有它）"
            )

            # ③ 放行后台线程并等它真的收尾：此刻半包必须收敛（replace 或删除）
            fetcher.release()
            assert fetcher.wait_completed(1, timeout=10.0), "假下载线程没有收尾（门控没放行？）"
            assert partial_residue() == [], f"worker 收尾后仍有 `.part` 残留：{partial_residue()}"
            assert lock_residue() == [], f"worker 收尾后仍有 `.lock` 残留：{lock_residue()}"

            # ④ 清理不能靠"取消没发生"来蒙过去：取消必须真的生效（状态落 absent）
            assert seen["state"] == "absent", (
                f"取消后状态应落 'absent'，实际 {seen['state']!r} —— "
                "状态没落下来就说明这条用例根本没走到取消路径，上面的'无残留'是空绿"
            )


# --------------------------------------------------------------------------- #
# L12 · 配置回归（两种段形态 + 白名单）
# --------------------------------------------------------------------------- #
@case("L12", "lifecycle", "config")
def test_l12_config_shapes_still_read():
    """L12 · `_read_config` 对 `{"arknights": {...}}` 与平铺两种形态都仍能读到白名单键。

    为什么这条在 L 组里（而不是 S/X 组）：本轮把配置读取从 `_boot()` 挪到了"只读配置"
    的 `on_startup()`，**动的就是这段代码**。宿主侧的事实是：业务键最终在**顶层**
    （`deep_merge` 之后 `[arknights]` 是种子的段名、用户可能把它摊平），所以两种形态
    必须都认；而白名单是安全边界（配置是外部输入，不整包透传），未知键必须被丢掉。

    断言：两种形态都读到 `adb_address` / `max_inline_image_mb`，并分别保留
    `debug_trace=True/False`（A2360 新键）；`resource_dir` / `engine_url` 这类未知键
    **不出现**；返回键集合 ⊆ `_CONFIG_KEYS`。
    """
    shapes = [
        (
            "arknights 段",
            {
                "arknights": {
                    "adb_address": "127.0.0.1:5555",
                    "max_inline_image_mb": 3,
                    "debug_trace": True,
                    "resource_dir": "D:/should-be-dropped",
                    "engine_url": "http://should-be-dropped/",
                }
            },
            {"adb_address": "127.0.0.1:5555", "max_inline_image_mb": 3, "debug_trace": True},
        ),
        (
            "平铺",
            {
                "adb_address": "10.0.0.2:5555",
                "adb_path": "adb.exe",
                "max_inline_image_mb": 5,
                "debug_trace": False,
                "resource_dir": "D:/should-be-dropped",
            },
            {
                "adb_address": "10.0.0.2:5555",
                "adb_path": "adb.exe",
                "max_inline_image_mb": 5,
                "debug_trace": False,
            },
        ),
    ]
    whitelist = set(_P()._CONFIG_KEYS)

    with _tmpdir() as tmp:
        for index, (label, payload, expected) in enumerate(shapes):
            with _under_test(
                tmp,
                fetcher=_instant_fetcher(),
                config=payload,
                home=f"home-{index}",
            ) as (plugin, _factory):
                got = asyncio.run(plugin._read_config())

                assert isinstance(got, dict), f"[{label}] `_read_config()` 没有返回 dict：{got!r}"
                for key, value in expected.items():
                    assert got.get(key) == value, (
                        f"[{label}] 白名单键 {key!r} 没读到（期望 {value!r}，实际 {got.get(key)!r}）"
                        "—— 宿主可能把业务键放在段里，也可能摊平在顶层，两种都得认"
                    )
                for forbidden in ("resource_dir", "engine_url"):
                    assert forbidden not in got, (
                        f"[{label}] 未知键 {forbidden!r} 被透传了：{sorted(got)} —— "
                        "配置是外部输入，只能按白名单取"
                    )
                assert set(got) <= whitelist, (
                    f"[{label}] 读出了白名单之外的键：{sorted(set(got) - whitelist)}"
                )


# --------------------------------------------------------------------------- #
# L13 · 取消落在解压阶段（VERIFIED）
# --------------------------------------------------------------------------- #
async def _l13_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    # 下载要**成功**（不然后面到不了 VERIFIED），卡住的是解压
    # 等**两个**条件：状态到 verified，且假解压器真的被调进来了。
    # 只等 verified 不够：`_set_state(VERIFIED)` 发生在 `verify_archive()` **之前**，
    # 那一刻解压还没开始，此时取消测到的是"校验阶段"，不是"解压阶段"（会假绿）。
    await _until(
        lambda: _state(runtime) == "verified" and getattr(factory.extractor, "calls", 0) >= 1,
        timeout=15.0,
        what="下载完成、进入 verified，且解压真的开始（卡在解压阶段）",
    )
    state_before = _state(runtime)
    await runtime.cancel_download(grace=0.3)      # **同循环**取消：跨循环会走降级分支，测不到这里
    return {
        "state_before": state_before,
        "state": _state(runtime),
        "error": runtime.status_snapshot().get("error"),
        "engine_root": _engine_root(plugin),
        "extractor_calls": getattr(factory.extractor, "calls", None),
    }


@case("L13", "lifecycle", "cancel", "unpack")
def test_l13_cancel_during_unpack_lands_absent():
    """L13 · 取消落在**解压阶段**（`state == VERIFIED`）：必须落 `ABSENT`，不许留"verified+cancelled"。

    `VERIFIED` 是取消路径上唯一一个"磁盘上还没有 `engine_root`"的中间态。若取消只降级
    `DOWNLOADING`，就会留下一个自相矛盾的快照：状态说 `verified`、`ensure_ready()` 按
    VERIFIED 报 `engine_unpacked`，而磁盘上什么都没有 —— 用户点截图会拿到一条来自
    "不存在的引擎"的错误，`arknights_status` 也说不清到底有没有引擎。

    断言：
      ① 前置真的到了 `verified`（否则这条用例没测到那个窗口）；
      ② 取消后 `state == "absent"`；
      ③ `last_error` 是 `engine.download_failed` 且 `kind=cancelled`（取消不是安全事件，
         **不得**变成 `hash_mismatch`）；
      ④ `engine_root` 没被建出来（解压没完成就取消，不许留半个引擎目录）。

    **同循环**取消是刻意的：跨循环会走 L10 的降级分支（不 await），根本测不到
    `_run_provision` 的 `except CancelledError` 里那段状态迁移。
    """
    with _tmpdir() as tmp:
        extractor = _GatedExtractor()
        fetcher = _instant_fetcher()
        with _under_test(tmp, fetcher=fetcher, extractor=extractor) as (plugin, factory):
            seen = asyncio.run(_l13_phase(plugin, factory))

            assert seen["state_before"] == "verified", (
                f"前置不成立：下载后状态应为 'verified'，实际 {seen['state_before']!r}"
            )
            assert seen["extractor_calls"] == 1, (
                f"假解压器被调了 {seen['extractor_calls']} 次（应 1 次）—— 前置没走到解压"
            )
            assert seen["state"] == "absent", (
                f"解压阶段取消后状态应落 'absent'，实际 {seen['state']!r} —— "
                "取消分支只降级 DOWNLOADING 的话，这里会停在 'verified'，"
                "留下'状态说有引擎、磁盘上没有'的矛盾快照"
            )
            blob = json.dumps(seen["error"], default=str, ensure_ascii=False)
            assert "engine.download_failed" in blob, f"取消后的 last_error 不是 download_failed：{blob}"
            assert "cancelled" in blob, f"取消后的 last_error 没带 kind=cancelled：{blob}"
            assert "hash_mismatch" not in blob, (
                f"取消被记成哈希不符：{blob} —— 取消是正常语义，不是安全事件"
            )
            assert not seen["engine_root"].exists(), (
                f"解压没完成却留下了 engine_root：{seen['engine_root']} —— "
                "半个引擎目录会让下一次 safe_extract 的 mkdir 失败"
            )


# --------------------------------------------------------------------------- #
# L14 · 取消之后必须能自愈（再 bootstrap 一次就重来）
# --------------------------------------------------------------------------- #
async def _l14_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    await plugin._on_command_loop_start()
    runtime = plugin._runtime
    await _until(
        lambda: _state(runtime) == "downloading" and factory.fetcher.calls >= 1,
        timeout=10.0,
        what="首次下载真的开始",
    )
    first_task = runtime.download_task
    cache_dir = _cache_root(plugin)
    engine_root = _engine_root(plugin)
    await _until(
        lambda: bool(list(cache_dir.glob("*.part"))),
        timeout=10.0,
        what="假 fetcher 写出 `.part`（取消前先让磁盘上有个半包）",
    )

    await runtime.cancel_download()
    after_cancel = {
        "state": _state(runtime),
        "task": runtime.download_task,
        "error": runtime.status_snapshot().get("error"),
        "parts": [p.name for p in cache_dir.glob("*.part")],
        "staging": [p.name for p in engine_root.parent.glob(f"{engine_root.name}.unpacking-*")]
        + [p.name for p in engine_root.parent.glob(f"{engine_root.name}.old-*")],
    }

    # 自愈：在**同一个 runtime / 同一个目录**上再引导一次（真 `bootstrap`，不是替身）
    state_again = await runtime.bootstrap()
    second_task = runtime.download_task

    result = {
        "first_task": first_task,
        "after_cancel": after_cancel,
        "state_again": getattr(state_again, "value", state_again),
        "second_task": second_task,
        "task_is_new": second_task is not None and second_task is not first_task,
        "error_after_restart": runtime.status_snapshot().get("error"),
    }
    # 收尾：第二次下载也是 hanging fetcher，别把它留给循环关闭
    await runtime.cancel_download()
    return result


@case("L14", "lifecycle", "cancel", "self-heal")
def test_l14_cancel_then_bootstrap_can_restart():
    """L14 · 取消之后必须能**自愈**：状态落 `absent`、任务清空、再 `bootstrap()` 起新任务。

    这条守的不是"取消成功"（L10/L11 已证），而是"取消之后还能不能继续用"：
    R5 之前最坏的形态是"取消留下半包 → 下次 `verify_sha256` 直接 mismatch → 用户被永久
    钉死在失败里，唯一出路是重装"。所以这里在**同一个 runtime** 上再跑一次真 `bootstrap()`。

    断言：
      ① 取消后 `state == "absent"`、`download_task is None`（宿主视角的"干净"）；
      ② `last_error` 是 `engine.download_failed` 且 `kind == cancelled`，**不是**
         `engine.hash_mismatch` —— 取消是正常语义，不是安全事件；
      ③ 再 `bootstrap()` → 返回 `DOWNLOADING` 且 `download_task` 是**新对象**（不是复用了
         那个已取消的）；
      ④ 暂存目录 `*.unpacking-*` / `*.old-*` 取消后立刻为空（它们没有"worker 持有句柄"的借口）。
         `.part` **不**在这里断言"立刻为空"：worker 可能正持有它（Windows 删不掉），
         语义在 L11 ③ 用"worker 收尾后必须收敛"来表达。
    """
    with _tmpdir() as tmp:
        fetcher = _hanging_fetcher()
        with _under_test(tmp, fetcher=fetcher) as (plugin, factory):
            seen = asyncio.run(_l14_phase(plugin, factory))

            after = seen["after_cancel"]
            assert after["state"] == "absent", (
                f"取消后状态应落 'absent'，实际 {after['state']!r} —— "
                "`_run_provision` 的取消分支覆盖 DOWNLOADING/VERIFIED，两个都应回 ABSENT"
            )
            assert after["task"] is None, f"取消后 `download_task` 应为 None，实际 {after['task']!r}"

            blob = json.dumps(after["error"], default=str, ensure_ascii=False)
            assert "engine.download_failed" in blob, (
                f"取消后的 last_error 不是 download_failed：{blob} —— "
                "取消必须留下原因，否则用户点取消后什么都看不到"
            )
            assert "cancelled" in blob, f"取消后的 last_error 没带 kind=cancelled：{blob}"
            assert "hash_mismatch" not in blob, (
                f"取消被记成了哈希不符（安全事件）：{blob} —— 这会把'取消'升级成'坏包'，"
                "下轮直接判 mismatch"
            )

            assert after["staging"] == [], (
                f"取消后仍有暂存目录残留：{after['staging']} —— "
                "下一次 safe_extract 的 mkdir(exist_ok=False) 会直接失败"
            )
            assert len(after["parts"]) <= 1, (
                f"取消后出现了 {len(after['parts'])} 个 `.part`：{after['parts']} —— 至多一个"
            )

            assert seen["state_again"] == "downloading", (
                f"取消后再次 bootstrap() 没有重新进入 downloading，实际 {seen['state_again']!r}"
                "—— 用户点完取消就再也下不动了"
            )
            assert seen["task_is_new"] is True, (
                "再次 bootstrap() 没有起**新**的下载任务（download_task 仍是 None 或旧对象）："
                "自愈路径断了"
            )
            restart_blob = json.dumps(seen["error_after_restart"], default=str, ensure_ascii=False)
            assert "hash_mismatch" not in restart_blob, (
                f"重新开始下载后状态里出现了 hash_mismatch：{restart_blob} —— "
                "那就是「永远好不了」的形态"
            )


# --------------------------------------------------------------------------- #
# L15 · 钩子只 kick 不等待（回归守卫）
# --------------------------------------------------------------------------- #
async def _l15_phase(plugin: Any, factory: _RuntimeFactory) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    started = loop.time()
    await plugin._on_command_loop_start()
    cost = loop.time() - started
    runtime = getattr(plugin, "_runtime", None)
    return {
        "cost": cost,
        "runtime": runtime,
        "spawned": _spawned_tasks(),
        "bootstrap_calls": len(factory.bootstrap_calls),
    }


@case("L15", "lifecycle", "command-loop", "budget", "regression-guard")
def test_l15_hook_never_awaits_bootstrap():
    """L15 · 钩子不能被**引导/装载**拖住：fake `bootstrap` 睡 2s，钩子墙钟仍 < 0.5s。

    **这是回归守卫，不是现存 bug**（现状是健康的，实测钩子 ≈94ms）：`_boot()` 把
    `bootstrap()` 放在 `_bootstrap_and_connect()` 驱动协程里，钩子只 `create_task`。

    守的是什么：`bootstrap()` 在"引擎已落盘"那条路上会同步走到 `_load_engine()`
    （`load_timeout=20s`）。谁哪天把 `await runtime.bootstrap()` 写回 `_boot()`（或直接在
    钩子里 await 驱动协程），钩子就会拖着宿主的 downlink 等装载 —— 而 **L06 全绿证明不了
    这件事**（都在同一个循环里，await 只会让它变慢，不会炸）。

    断言：
      ① **结构判据（主）**：钩子返回时驱动协程**仍在跑**（`_spawned_tasks()` 非空）且
         `bootstrap` 至少被调过一次 —— 这两条才是"没 await 它"的直接证据；
      ② 钩子返回时 `_runtime` 已构造（引导的对象出来了）；
      ③ **宽松墙钟兜底**：钩子墙钟 **< 1.5s**（fake bootstrap 睡 2s，所以 1.5s 仍是
         "没等它"的判据，但不再跟调度抖动抢毫秒 —— 0.5s 那种阈值在有并行负载的机器上
         会假红，实测同一棵树 0.09~0.83s，见 L03 的说明）。
    """
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_hanging_fetcher(),
            bootstrap_delay=2.0,
        ) as (plugin, _factory):
            seen = asyncio.run(_l15_phase(plugin, _factory))

            assert seen["bootstrap_calls"] >= 1, (
                "钩子返回时 `bootstrap()` 一次都没被调 —— 那「钩子很快」就没有意义了"
                "（引导根本没开始）"
            )
            assert seen["runtime"] is not None, (
                "钩子返回时 `_runtime` 仍是 None —— 引导的对象都没构造出来"
            )
            assert seen["cost"] < 1.5, (
                f"钩子墙钟 {seen['cost']:.2f}s ≥ 1.5s，而 fake bootstrap 要睡 2s："
                "钩子在等引导/装载 —— 它 await 期间宿主的 downlink 还没就绪，整个插件上行被拖住"
                "（阈值 1.5s 是宽松兜底：0.5s 那档在并行负载下会假红，结构判据见上面两条）"
            )
            assert seen["spawned"], (
                "钩子返回时没有任何活任务：说明它 await 完了驱动协程（或压根没起任务）。"
                "契约是「只 create_task 就返回」"
            )


# --------------------------------------------------------------------------- #
# L16 · 引导构造失败必须可重试（`_boot` 的闸要"先关、失败再开"）
# --------------------------------------------------------------------------- #
async def _l16_phase(plugin: Any) -> dict[str, Any]:
    """同一个实例上连调三次 entry，把"失败"与"重试成功"两段都取到。

    调用顺序是刻意的（故障在**前两次**构造时都还在）：
      ① `arknights_capture` —— 业务入口，引导失败 → `Err`；
      ② 此刻抓一次内部状态（`_booted` / `_runtime`）—— 断言闸**回退了**；
      ③ `arknights_status` —— 故障仍在 → **降级快照**（`Ok` + `service_ready: False`
         + `boot_error`）：status 的契约是"恒成功"，它用 data 说明为什么没起来；
      ④ `arknights_status` —— 故障解除 → **正常快照**（服务在线、报真实引擎状态）。

    **不替 `_boot` / `on_shutdown` 本身**：只把 `CompanionService` 这个名字换成
    "前两次抛、之后正常"的工厂 —— 被测的仍是真 `_boot` 的闸与回退。
    """
    first = await plugin.arknights_capture()
    mid = {
        "booted": getattr(plugin, "_booted", None),
        "runtime": getattr(plugin, "_runtime", None),
        "service": getattr(plugin, "_service", None),
    }
    degraded = await plugin.arknights_status()
    recovered = await plugin.arknights_status()
    return {"first": first, "mid": mid, "degraded": degraded, "recovered": recovered}


@case("L16", "lifecycle", "boot", "retry")
def test_l16_failed_boot_is_retryable():
    """L16 · 引导中"构造失败"不许把插件**永久钉死**：闸必须回退，下一次入口能重试成功。

    这是 `_boot` 那条"先关闸、失败再开"的回归守卫。冻死的形态很具体：
    闸置位 → `CompanionService(...)` 抛（宿主 API 抖动 / 磁盘 OSError / 配置 IPC 超时）
    → 若只 `return` 不回退，`_ensure_bootstrapped` 的前置判断（`_booted is True`）此后
    恒真 → 每个入口都只说"引擎还没准备好"，**连原因都不再产生**，用户只能重装插件。

    断言（对应 team-lead 给的 major① 口径）：
      ① 第一次**业务入口**返回 `Err`（服务层确实没起来，如实报告）；
      ② 此刻 `plugin._booted is False` **且** `plugin._runtime is None` —— 闸回退了、
         半成品也清了。这一条是整条用例的核心：闸不回退 = 一次偶发失败把插件**永久**
         钉死在"引擎还没准备好"，连原因都不再产生；
      ③ 故障仍在时 `arknights_status` 仍返回 `Ok`，且 `data.service_ready is False`、
         `data.boot_error` 非空（status 恒成功，用 data 说明为什么）；
      ④ 故障解除后再调 `arknights_status` 返回**正常快照**（无 `boot_error`、报真实引擎状态）；
      ⑤ `CompanionService` / `MaaRuntime` 各被构造 3 次：两次失败各造一份半成品（都被清掉），
         第三次成功 —— 不是 1 次"凑合着用"，也不是每次入口都重造。
    """
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_hanging_fetcher()) as (plugin, factory):
            plugin_module = _P()
            real_service_cls = plugin_module.CompanionService
            calls = {"n": 0}

            def flaky_service(*args: Any, **kwargs: Any) -> Any:
                calls["n"] += 1
                if calls["n"] <= 2:      # 前两次构造都失败：第 2 次用来观察降级快照
                    raise RuntimeError("MUT: construction fails (宿主 API 抖动)")
                return real_service_cls(*args, **kwargs)

            plugin_module.CompanionService = flaky_service
            try:
                results = asyncio.run(_l16_phase(plugin))
            finally:
                plugin_module.CompanionService = real_service_cls

            first, mid, degraded, recovered = (
                results["first"],
                results["mid"],
                results["degraded"],
                results["recovered"],
            )
            assert isinstance(first, S.Err), (
                f"构造失败时第一个业务入口应返回 Err（如实报告没起来），实际 {first!r}"
            )
            # ② 闸回退 + 半成品清理：这是整条用例的核心
            assert mid["booted"] is False, (
                "构造失败后 `_booted` 仍为 True：闸没回退，插件被永久钉死在"
                "'引擎还没准备好'，之后每个入口都不再产生原因"
            )
            assert mid["runtime"] is None, (
                f"构造失败后仍留着 `_runtime`（{mid['runtime']!r}）—— 留着半成品会让"
                "`_ensure_bootstrapped` 的前置判断直接跳过，失败同样被固化"
            )
            # ③ 故障仍在：status 恒成功，但用 data 说明为什么没起来
            assert isinstance(degraded, S.Ok), (
                f"引导失败时 arknights_status 应仍返回 Ok（恒成功），实际 {degraded!r}"
            )
            degraded_data = degraded.value if isinstance(degraded.value, dict) else {}
            assert degraded_data.get("service_ready") is False, (
                f"降级快照应带 service_ready=False：{degraded_data!r}"
            )
            assert degraded_data.get("boot_error"), (
                f"降级快照没有 boot_error：{degraded_data!r} —— 用户/我们都没有任何线索"
            )
            # ④ 故障解除：重试成功，status 回到正常快照
            assert isinstance(recovered, S.Ok), f"第三次入口没有返回 Ok：{recovered!r}"
            data = recovered.value if isinstance(recovered.value, dict) else {}
            assert data.get("service_ready") is not False, (
                f"重试之后 status 仍报告服务没起来：{data!r}"
            )
            assert "boot_error" not in data, (
                f"重试之后 status 的 data 里仍带 boot_error：{data.get('boot_error')!r} —— "
                "说明回退没生效，插件停在降级快照里"
            )
            assert data.get("state") == "downloading", (
                f"重试之后 status 应报告真实引擎状态（downloading），实际 {data.get('state')!r}"
            )
            assert calls["n"] == 3, (
                f"`CompanionService` 被构造了 {calls['n']} 次（应 3 次 = 两次失败 + 一次成功）："
                "2 次 = 没重试；>3 次 = 闸根本没起作用（每次入口都重造）"
            )
            assert len(factory.instances) == 3, (
                f"MaaRuntime 造了 {len(factory.instances)} 个（应 3 个）：每次失败的半成品都必须"
                "被清掉、下一次从头构造，而不是复用"
            )
            assert plugin._service is not None, "重试成功后 `_service` 仍为空"


# --------------------------------------------------------------------------- #
# L17 · 装载超时 ≠ 装载失败；且同一时刻只许一条 maa-load 线程
# --------------------------------------------------------------------------- #
def _slow_create(factory: Any, delay: float, *, fail_with: BaseException | None = None) -> Any:
    """把 wrapper 的 `create_instance` 换成"慢 / 立刻失败"的版本。

    **只包 Python 层**：`AsstCreateEx` 仍是 fake lib 里的真调用，
    所以 `factory.fake.calls_of("AsstCreateEx")` 依然可信（观测层不撒谎）。

    慢的位置在**真调用之后**：先让 `AsstCreateEx` 真的发出去（可观测），再拖住返回。
    反过来先 sleep 的话，"线程在飞"的那一刻 C 调用还没发生，`calls_of` 会读到 0 ——
    那样断言的就不是"单飞"，而是"我的注入什么时候生效"。
    """
    inner = factory.wrapper_factory

    def make(**kwargs: Any) -> Any:
        wrapper = inner(**kwargs)
        real_create = wrapper.create_instance

        def create(*args: Any, **kw: Any) -> Any:
            if fail_with is not None:
                raise fail_with
            result = real_create(*args, **kw)
            if delay:
                time.sleep(delay)
            return result

        wrapper.create_instance = create
        return wrapper

    factory.wrapper_factory = make
    return factory


def _slow_fail_create(factory: Any, delay: float, exc: BaseException) -> Any:
    """`create_instance`：**先真发 `AsstCreateEx`、拖一会儿、再抛**。

    与 `_slow_create(fail_with=…)` 的区别是关键：那个是**立刻**抛，于是"超时"永远
    发生在失败**之后**，`_load_engine` 走的是"线程已结束"那条分支 —— 而 ⑩ c 要压的
    正是"超时占位先写下、真因**随后**才到"的顺序（`_publish_load_failure` 必须用真因
    **覆盖**占位，而不是被占位挡住）。
    """
    inner = factory.wrapper_factory

    def make(**kwargs: Any) -> Any:
        wrapper = inner(**kwargs)
        real_create = wrapper.create_instance

        def create(*args: Any, **kw: Any) -> Any:
            real_create(*args, **kw)      # 可观测：AsstCreateEx 真的发出去了
            time.sleep(delay)
            raise exc

        wrapper.create_instance = create
        return wrapper

    factory.wrapper_factory = make
    return factory


def _maa_load_threads() -> int:
    return len([t for t in threading.enumerate() if t.name == "maa-load"])


@case("L17", "lifecycle", "load", "single-flight")
def test_l17_load_timeout_is_not_failure_and_never_double_loads():
    """L17 · 装载超时**不许**落 `failed`；同一时刻只许一条 `maa-load` 线程。

    真实故障（A1865 ⑩）：`wait_for` 超时只放弃**等待**，加载线程照旧在跑（Python 杀不了
    线程）。旧实现在超时处直接落 `FAILED` —— 于是"引擎其实装好了"被报成"装不起来、
    要人介入"。用户看到的是"修复失败"，而几百毫秒后引擎其实已经能用了。

    四段（每段一个 `_under_test`，每段只主张一件事）：

      ① **超时语义**：`create_instance` 慢 0.6s、`load_timeout=0.2` →
         超时那一刻 `state == "unpacked"`（**不是** failed）、`last_error` 是
         `EngineLoadFailed` 且 `reason` 含 `still running`、`load_inflight is True`、
         `snapshot['load_wait_timed_out'] is True`；
         线程跑完后 `load_inflight is False` 且 `state == "loaded"`
         （"它随后成功会自己把状态推上去"——这句是 ① 的另一半，不能只测前半），
         **并且** `last_error is None` / `snapshot['error'] is None`（占位 error 被清），
         而 `load_wait_timed_out` 仍为 True（"等超时过"是事实留痕，不是错误状态）。
      ② **单飞**：装载中再走一次 `bootstrap(force=True)`（= repair 路径）→
         `AsstCreateEx` 仍为 1、`maa-load` 线程 ≤1。
         没有单飞时两条线程各 `create_instance()`，后完成者覆盖 `_handle`/`_adapter`，
         先那个实例**永远不会 AsstDestroy**（C 侧三条线程留在进程里）。
      ③ **反向守卫**：让 `create_instance` 立刻抛 `EngineLoadFailed` →
         `state == "failed"` 且 `last_error` 是**真因**，不是超时文案
         （超时文案会把"dlopen 缺依赖"永久掩埋）。
      ④ **反面守卫（晚到失败）**：先超时占位、**随后**线程才失败 →
         `last_error` 必须被**真因覆盖**（`_publish_load_failure` 在 UNPACKED 上落 FAILED），
         `snapshot['error']` 有结构化故障码，`load_wait_timed_out` 仍是 True。
         没有这一段，"成功后清 error"会退化成"任何成功都清"，把真实故障抹掉。
      ⑤ **`wait_load_settled`**：无 flight → True（立刻）；飞行中 `timeout=0.05` → False；
         落定 → True；且 await 前后 `state` 与 `AsstCreateEx` 计数**完全不变**（纯观测）。
      ⑥ **驱动接手**：`state=unpacked` + `load_inflight=True` 时驱动协程**不许退出**；
         落定（loaded）后自动连接，`runtime.connect` 与 fake lib 的 `AsstAsyncConnect`
         都**恰好 1 次**（0 = 没接手；>1 = 和 repair 抢实例）。

    为什么 ② 里不断言 `state` / `last_error`：`bootstrap(force=True)` 会先
    `cancel_download()`（那是 repair 的真实语义），它会改写 `last_error`；两件事混在
    一条断言里，"状态不对"到底是装载的问题还是取消的问题就说不清了。
    """
    _P()      # 先跑一遍插件根加载：`arknights_plugin.maa.errors` 要靠它注册包
              # （否则单跑 `--id L17` 会 `ModuleNotFoundError`；全量跑时被前面的用例挡住）
    E = importlib.import_module(f"{PKG}.maa.errors")

    # ① 超时语义
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), overrides={"load_timeout": 0.2}
        ) as (plugin, factory):
            _slow_create(factory, 0.6)
            seen: dict[str, Any] = {}

            async def phase() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None, "钩子没把 runtime 建出来"
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is True,
                    timeout=15.0,
                    what="装载线程起飞（load_inflight=True）",
                )
                await _until(
                    lambda: factory.fake.calls_of("AsstCreateEx") == 1,
                    timeout=15.0,
                    what="AsstCreateEx 真的发出去了（create 已开始）",
                )
                seen["creates_during"] = factory.fake.calls_of("AsstCreateEx")
                seen["threads_during"] = _maa_load_threads()
                seen["inflight_during"] = rt.status_snapshot()["load_inflight"]
                await _until(
                    lambda: rt.last_error is not None
                    and "still running" in str(getattr(rt.last_error, "reason", "")),
                    timeout=10.0,
                    what="`_load_engine` 超时并记下 'still running'",
                )
                seen["state_at_timeout"] = _state(rt)
                seen["inflight_at_timeout"] = rt.status_snapshot()["load_inflight"]
                seen["error_at_timeout"] = rt.last_error
                seen["timed_out_flag"] = rt.status_snapshot().get("load_wait_timed_out")
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is False,
                    timeout=15.0,
                    what="装载线程结束（load_inflight=False）",
                )
                seen["state_after"] = _state(rt)
                seen["creates_after"] = factory.fake.calls_of("AsstCreateEx")
                # ⑩ b：**晚到的成功**必须把那条占位 error 清掉，但"我等到超时了"要留痕
                seen["error_after"] = rt.last_error
                seen["snapshot_error_after"] = rt.status_snapshot().get("error")
                seen["timed_out_flag_after"] = rt.status_snapshot().get("load_wait_timed_out")

            exc = _run_phase(lambda: asyncio.run(phase()))
            assert exc is None, f"① 阶段抛异常：{_fail_text(exc)}"

            assert seen["state_at_timeout"] == "unpacked", (
                f"装载超时那一刻 state={seen['state_at_timeout']!r}（应为 unpacked）—— "
                "落 failed 等于把'还在装'报成'装不起来'，用户会去点修复/重下，"
                "而几百毫秒后它其实已经好了"
            )
            assert isinstance(seen["error_at_timeout"], E.EngineLoadFailed), (
                f"last_error 是 {type(seen['error_at_timeout']).__name__}，期望 EngineLoadFailed"
            )
            assert "still running" in str(getattr(seen["error_at_timeout"], "reason", "")), (
                "超时留下的 last_error 没说明'线程还在跑'："
                f"{getattr(seen['error_at_timeout'], 'reason', None)!r}"
            )
            assert seen["inflight_at_timeout"] is True, (
                "超时那一刻 load_inflight 不是 True —— 状态页无法区分"
                "'还在装，别催'与'装不动了'"
            )
            assert seen["creates_during"] == 1, (
                f"装载期间 AsstCreateEx 被调了 {seen['creates_during']} 次（应 1 次）"
            )
            assert seen["threads_during"] <= 1, (
                f"装载期间有 {seen['threads_during']} 条 maa-load 线程（应 ≤1）"
            )
            assert seen["state_after"] == "loaded", (
                f"线程跑完后 state={seen['state_after']!r}（应为 loaded）—— "
                "装载线程成功后必须自己把状态推上去，否则用户得再点一次修复"
            )
            assert seen["creates_after"] == 1, (
                f"整段跑完 AsstCreateEx 共 {seen['creates_after']} 次（应 1 次）"
            )
            # ⑩ a：超时**这件事本身**必须留痕（否则"我等到超时了"与"装载失败"混成一种）
            assert seen["timed_out_flag"] is True, (
                "超时那一刻 `status_snapshot()['load_wait_timed_out']` 不是 True —— "
                "状态页无法区分'等超时了但线程还在跑'与'真失败了'"
            )
            # ⑩ b：晚到的成功 → 占位 error 清掉，但留痕不消失
            assert isinstance(seen["error_at_timeout"], E.EngineLoadFailed), (
                "前置不成立：超时那一刻应当留下一条占位 error"
            )
            assert "still running" in str(getattr(seen["error_at_timeout"], "reason", "")), (
                "前置不成立：占位 error 的 reason 应含 'still running'"
            )
            assert seen["error_after"] is None, (
                f"装载线程成功之后 `last_error` 仍是 {seen['error_after']!r} —— "
                "用户会看到'引擎装好了'同时挂着一条 `engine.load_failed`，"
                "然后去点修复/重下，而引擎此刻是可用的"
            )
            assert seen["snapshot_error_after"] is None, (
                f"成功后 `status_snapshot()['error']` 仍非空：{seen['snapshot_error_after']!r}"
            )
            assert seen["timed_out_flag_after"] is True, (
                "成功后 `load_wait_timed_out` 被清掉了 —— 它是**事实留痕**（确实等超时过），"
                "不是错误状态；清掉就等于把'这次为什么慢'从诊断里删了"
            )

    # ② 单飞：装载中再走一次 repair 路径
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), overrides={"load_timeout": 0.15}, home="home-sf"
        ) as (plugin, factory):
            _slow_create(factory, 1.0)
            got: dict[str, Any] = {}

            async def phase2() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is True,
                    timeout=15.0,
                    what="装载线程起飞（单飞段）",
                )
                got["inflight_before"] = rt.status_snapshot()["load_inflight"]
                await rt.bootstrap(force=True)      # = `handle_engine_repair` 走的那条路
                # **等飞行落定再取数**：慢 wrapper 的 `create_instance` 此刻还没被调到，
                # 在"超时返回那一瞬"取样会把"还没开始"读成 "0 → 1"，
                # 于是断言看起来像"又建了一个"（实测三分之一的概率假红）。
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is False,
                    timeout=20.0,
                    what="第二次（force）之后装载落定（load_inflight=False）",
                )
                got["inflight_after"] = rt.status_snapshot()["load_inflight"]
                got["creates"] = factory.fake.calls_of("AsstCreateEx")
                got["threads"] = _maa_load_threads()

            exc = _run_phase(lambda: asyncio.run(phase2()))
            assert exc is None, f"② 阶段抛异常：{_fail_text(exc)}"
            # 必须断**绝对次数**，不是"快照差值"：差值的分子分母都依赖取样时机。
            assert got["creates"] == 1, (
                f"整段跑完 AsstCreateEx 共 {got['creates']} 次（应 1 次）；"
                f"load_inflight 时序：force 前 {got['inflight_before']!r} → 落定后 "
                f"{got['inflight_after']!r}。>1 说明装载中又建了一个实例 —— "
                "后完成者会覆盖 _handle/_adapter，先那个实例永远不会 AsstDestroy，"
                "C 侧三条线程留在进程里（退出时是已知崩溃窗口）"
            )
            assert got["inflight_after"] is False, (
                f"落定后 load_inflight 仍是 {got['inflight_after']!r} —— 状态页会说'还在装'"
            )
            assert got["threads"] <= 1, f"并发 maa-load 线程 {got['threads']} 条（应 ≤1）"

    # ③ 反向守卫：立刻失败必须报真因
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), overrides={"load_timeout": 5.0}, home="home-fail"
        ) as (plugin, factory):
            real_cause = E.EngineLoadFailed(
                library_path=_engine_root(plugin) / "MaaCore.dll",
                symbol="AsstCreateEx",
                reason="dlopen failed: missing libc++ (case injected)",
            )
            _slow_create(factory, 0.0, fail_with=real_cause)
            bad: dict[str, Any] = {}

            async def phase3() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None
                await _until(
                    lambda: _state(rt) in ("failed", "loaded"),
                    timeout=15.0,
                    what="装载收敛（落 failed 或 loaded）",
                )
                bad["state"] = _state(rt)
                bad["error"] = rt.last_error

            exc = _run_phase(lambda: asyncio.run(phase3()))
            assert exc is None, f"③ 阶段抛异常：{_fail_text(exc)}"
            assert bad["state"] == "failed", (
                f"装载真失败时 state={bad['state']!r}（应为 failed）—— "
                "失败被当成'还在跑'，用户永远等不到一个结论"
            )
            assert isinstance(bad["error"], E.EngineLoadFailed), (
                f"last_error 是 {type(bad['error']).__name__}"
            )
            reason = str(getattr(bad["error"], "reason", ""))
            assert "case injected" in reason, (
                f"last_error 丢了真因（reason={reason!r}）—— "
                "被超时文案覆盖等于把 dlopen 缺依赖这类问题永久掩埋"
            )
            assert "still running" not in reason, (
                f"真因被'超时'文案覆盖了：{reason!r}"
            )

    # ④ ⑩ c · **反面守卫**：超时占位之后线程**失败** → 真因必须覆盖占位
    #
    # 没有这一段，"成功后清 error"会退化成"任何 LOADED/任何成功都清" ——
    # 一次真实的 dlopen 失败会被后到的成功抹掉，用户永远查不到原因。
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_instant_fetcher(),
            overrides={"load_timeout": 0.2},
            home="home-latefail",
        ) as (plugin, factory):
            real_cause = E.EngineLoadFailed(
                library_path=_engine_root(plugin) / "MaaCore.dll",
                symbol="AsstCreateEx",
                reason="dlopen failed: missing libc++ (case injected, late)",
            )
            _slow_fail_create(factory, 0.6, real_cause)
            late: dict[str, Any] = {}

            async def phase4() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None
                await _until(
                    lambda: rt.status_snapshot().get("load_wait_timed_out") is True,
                    timeout=15.0,
                    what="超时占位已写下（load_wait_timed_out=True）",
                )
                late["placeholder"] = rt.last_error
                await _until(
                    lambda: _state(rt) in ("failed", "loaded"),
                    timeout=20.0,
                    what="晚到的失败落定",
                )
                late["state"] = _state(rt)
                late["error"] = rt.last_error
                late["snapshot_error"] = rt.status_snapshot().get("error")
                late["timed_out_flag"] = rt.status_snapshot().get("load_wait_timed_out")

            exc = _run_phase(lambda: asyncio.run(phase4()))
            assert exc is None, f"④ 阶段抛异常：{_fail_text(exc)}"
            assert isinstance(late["placeholder"], E.EngineLoadFailed) and "still running" in str(
                getattr(late["placeholder"], "reason", "")
            ), (
                "前置不成立：超时那一刻应当先写一条 'still running' 的**占位** error，"
                f"实际 {late['placeholder']!r}"
            )
            assert late["state"] == "failed", (
                f"线程真失败后 state={late['state']!r}（应为 failed）—— "
                "停在 unpacked 会让状态页永远说'还在装'"
            )
            assert isinstance(late["error"], E.EngineLoadFailed), (
                f"last_error 是 {type(late['error']).__name__}（期望 EngineLoadFailed）"
            )
            reason = str(getattr(late["error"], "reason", ""))
            assert "case injected, late" in reason, (
                f"占位 error 没有被真因覆盖（reason={reason!r}）—— "
                "`_publish_load_failure` 必须在 UNPACKED 上落 FAILED 并写下真因，"
                "否则'缺少 libc++'这类问题会被'我等到超时了'永久掩埋"
            )
            assert "still running" not in reason, (
                f"留给用户/诊断的还是占位文案：{reason!r}"
            )
            snapshot_error = late["snapshot_error"]
            assert isinstance(snapshot_error, dict) and snapshot_error.get("code"), (
                f"`status_snapshot()['error']` 没有结构化故障码：{snapshot_error!r} —— "
                "状态页会说'失败了'但说不出失败在哪一段"
            )
            assert late["timed_out_flag"] is True, (
                "失败覆盖占位时把 `load_wait_timed_out` 也清了 —— "
                "它是事实留痕，不是错误状态"
            )

    # ⑤ ⑩ d · `wait_load_settled`：三种返回 + **只观测**
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_instant_fetcher(),
            overrides={"load_timeout": 0.2},
            home="home-settle",
        ) as (plugin, factory):
            _slow_create(factory, 1.0)
            settle: dict[str, Any] = {}

            async def phase5() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None
                # ① 从来没有 flight 的 runtime → 立刻 True
                bare = factory(
                    engine_root=_engine_root(plugin),
                    user_dir=_engine_root(plugin),
                    data_dir=plugin.data_path(),
                    cache_dir=_cache_root(plugin),
                    release=_spec(),
                )
                try:
                    settle["no_flight"] = await bare.wait_load_settled(timeout=0.05)
                finally:
                    await bare.destroy()
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is True,
                    timeout=15.0,
                    what="装载线程起飞（settle 段）",
                )
                # 基线必须等 `AsstCreateEx` **真的发出**之后再取：线程起飞与"调进 C"
                # 之间有一个几十微秒的窗口，在窗口里取基线会把线程自己的推进
                # 误判成"wait_load_settled 触发了 C 调用"（实测过一次假红）。
                await _until(
                    lambda: factory.fake.calls_of("AsstCreateEx") == 1,
                    timeout=15.0,
                    what="AsstCreateEx 已发出（settle 段基线）",
                )
                # ② 未落定 → False；且**只观测**：state 与 C 调用数都不许动
                before_state = _state(rt)
                before_creates = factory.fake.calls_of("AsstCreateEx")
                settle["not_settled"] = await rt.wait_load_settled(timeout=0.05)
                settle["state_unchanged"] = _state(rt) == before_state
                settle["creates_unchanged"] = (
                    factory.fake.calls_of("AsstCreateEx") == before_creates
                )
                # ③ 落定 → True
                settle["settled"] = await rt.wait_load_settled(timeout=20.0)
                settle["state_after"] = _state(rt)

            exc = _run_phase(lambda: asyncio.run(phase5()))
            assert exc is None, f"⑤ 阶段抛异常：{_fail_text(exc)}"
            assert settle["no_flight"] is True, (
                "没有在飞的装载时 `wait_load_settled` 返回了 "
                f"{settle['no_flight']!r}（应 True）—— 调用方会白等一个永远不来的信号"
            )
            assert settle["not_settled"] is False, (
                "线程还在飞时 `wait_load_settled(timeout=0.05)` 返回了 "
                f"{settle['not_settled']!r}（应 False）—— "
                "'超时未落定'与'已落定'混成一个值，调用方就无法决定要不要继续等"
            )
            assert settle["state_unchanged"] is True, (
                "`wait_load_settled` 改了 state —— 它必须是**纯观测**"
            )
            assert settle["creates_unchanged"] is True, (
                "`wait_load_settled` 触发了 `AsstCreateEx` —— 它不许发任何 C 调用"
            )
            assert settle["settled"] is True, (
                f"线程落定后 `wait_load_settled` 仍返回 {settle['settled']!r}"
            )
            assert settle["state_after"] == "loaded", (
                f"落定后 state={settle['state_after']!r}（应为 loaded）"
            )

    # ⑥ ⑩ e · 驱动协程必须**接手晚到的成功**：unpacked+inflight 时不退出，
    #    落定后自动连接，且 `AsstAsyncConnect` 恰好 1 次。
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_instant_fetcher(),
            overrides={"load_timeout": 0.2},
            home="home-driver",
        ) as (plugin, factory):
            _slow_create(factory, 1.0)
            driven: dict[str, Any] = {}

            async def phase6() -> None:
                await plugin._on_command_loop_start()
                rt = plugin._runtime
                assert rt is not None
                await _until(
                    lambda: rt.status_snapshot()["load_inflight"] is True,
                    timeout=15.0,
                    what="装载线程起飞（驱动段）",
                )
                await _until(
                    lambda: _state(rt) == "unpacked",
                    timeout=10.0,
                    what="装载等待超时后停在 unpacked",
                )
                driver = plugin._driver_task
                assert driver is not None, "钩子没留下驱动协程句柄"
                driven["driver_alive"] = not driver.done()
                driven["state_when_alive"] = _state(rt)
                driven["inflight_when_alive"] = rt.status_snapshot()["load_inflight"]
                await _until(
                    lambda: _state(rt) == "loaded",
                    timeout=25.0,
                    what="晚到的成功把状态推到 loaded",
                )
                await asyncio.wait_for(asyncio.shield(driver), 30.0)
                driven["driver_done"] = driver.done()
                driven["connects"] = len(factory.connect_calls)
                driven["c_connects"] = factory.fake.calls_of("AsstAsyncConnect")

            exc = _run_phase(lambda: asyncio.run(phase6()))
            assert exc is None, f"⑥ 阶段抛异常：{_fail_text(exc)}"
            assert driven["state_when_alive"] == "unpacked", (
                f"超时后 state={driven['state_when_alive']!r}（应为 unpacked）"
            )
            assert driven["inflight_when_alive"] is True, (
                "超时那一刻 load_inflight 不是 True —— 前置不成立"
            )
            assert driven["driver_alive"] is True, (
                "`state=unpacked` + `load_inflight=True` 时驱动协程已经退出 —— "
                "晚到的成功没人接手，用户停在 unpacked 直到手动点一次修复"
            )
            assert driven["driver_done"] is True, "落定后驱动协程应当自己结束"
            assert driven["connects"] == 1, (
                f"落定后 `runtime.connect` 被调了 {driven['connects']} 次（应 1 次）—— "
                "0 次 = 没接手；>1 次 = 重复连接（会和 repair 路径抢实例）"
            )
            assert driven["c_connects"] == 1, (
                f"fake lib 的 `AsstAsyncConnect` 调用数是 {driven['c_connects']}（应 1 次）—— "
                "这条是交叉校验：只靠 `connect` 的观测层可能自己撒谎"
            )


# --------------------------------------------------------------------------- #
# L18 · `config_change`：重读配置 + 派生字段跟着变（loop2 内，按宿主方式调用）
# --------------------------------------------------------------------------- #
_CFG_OLD: dict[str, Any] = {
    "arknights": {
        "adb_address": "127.0.0.1:5555",
        "adb_path": "adb",
        "verbose_diagnostics": False,
        "max_inline_image_mb": 2,
    }
}
_CFG_NEW: dict[str, Any] = {
    "arknights": {
        "adb_address": "10.0.0.9:5556",
        "adb_path": "adb",
        "verbose_diagnostics": True,
        "max_inline_image_mb": 5,
    }
}


@case("L18", "lifecycle", "config", "hot-update")
def test_l18_config_change_rereads_and_refreshes_derived_fields():
    """L18 · 配置热更新：钩子**永不抛 + 返回 Ok**、`_config` 重读、派生字段跟着变。

    宿主事实（`plugin/core/host.py:748-800`，主理人亲自核过，[FACT]）：

      * handler 取自 ``events_by_type["lifecycle"]["config_change"]``，**以关键字调用**：
        ``config_change_handler(old_config=…, new_config=ctx._effective_config, mode=…)``；
        返回可 await 就被 await —— 所以少一个参数就是 ``TypeError``，会被宿主记成
        handler 失败；
      * **handler 抛错 → 宿主回滚配置**并把 error 回给调用方。
        所以"钩子永不抛"不是风格问题：一次磁盘抖动会让用户刚改的设置被撤销；
      * ``new_config`` 是**深合并后的** ``_effective_config``，不是原始增量 ——
        **整体删掉的键不会消失**，所以"删配置项"这类改动仍只能靠重载（写进注释）；
      * ``mode="permanent"`` 时配置**已在内存生效**，但持久化未实现
        （``permanent_not_implemented``）—— 文档不许承诺"改了就存盘"；
      * 直接改 ``plugin.toml`` **不发** CONFIG_UPDATE（那条路是重载=重启进程）。

    断言（loop2 内，因为 `_connect_lock` 的循环归属在这里天然满足）：
      ① 钩子返回 `S.Ok`（不抛）；
      ② `plugin._config["adb_address"]` 已是新值，**而且** `config.dump()` 次数没变
         —— 新值只能来自宿主递进来的 `new_config`。为此本段刻意把**替身 payload 留在旧值**：
         若实现退回"重读 IPC"，它读到的会是旧配置，②会立刻红；
      ③ **派生字段也刷新**：`service._verbose_now` / `service._inline_limit_bytes()`
         跟着 `verbose_diagnostics` / `max_inline_image_mb` 变 ——
         这是"只加 hook 修不彻底"的那一半（构造期固化的话，改了配置永远不生效）；
      ④ `plugin._config_ready is True`（不许被复位成 False，否则下一个入口又去 dump()）；
      ⑤ 随后 `arknights_reconnect()` 真的把新地址交给 runtime。

    反向守卫（另一段）：把** `config.dump` 本身**打成超时 → 钩子仍返回 `Ok`、
    `_config` **保持旧值**、`_config_ready` 不倒退、且不再多调一次 dump。
    注意"真吞异常层"的覆盖面在 L20（startup 侧）：那段让真 `_read_config` 走到
    `except` → `None` 分支，证明它**不回落 `{}`**、`_config_ready` 不被固化。
    """
    # ① 正常路径
    with _tmpdir() as tmp:
        with _under_test(
            tmp,
            fetcher=_instant_fetcher(),
            config=_CFG_OLD,
            overrides={"connect_timeout": 0.2},
        ) as (plugin, factory):
            seen: dict[str, Any] = {}

            async def phase() -> None:
                await plugin._on_command_loop_start()
                service = plugin._service
                assert service is not None, "钩子没把 service 建出来"
                seen["verbose_before"] = service._verbose_now
                seen["configured_before"] = service._configured_inline_bytes()
                seen["budget_before"] = service._inline_limit_bytes()
                seen["calls_before"] = plugin.ctx.config.calls

                # **刻意不更新替身 payload**：它仍然是旧配置。宿主实际递的是
                # `new_config`（深合并结果），所以"实现有没有偷偷重读 IPC"只能这样测出来：
                # 重读 → 拿到旧值 → 下面 address 的断言红；用 new_config → 新值。
                seen["result"] = await plugin.on_config_change(
                    old_config=_CFG_OLD, new_config=_CFG_NEW, mode="temporary"
                )
                seen["calls_after"] = plugin.ctx.config.calls
                seen["address"] = plugin._config.get("adb_address")
                seen["verbose_after"] = service._verbose_now
                seen["configured_after"] = service._configured_inline_bytes()
                seen["budget_after"] = service._inline_limit_bytes()
                seen["ready"] = plugin._config_ready

                await plugin.arknights_reconnect()
                seen["connect_address"] = (
                    factory.connect_calls[-1].get("address") if factory.connect_calls else None
                )

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase()))
            assert exc2 is None, f"loop2 抛异常：{_fail_text(exc2)}"

            assert isinstance(seen.get("result"), S.Ok), (
                f"钩子没返回 Ok：{seen.get('result')!r} —— "
                "宿主把'非 Ok/抛错'当成 handler 失败并**回滚配置**，"
                "用户刚改的设置会被撤销"
            )
            assert seen["verbose_before"] is False, (
                f"前置不成立：更新前 verbose 应为 False，实际 {seen['verbose_before']!r}"
            )
            assert seen["address"] == "10.0.0.9:5556", (
                f"钩子之后 _config['adb_address']={seen['address']!r} —— "
                "要么没用宿主递进来的 new_config，要么又去重读了一次 IPC"
                "（替身 payload 刻意留在旧值，重读只会读到旧地址）"
            )
            assert seen["calls_after"] == seen["calls_before"], (
                f"`config.dump()` 被多调了 {seen['calls_after'] - seen['calls_before']} 次 —— "
                "宿主已经把 `new_config` 递进来了，再读一次 IPC 是白吃一次，"
                "而且 dump 失败时正是'拿空表覆盖用户配置'的那个入口"
            )
            assert seen["verbose_after"] is True, (
                f"`verbose_diagnostics` 改了但 service 仍读到 {seen['verbose_after']!r} —— "
                "构造期固化的字段不会跟着配置走"
            )
            assert seen["configured_before"] == 2 * 1024 * 1024, (
                f"前置不成立：更新前配置阈值应为 2 MB，实际 {seen['configured_before']}"
            )
            assert seen["configured_after"] == 5 * 1024 * 1024, (
                f"`max_inline_image_mb` 改成 5 后，service 从配置读到的阈值是 "
                f"{seen['configured_after']} 字节（期望 5242880）—— "
                "说明它仍用构造期算好的那份，宿主改配置永远不生效"
            )
            assert seen["budget_after"] == seen["budget_before"] == 320 * 1024, (
                "生效阈值应恒为宿主能力上限 320 KiB（`min(配置, 320 KiB)`）："
                f"更新前 {seen['budget_before']}、更新后 {seen['budget_after']} —— "
                "把旋钮调到 5 MB 就让插件去撞宿主上限，正是 ① 要禁的那件事"
            )
            assert seen["ready"] is True, (
                "钩子把 `_config_ready` 复位了 —— 下一个入口会再 dump() 一次，白吃一次 IPC"
            )
            assert seen["connect_address"] == "10.0.0.9:5556", (
                f"`arknights_reconnect` 拿到的地址是 {seen['connect_address']!r}，"
                "期望新配置里的 10.0.0.9:5556"
            )

    # ② 反向守卫：**真的把 `config.dump` 打成抛异常/超时**（不再 mock `_read_config`）
    #
    # 上一版这里是 `plugin._read_config = boom`（直接替换被测方法）—— 那等于测了一个
    # **在生产里永远不会发生**的分支：真实现里 `_read_config` 自己吞掉 dump 异常并
    # 返回 `{}`，所以"钩子 except 住了一个会抛的 `_read_config`"这条断言永远不会红，
    # 而用户真正会遇到的"dump 超时一次 → 配置被 `{}` 清空"完全没人守（A1898 ③）。
    #
    # 现在只动**外部边界**（`FakeConfig.dump` 的 `error`），让插件的真代码去吞：
    #   * dump 抛错时，钩子必须仍返回 `Ok`（宿主会回滚配置）；
    #   * `_config` 必须是**旧值**（`adb_address` 还在）—— "恢复不了就保持现状"；
    #   * `_config_ready` 不许倒退（下一个入口不该再白吃一次 IPC）；
    #   * 而且**不能再重读**：dump 调用次数不变。这一条同时是"不重读 IPC"的守门 ——
    #     若实现退回 `self._config = await self._read_config()`，dump 次数会 +1。
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), config=_CFG_OLD, home="home-bad") as (
            plugin,
            _factory,
        ):
            kept: dict[str, Any] = {}

            async def phase_bad() -> None:
                await plugin._on_command_loop_start()
                kept["before"] = dict(plugin._config)
                kept["calls_before"] = plugin.ctx.config.calls
                # 外部边界故障注入：任何一次 `config.dump()` 都会抛（真实现里这是 IPC 超时）
                plugin.ctx.config.error = TimeoutError(
                    "config dump timed out（用例注入：模拟宿主侧 IPC 超时）"
                )
                try:
                    kept["result"] = await plugin.on_config_change(
                        # 老宿主/无载荷形态：宿主没递 `new_config`（只有旧字段签名时才可能）
                        old_config=_CFG_OLD, new_config=None, mode="temporary"
                    )
                finally:
                    plugin.ctx.config.error = None
                kept["after"] = dict(plugin._config)
                kept["calls_after"] = plugin.ctx.config.calls
                kept["ready"] = plugin._config_ready

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase_bad()))
            assert exc2 is None, (
                f"`config.dump` 抛错时钩子把异常漏出去了：{_fail_text(exc2)} —— "
                "宿主会回滚用户刚改的配置"
            )
            assert isinstance(kept.get("result"), S.Ok), (
                f"钩子没返回 Ok：{kept.get('result')!r}（dump 失败也不许抛/不许回 Err）"
            )
            assert kept["before"].get("adb_address"), (
                f"前置不成立：更新前 `_config` 里没有 adb_address：{kept['before']!r}"
            )
            assert kept["after"] == kept["before"], (
                "dump 失败后 `_config` 被改了（或清空了）："
                f"{kept['before']!r} → {kept['after']!r} —— "
                "`_read_config` 的吞异常分支若回落 `{}`，用户所有设置会被一次 IPC 抖动清掉"
            )
            assert kept["after"].get("adb_address") == "127.0.0.1:5555", (
                f"dump 失败后 adb_address={kept['after'].get('adb_address')!r}（期望旧值）—— "
                "重连会回'没告诉我地址'，而用户什么都没改"
            )
            assert kept["ready"] is True, "dump 失败后 `_config_ready` 倒退了"
            assert kept["calls_after"] == kept["calls_before"], (
                f"`config.dump()` 被多调了 {kept['calls_after'] - kept['calls_before']} 次 —— "
                "宿主已经把深合并后的 `new_config` 递进来了，再走一次 IPC 是白吃一次，"
                "而且 dump 失败时正好是'拿空表覆盖用户配置'的入口"
            )


# --------------------------------------------------------------------------- #
# L19 · `last_stage` 端到端：分析过一关 → 记忆读得回来
# --------------------------------------------------------------------------- #
class _MemStore:
    """`self.store` 的替身：`get` / `set` 都返回 **Result**（`_StoreBridge` 会 unwrap）。

    刻意不用普通 dict：真宿主 store 是 Result 型 KV，如果这里收 dict，
    `_StoreBridge` 的 unwrap 分支就永远走不到 —— 那正是"假实现比真实现宽松"的坑。
    """

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        if key in self.data:
            return S.Ok(self.data[key])
        return S.Err(RuntimeError(f"missing {key}"))

    async def set(self, key: str, value: Any) -> Any:
        self.data[key] = value
        return S.Ok(None)


@case("L19", "lifecycle", "store", "memory")
def test_l19_analyze_then_memory_reads_back_last_stage():
    """L19 · `last_stage` 端到端：**分析过 1-7 之后，`arknights_memory` 读得回来**。

    真实故障（A1865 ⑤）：`handle_memory` 一直在读三个键，但**全仓没有一个写点**
    （`_StoreBridge.set` 定义了却零调用）。于是 `arknights_memory` 恒返回三格 `null`，
    而入口描述还写着"汇总已缓存的干员 / 仓库 / 最近关卡"—— 用户/模型会以为"没记过"，
    实际上"从来没记"。

    这条必须在 L 组（三代循环）才成立，理由有两层：
      * `_StoreBridge` 只在 `ArknightsNekoCompanion.__init__` 装配一次，
        服务层替身测不到"store 到底有没有从 plugin 传下去"；
      * 写点在 `handle_analyze_stage` 里，读点在 `handle_memory` 里，
        **跨两个入口**——只有真接线层才能把它们串起来。

    断言：
      ① 分析之前 `last_stage is None`（证明下面那条不是预先种进去的）；
      ② `arknights_analyze_stage(stage="1-7")` 成功且 `data["stage"] == "1-7"`；
      ③ 之后再读 `arknights_memory()` → **`last_stage == "1-7"`**；
      ④ store 里真的存了（`store.data["last_stage"]`），不是 service 内部缓存；
      ⑤ `operators_cache` / `depot_cache` **仍是 None** —— 本轮没接识别链路，
         必须是"如实说没有"，而不是塞个空 list 假装记得。
    """
    store = _MemStore()
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), store=store) as (plugin, _factory):
            seen: dict[str, Any] = {}

            async def phase() -> None:
                await plugin._on_command_loop_start()

                before = await plugin.arknights_memory()
                seen["before"] = before

                analyzed = await plugin.arknights_analyze_stage(stage="1-7")
                seen["analyzed"] = analyzed

                after = await plugin.arknights_memory()
                seen["after"] = after
                seen["store"] = dict(store.data)

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase()))
            assert exc2 is None, f"loop2 抛异常：{_fail_text(exc2)}"
            exc3 = _run_phase(lambda: asyncio.run(plugin.on_shutdown()))
            assert exc3 is None, f"shutdown 抛异常：{_fail_text(exc3)}"

            before, analyzed, after = seen["before"], seen["analyzed"], seen["after"]
            assert isinstance(before, S.Ok), f"`arknights_memory` 没返回 Ok：{before!r}"
            assert before.value.get("last_stage") is None, (
                f"分析之前 `last_stage` 就有值了：{before.value.get('last_stage')!r} —— "
                "这条用例要靠'先没有、后有'来证明写点真的在工作"
            )
            assert isinstance(analyzed, S.Ok), f"分析 1-7 失败：{analyzed!r}"
            assert analyzed.value.get("stage") == "1-7", (
                f"分析结果的 stage={analyzed.value.get('stage')!r}（期望 1-7）"
            )
            assert isinstance(after, S.Ok), f"`arknights_memory` 没返回 Ok：{after!r}"
            assert after.value.get("last_stage") == "1-7", (
                f"分析过 1-7 之后，`arknights_memory` 的 last_stage="
                f"{after.value.get('last_stage')!r} —— 写点没接上（旧病：全部恒 null，"
                "而入口描述还宣称'汇总已缓存'）"
            )
            assert seen["store"].get("last_stage") == "1-7", (
                f"store 里没有 last_stage：{seen['store']!r} —— "
                "读到的值必须来自持久化，不能是 service 内部缓存（重启就没了）"
            )
            for key in ("operators_cache", "depot_cache"):
                assert after.value.get(key) is None, (
                    f"{key}={after.value.get(key)!r} —— 识别链路本轮没接，"
                    "必须是'如实说没有'，塞空 list 等于假装记得"
                )


# --------------------------------------------------------------------------- #
# L20 · startup 侧同形用例：`config.dump` 失败时**不固化** `_config_ready`
#
# 为什么必须单独成一条（A1898 ③）：L18 的反向守卫只压"钩子不抛 + 保持旧值"，
# 而真正会伤到用户的是另一件事 —— startup 读配置失败时若把 `_config_ready` 置 True，
# `_boot_steps` 就**再也不会重读**，`{}` 被固化成"用户什么都没配"：`adb_address` 变空、
# 重连回"没告诉我地址"，而根因只是一次 IPC 抖动。
# --------------------------------------------------------------------------- #
@case("L20", "lifecycle", "config", "startup", "degrade")
def test_l20_startup_config_dump_failure_does_not_freeze_ready_and_retries():
    """L20 · dump 失败不固化 `_config_ready`；旧值不被清空；下一次入口真的重试。

    走的全是**真代码**：`FakeConfig.dump` 抛 `TimeoutError` → 真 `_read_config` 的
    `except` → 真 `on_startup` / `_boot_steps` 的分支。**不 mock `_read_config`** ——
    上一版 L18 反向用例直接替换了它，等于测了一个生产里永不发生的情况（A1898 复审原话）。

    三段：
      ① startup 时 dump 超时 → 钩子返回 `Ok`、**`_config_ready is False`**、
         `_config` 仍是初始空表、dump 真的被试过（`calls == 1`）；
      ② 修好 dump → **下一次入口**（`_on_command_loop_start`）必须重读成功：
         `_config_ready is True` 且 `adb_address` 拿到真值 —— 这就是"不固化"的收益；
      ③ 另一实例：startup 成功后再让 dump 失败、并触发一次重读（把 `_config_ready`
         摆回 False，这就是 startup 失败后 `_boot_steps` 看到的状态）→
         `_config` **保持旧值**（`adb_address` 不为空）、`_config_ready` **仍是 False**。
    """
    # ① + ②：失败 → 不固化 → 下一次入口重试成功
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), config=_CFG_OLD, home="home-dumpfail"
        ) as (plugin, _factory):
            degraded: dict[str, Any] = {}

            async def phase_fail() -> None:
                plugin.ctx.config.error = TimeoutError(
                    "config dump timed out（用例注入：模拟宿主侧 IPC 超时）"
                )
                degraded["result"] = await plugin.on_startup()
                degraded["ready"] = plugin._config_ready
                degraded["config"] = dict(plugin._config)
                degraded["calls"] = plugin.ctx.config.calls
                # 修好 IPC：下一次入口必须重读（这正是"不固化 ready"的意义）
                plugin.ctx.config.error = None

            exc1 = _run_phase(lambda: asyncio.run(phase_fail()))
            assert exc1 is None, f"dump 失败时 startup 抛异常：{_fail_text(exc1)}"
            assert isinstance(degraded.get("result"), S.Ok), (
                f"dump 失败时 startup 没返回 Ok：{degraded.get('result')!r} —— "
                "钩子抛错会被宿主判 startup-failed"
            )
            assert degraded["calls"] == 1, (
                f"dump 被调用 {degraded['calls']} 次（期望 1）—— "
                "没走到真 `_read_config` 的失败分支，这条用例就白写了"
            )
            assert degraded["ready"] is False, (
                "dump 失败后 `_config_ready` 被置成了 True —— "
                "`_boot_steps` 从此再也不会重读，`{}` 被固化成'用户什么都没配'"
                "（adb_address 变空、重连回'没告诉我地址'）"
            )

            recovered: dict[str, Any] = {}

            async def phase_recover() -> None:
                await plugin._on_command_loop_start()
                recovered["ready"] = plugin._config_ready
                recovered["config"] = dict(plugin._config)

            exc2 = _run_phase(lambda: asyncio.run(phase_recover()))
            assert exc2 is None, f"恢复后引导抛异常：{_fail_text(exc2)}"
            assert recovered["ready"] is True, (
                "dump 修好之后 `_config_ready` 仍是 False —— 每次入口都会再读一次（白吃 IPC）"
            )
            assert recovered["config"].get("adb_address") == "127.0.0.1:5555", (
                f"重试读到的 adb_address={recovered['config'].get('adb_address')!r} "
                "（期望 127.0.0.1:5555）—— 配置永远读不回来"
            )

    # ③ 保持旧值：失败的"重读"不许把已有配置清空
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), config=_CFG_OLD, home="home-keep"
        ) as (plugin, _factory):
            kept: dict[str, Any] = {}

            exc0 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc0 is None, f"startup 抛异常：{_fail_text(exc0)}"
            assert plugin._config.get("adb_address"), "前置不成立：startup 没读到配置"

            async def phase_keep() -> None:
                kept["before"] = dict(plugin._config)
                kept["calls_before"] = plugin.ctx.config.calls
                plugin.ctx.config.error = TimeoutError(
                    "config dump timed out（用例注入：重读时 IPC 超时）"
                )
                # 摆回"startup 那次读失败"的状态：`_boot_steps` 只在 ready=False 时重读。
                plugin._config_ready = False
                try:
                    await plugin._boot_steps()
                finally:
                    plugin.ctx.config.error = None
                kept["after"] = dict(plugin._config)
                kept["ready"] = plugin._config_ready
                kept["calls_after"] = plugin.ctx.config.calls

            exc = _run_phase(lambda: asyncio.run(phase_keep()))
            assert exc is None, f"重读失败时引导抛异常：{_fail_text(exc)}"
            assert kept["calls_after"] == kept["calls_before"] + 1, (
                "重读没有被真的尝试（dump 次数没变）—— 这条用例没打到真实的吞异常层"
            )
            assert kept["after"] == kept["before"], (
                "dump 失败后 `_config` 被改了（或清空了）："
                f"{kept['before']!r} → {kept['after']!r} —— "
                "`_read_config` 的失败分支若回落 `{}`，一次 IPC 抖动就把用户所有设置清空"
            )
            assert kept["after"].get("adb_address") == "127.0.0.1:5555", (
                f"dump 失败后 adb_address={kept['after'].get('adb_address')!r}（期望旧值）"
            )
            assert kept["ready"] is False, (
                "重读失败后 `_config_ready` 被置成 True —— "
                "等同于把'没读到'固化成'读到了空配置'，下一次入口不再重试"
            )


# --------------------------------------------------------------------------- #
# L21 · upload 接线：`ctx.images.upload` 必须按**真宿主签名**调用（mime 关键字）
#
# 复审原文（A1898 ①）：「只收紧了 test_service.py 里的 `_Uploader`，
# `_fakesdk.FakeImages` 没收紧，`__init__._upload_image` 若退回位置传参，
# 经 FakeCtx 的用例不会红」。这条就是那条会红的用例。
# --------------------------------------------------------------------------- #
@case("L21", "lifecycle", "upload", "sdk-signature")
def test_l21_upload_wire_calls_host_with_keyword_only_mime():
    """L21 · 真接线层（`__init__._upload_image` + `FakeCtx.images`）只许关键字传 `mime`。

    真宿主签名（`sdk/shared/core/images.py`）::

        async def upload(self, data: bytes, *, mime: str | None = None, timeout: float = 3.0)

    位置传参 → 真宿主 `TypeError` → 被 `service._try_upload` 的 `except Exception`
    吞成"上传失败" → **每次大图都静默落盘**，文案永远"我先存到缓存目录了喵"，
    而聊天窗里从来没出现过图。假实现若接受位置传参，这条永远测不出来。

    断言：
      ① 自检：`FakeImages` 现在**真的**拒绝位置传参（TypeError 且 `calls` 为空）——
         没有这条自检，"假实现仍然宽松"会把下面的绿变成假绿；
      ② 真 `_upload_image(png, "image/png")` 走通：`positional_extra` 为空、
         `calls == [(len(png), "image/png")]`；
      ③ 能力探测生效：宿主签名有 `timeout`，所以下发的是插件自己的超时（不是宿主默认 3s）。
    """
    # ① 自检：假 SDK 必须与真宿主同形
    probe = S.FakeImages()
    probe_error: dict[str, Any] = {}

    async def probe_positional() -> None:
        try:
            await probe.upload(b"x", "image/png")
        except TypeError as exc:
            probe_error["text"] = str(exc)

    asyncio.run(probe_positional())
    assert "text" in probe_error, (
        "`_fakesdk.FakeImages.upload` 仍然接受位置传参 —— 假实现比真宿主宽松，"
        "等于把'`_upload_image` 退回位置传参 → 每次都静默落盘'这个 bug 藏起来"
    )
    assert not probe.calls, "位置传参被拒绝之前就记了一次成功调用（假实现自相矛盾）"

    # ② + ③ 真接线层
    plugin_module = _P()
    expected_timeout = float(getattr(plugin_module, "UPLOAD_TIMEOUT", 10.0))
    png = b"\x89PNG\r\n\x1a\n" + bytes(range(64))
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), home="home-upload") as (plugin, _f):
            seen: dict[str, Any] = {}

            async def phase() -> None:
                # 不引导：`_upload_image` 只依赖 `ctx.images`（这正是接线层的边界）
                seen["before_calls"] = len(plugin.ctx.images.calls)
                seen["part"] = await plugin._upload_image(png, "image/png")
                seen["calls"] = list(plugin.ctx.images.calls)
                seen["timeouts"] = list(plugin.ctx.images.timeouts)
                seen["positional_extra"] = list(plugin.ctx.images.positional_extra)

            exc = _run_phase(lambda: asyncio.run(phase()))
            assert exc is None, (
                f"`_upload_image` 调用宿主 upload 时抛异常：{_fail_text(exc)} —— "
                "位置传参的 TypeError 会被 `_try_upload` 吞成'上传失败'（静默落盘）"
            )
            assert not seen["positional_extra"], (
                f"`_upload_image` 向宿主多传了位置参数：{seen['positional_extra']!r} —— "
                "真宿主签名是 `upload(data, *, mime=None, timeout=3.0)`，"
                "位置传参必然 TypeError → 图永远到不了聊天窗"
            )
            assert seen["calls"] == [(len(png), "image/png")], (
                f"宿主 upload 收到的入参不对：{seen['calls']!r}"
                f"（期望 [({len(png)}, 'image/png')]）"
            )
            assert seen["timeouts"] and seen["timeouts"][-1] == expected_timeout, (
                f"下发的 timeout={seen['timeouts']!r}（期望 {expected_timeout}s）—— "
                "宿主默认 3s 含解码，1~2 MiB 的图在慢盘上会擦线超时，"
                "而超时在 service 侧等价于'上传失败 → 落盘降级'"
            )
            part = seen["part"]
            assert isinstance(part, dict) and part.get("type") == "image", (
                f"`_upload_image` 没把宿主返回的 part 原样交出去：{part!r}"
            )


# --------------------------------------------------------------------------- #
# L22 · `config_change`：`new_config` 是 Mapping、但白名单键**一个都不剩** → 不许覆盖
#
# 复审原文（A1920 N4 第二条）：「L18 没测 `new_config` 是 Mapping 但白名单键为空的守门
# 分支（`__init__.py:252-260`）。」
#
# L18 的两段各自压了别的分支：① 正常热更新（载荷有键 → 覆盖 + 派生字段跟着变）；
# ② `new_config=None`（**不是** Mapping → 走 `else` 的"没有可用载荷"）。而
# `isinstance(new_config, Mapping)` 为真、`_config_from_dump()` 过滤后却是空表那条路
# 一直没人走 —— 它恰恰是"别用空字典清空用户配置"的守门本体。
# --------------------------------------------------------------------------- #
_EMPTY_PAYLOADS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("空 Mapping", {}),
    ("业务段空表", {"arknights": {}}),
    # 有内容、但没有一个键在白名单里：证明"非空"不等于"有可用值"
    ("只有白名单外的键", {"arknights": {"unknown_key": 1}, "other": {"x": 1}}),
    # 键在白名单里但值是 None：宿主用 None 表达"这项没配"，过滤器会把它丢掉
    ("白名单键但值为 None", {"arknights": {"adb_address": None, "adb_path": None}}),
)


@case("L22", "lifecycle", "config", "gate")
def test_l22_config_change_with_mapping_but_no_whitelisted_keys_keeps_current():
    """L22 · 守 `__init__.py:250-264`：Mapping 载荷过滤后**一个白名单键都不剩** → 不覆盖。

    为什么这条必须单独成一条：`_config_from_dump()` 的白名单过滤是**唯一**能把
    "宿主递来的映射"变成空表的地方，而空表落到 `self._config = incoming` 上就是
    "一次热更新把用户全部设置清空" —— `adb_address` 变空、`arknights_reconnect`
    回"没告诉我地址"，而用户什么都没改。深合并语义下这不可能是"用户清空了所有项"
    （那些键会带着旧值过来），所以只可能是载荷不全（老宿主/替身/序列化失败）。

    三段：
      ① 四种**都是 Mapping** 的空载荷（空表 / 业务段空表 / 只有白名单外的键 /
         白名单键但值为 `None`）→ 每一个都必须：钩子回 `Ok`、`applied is False`、
         `_config` 与更新前**逐键相等**、`_config_ready` 仍是 `True`（不倒退）、
         `config.dump()` 次数不变（不"偷偷重读一次"把值补回来）；
      ② 反向对照（守门不许过宽）：只给**一个**白名单键（非空）→ 必须真的应用
         （`applied is True`、新地址落地）—— 否则守门就把"正常热更新"一起挡了；
      ③ 边界（守门的条件本身）：`_config` 本来就是空表时，同一个空载荷**不必**被挡
         （没有值可保护）—— 这里只断"没凭空造出配置"与"`_config_ready` 不倒退"，
         **不锁** `applied` 的真假（空→空时它是语义判断，不产生用户可见差异）。

    注：② 不锁"其它键消失"这件事。`self._config = incoming` 是**覆盖式**，只靠宿主的
    "深合并后整份递进来"成立（L18 的 docstring 已记录这条宿主事实）；本用例只关心
    "新值落地"与"空载荷不落地"两个方向。
    """
    # ① 四种空载荷：全部不许覆盖
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), config=_CFG_OLD, home="home-gate"
        ) as (plugin, _factory):
            seen: dict[str, Any] = {}

            async def phase() -> None:
                before = dict(plugin._config)
                calls_before = plugin.ctx.config.calls
                outcomes: list[tuple[str, Any, dict[str, Any], bool]] = []
                for label, payload in _EMPTY_PAYLOADS:
                    result = await plugin.on_config_change(
                        old_config=before, new_config=payload, mode="temporary"
                    )
                    outcomes.append((label, result, dict(plugin._config), plugin._config_ready))
                seen["before"] = before
                seen["calls_before"] = calls_before
                seen["outcomes"] = outcomes
                seen["calls_after"] = plugin.ctx.config.calls

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase()))
            assert exc2 is None, f"loop2 抛异常：{_fail_text(exc2)}"

            assert seen["before"].get("adb_address") == "127.0.0.1:5555", (
                f"前置不成立：更新前 `_config` 里没有地址：{seen['before']!r}"
            )
            for label, result, after, ready in seen["outcomes"]:
                assert isinstance(result, S.Ok), (
                    f"[{label}] 钩子没返回 Ok：{result!r} —— "
                    "宿主把'非 Ok/抛错'当成 handler 失败并**回滚配置**"
                )
                payload = getattr(result, "value", None) or {}
                assert payload.get("applied") is False, (
                    f"[{label}] 空载荷被当成「已应用」（applied={payload.get('applied')!r}）—— "
                    "这条守门的意义就是「这次更新不作数」"
                )
                assert after == seen["before"], (
                    f"[{label}] 空载荷把 `_config` 改了：{seen['before']!r} → {after!r} —— "
                    "`adb_address` 一没，重连就回「没告诉我地址」，而用户什么都没改；"
                    "深合并语义下「用户清空所有项」不会表现为空表（那些键会带着旧值过来）"
                )
                assert after.get("adb_address") == "127.0.0.1:5555", (
                    f"[{label}] 地址被清掉了：{after.get('adb_address')!r}（期望旧值）"
                )
                assert ready is True, (
                    f"[{label}] `_config_ready` 倒退了 —— 下一个入口会再 dump() 一次，"
                    "白吃一次 IPC（而这次更新的真实原因恰恰是「载荷不可用」）"
                )
            assert seen["calls_after"] == seen["calls_before"], (
                f"`config.dump()` 被多调了 {seen['calls_after'] - seen['calls_before']} 次 —— "
                "守门分支若写成「读不到就重读一次 IPC」，等于把一次抖动放大成一次阻塞读"
            )

    # ② 反向对照：只给一个白名单键（非空）→ 必须真的应用
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), config=_CFG_OLD, home="home-gate-apply"
        ) as (plugin, _factory):
            applied_seen: dict[str, Any] = {}

            async def phase_apply() -> None:
                applied_seen["result"] = await plugin.on_config_change(
                    old_config=_CFG_OLD,
                    new_config={"arknights": {"adb_address": "10.0.0.9:5556"}},
                    mode="temporary",
                )
                applied_seen["config"] = dict(plugin._config)
                applied_seen["ready"] = plugin._config_ready

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase_apply()))
            assert exc2 is None, f"loop2 抛异常：{_fail_text(exc2)}"

            result = applied_seen["result"]
            assert isinstance(result, S.Ok), f"钩子没返回 Ok：{result!r}"
            assert (getattr(result, "value", None) or {}).get("applied") is True, (
                "只有一个白名单键（非空）的载荷被判成「没应用」："
                f"{(getattr(result, 'value', None) or {})!r} —— "
                "守门写成了「键不全就不覆盖」，正常热更新也会被一起挡掉"
            )
            assert applied_seen["config"].get("adb_address") == "10.0.0.9:5556", (
                f"新地址没落地：{applied_seen['config'].get('adb_address')!r}"
                "（期望 10.0.0.9:5556）—— 守门过宽时用户会看到「改了没用」"
            )
            assert applied_seen["ready"] is True, "应用之后 `_config_ready` 不该是 False"

    # ③ 边界：本来就没有任何配置 → 空载荷不必被挡（没有值可保护）
    with _tmpdir() as tmp:
        with _under_test(
            tmp, fetcher=_instant_fetcher(), config={}, home="home-gate-empty"
        ) as (plugin, _factory):
            empty_seen: dict[str, Any] = {}

            async def phase_empty() -> None:
                empty_seen["before"] = dict(plugin._config)
                empty_seen["result"] = await plugin.on_config_change(
                    old_config={}, new_config={}, mode="temporary"
                )
                empty_seen["after"] = dict(plugin._config)
                empty_seen["ready"] = plugin._config_ready

            exc1 = _run_phase(lambda: asyncio.run(plugin.on_startup()))
            assert exc1 is None, f"startup 抛异常：{_fail_text(exc1)}"
            exc2 = _run_phase(lambda: asyncio.run(phase_empty()))
            assert exc2 is None, f"loop2 抛异常：{_fail_text(exc2)}"

            assert empty_seen["before"] == {}, (
                f"前置不成立：空配置用例的初始 `_config` 不是空表：{empty_seen['before']!r}"
            )
            assert isinstance(empty_seen["result"], S.Ok), (
                f"空→空的热更新把钩子搞失败了：{empty_seen['result']!r}"
            )
            assert empty_seen["after"] == {}, (
                f"空载荷凭空造出了配置：{empty_seen['after']!r}"
            )
            assert empty_seen["ready"] is True, (
                "`_config_ready` 倒退了 —— 这次更新之后每个入口都会再 dump() 一次"
            )


@case("L23", "lifecycle", "config", "hardening")
def test_l23_string_bool_args_and_nonfinite_inline_limit():
    """L23 · 入口字符串布尔容错（save/clean="false"）、inf/nan 上限回落与关停预算派生。"""
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), home="home-l23") as (plugin, _factory):
            mod = sys.modules[plugin.__class__.__module__]

            # 1) SHUTDOWN_BUDGET 由 CANCEL_GRACE + DESTROY_TIMEOUT + 0.2 派生
            assert mod.SHUTDOWN_BUDGET == round(mod.CANCEL_GRACE + mod.DESTROY_TIMEOUT + 0.2, 6)

            # 2) _inline_limit_bytes 对 nan / inf / -inf 不抛异常，回落 2 MiB
            default_bytes = 2 * 1024 * 1024
            for bad in (float("nan"), float("inf"), float("-inf"), "nan", "inf"):
                assert mod._inline_limit_bytes({"max_inline_image_mb": bad}) == default_bytes

            # 3) arknights_capture / arknights_engine_repair 对字符串 "false"/"true" 容错
            recorded: dict[str, list[bool]] = {"capture": [], "repair": []}

            class _SpyOutcome:
                def __init__(self, payload: dict[str, Any]) -> None:
                    self.ok = True
                    self.user_text = "ok"
                    self._payload = payload

                def to_entry_dict(self) -> dict[str, Any]:
                    return dict(self._payload)

            class _SpyService:
                async def handle_capture(self, *, save: bool = False):
                    recorded["capture"].append(save)
                    return _SpyOutcome({"save": save})

                async def handle_engine_repair(self, *, clean: bool = False):
                    recorded["repair"].append(clean)
                    return _SpyOutcome({"clean": clean})

            async def phase() -> None:
                plugin._service = _SpyService()
                await plugin.arknights_capture(save="false")  # type: ignore[arg-type]
                await plugin.arknights_capture(save="true")   # type: ignore[arg-type]
                await plugin.arknights_engine_repair(clean="false")  # type: ignore[arg-type]
                await plugin.arknights_engine_repair(clean="true")   # type: ignore[arg-type]

            exc = _run_phase(lambda: asyncio.run(phase()))
            assert exc is None, f"L23 抛异常：{_fail_text(exc)}"
            assert recorded["capture"] == [False, True], (
                f"save='false'/'true' 解析错误：{recorded['capture']!r}"
            )
            assert recorded["repair"] == [False, True], (
                f"clean='false'/'true' 解析错误：{recorded['repair']!r}"
            )


@case("L24", "lifecycle", "ui")
def test_l24_dashboard_ui_context_decorator_and_fallback():
    """L24 · `@ui.context(id='dashboard')` 注册元数据与未就绪/已就绪两种状态的只读快照。"""
    with _tmpdir() as tmp:
        with _under_test(tmp, fetcher=_instant_fetcher(), home="home-l24") as (plugin, _factory):
            fn = getattr(plugin.__class__, "dashboard_context", None)
            assert callable(fn), "缺少 dashboard_context 方法"
            ui_meta = getattr(fn, "__neko_ui_context__", None)
            assert isinstance(ui_meta, dict) and ui_meta.get("id") == "dashboard", (
                f"dashboard_context 缺少 @ui.context(id='dashboard') 元数据：{ui_meta!r}"
            )
            assert getattr(fn, "__neko_ui_action__", None) is None, (
                "本次只读面板不应把 dashboard_context 标为 @ui.action"
            )

            seen: dict[str, Any] = {}

            async def phase() -> None:
                # 1) service 未就绪时调用：纯只读兜底，不抛错、不触发启动
                seen["before"] = await plugin.dashboard_context()
                # 2) service 就绪后委托 build_dashboard_context
                class _StubSvc:
                    async def build_dashboard_context(self) -> dict[str, Any]:
                        return {"service_ready": True, "memory": {"last_stage": "CE-5"}}

                plugin._service = _StubSvc()
                seen["after"] = await plugin.dashboard_context()

            exc = _run_phase(lambda: asyncio.run(phase()))
            assert exc is None, f"L24 抛异常：{_fail_text(exc)}"
            assert seen["before"]["service_ready"] is False
            assert seen["before"]["last_screenshot"] is None
            assert seen["after"]["service_ready"] is True
            assert seen["after"]["memory"]["last_stage"] == "CE-5"


if __name__ == "__main__":
    # `_runner.main()` 只认 --list/--id/--only，别把 --selftest 当成"跑全部"。
    if "--selftest" in sys.argv[1:]:
        raise SystemExit(R.selftest())
    raise SystemExit(R.main(sys.modules[__name__]))
