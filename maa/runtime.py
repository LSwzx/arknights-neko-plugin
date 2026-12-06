"""引擎生命周期与状态机。**唯一**允许推进 :class:`EngineState` 的对象。

三条不可让步的边界
------------------
1. **唯一权威位置**：``engine_root``（= ``data_path("maa")``，构造注入）。没有 ``maa_root``、
   没有插件目录下的 ``native/``、不扫 winget / ``%LOCALAPPDATA%`` / "常见安装路径"。
   手动放置 = 用户把解压结果放进这一个目录，``bootstrap()`` 发现三件套齐全就补写
   ``engine.json`` 并进 ``UNPACKED``（不下载、不覆盖）。探测的失败是**静默**的：
   它不会让任何用例变红，只会让"这次到底从哪加载的"变成谜（D6）。
2. **``bootstrap()`` 绝不等下载**：缺引擎时起一条后台任务后立刻返回 ``DOWNLOADING``。
   295 MB 与宿主 ``[plugin_runtime].timeout ≤ 300s`` 必须彻底解耦。
3. **``cancel_download()`` 必须 await**：只 ``cancel()`` 不 await，``finally`` 里的半包清理
   会被下一次 ``bootstrap`` 覆盖，残留的 ``.part`` 会让下一轮 ``verify_sha256`` 直接 mismatch
   ——用户会看到"下载的包被污染了"，而其实是我们没删干净。

失败一律落 ``ABSENT``（不是 ``FAILED``）：半包的 ``.part`` / ``.unpacking-*`` 必须删掉，
原因记在 ``last_error``。这样"没装"与"装坏了"在状态上统一，避免出现"半路卡住"这种
没人处理的第四种状态。
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import json
import logging
import os
import secrets
import shutil
import struct
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, TypeVar

from .adapter import DeviceProfile, LinkState, MaaAdapter, Resolution
from .errors import (
    PROVISION_CODES,
    AdbDisconnected,
    CaptureTimeout,
    DownloadFailure,
    EngineDownloadFailed,
    EngineError,
    EngineHashMismatch,
    EngineLayoutInvalid,
    EngineLoadFailed,
    EngineNotReady,
    EngineUnpackFailed,
    InstanceCreateFailed,
    PlatformUnsupported,
    ResourceLoadRejected,
    ResourceMissing,
    UnpackFailure,
)
from .provision import (
    KNOWN_RELEASES,
    ExtractResult,
    ReleaseSpec,
    atomic_download,
    safe_extract,
    verify_sha256,
)
from .wrapper import (
    DEFAULT_MAX_BUFFER_GROW,
    AsstHandle,
    AsstInstanceOptionKey,
    MaaCallError,
    MaaCoreWrapper,
    MaaPlatform,
)

logger = logging.getLogger(__name__)
trace_logger = logging.getLogger("arknights_neko_plugin.trace")


def _png_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """只读 PNG 固定头中的 IHDR 宽高；任何格式缺口都降级为 ``unknown``。"""
    try:
        if (
            len(data) < 24
            or not data.startswith(b"\x89PNG\r\n\x1a\n")
            or data[8:16] != b"\x00\x00\x00\rIHDR"
        ):
            return None, None
        width, height = struct.unpack(">II", data[16:24])
        if width == 0 or height == 0:
            return None, None
        return width, height
    except (struct.error, TypeError, ValueError):
        return None, None


__all__ = [
    "EngineState",
    "RuntimeLayout",
    "HealthSnapshot",
    "PurgeOutcome",
    "ProvisionPorts",
    "MaaRuntime",
    "DEFAULT_INSTANCE_OPTIONS",
    "SUPPORTED_CLIENT_SCOPE",
]

_MARKER_NAME: Final[str] = "engine.json"

_DOWNLOAD_PROGRESS_SHARE: Final[int] = 50
"""下载阶段在进度条里占的份额（0–50）。剩下 50–100 由 `_run_provision` 的四个阶段点
（55 / 60 / 90 / 100）推进。

为什么要分两段：295 MB 下完只等于"引擎可用"的一半 —— 后面还有 ~1 GB 解压与秒级装载。
不分段的坏处是"下载报 100%"紧接着"解压还要几十秒"，用户以为卡死；分段之后四个阶段点
都 > 50，与下载段的 0–49 天然单调（`_apply_progress` 还有高水位兜底）。
"""

DEFAULT_INSTANCE_OPTIONS: Final[Mapping[str, str]] = {
    "TouchMode": "minitouch",
    "AdbLiteEnabled": "1",
    "DeploymentWithPause": "0",
}
"""建实例后要立刻设置的选项（官方 GUI 也设这三项），**值是字符串**。

三条取值理由，改动前请先读：

* ``TouchMode = minitouch``：MAA 各平台的默认就是它，也是官方 GUI 的出厂值。
  ``maatouch`` 更快但要把一个可执行文件推进 ``/data/local/tmp``（属于"在设备上落地文件"，
  超出本插件"只读浏览"的边界）；``adb`` 模式每帧都走 ``adb exec-out``，截图最慢。
* ``AdbLiteEnabled = 1``：**截图稳定性相关**。关掉时 MAA 每次截图都要重连一次 adb，
  连拍场景（我们这个插件就是连拍）会明显抖；打开后复用连接。
  个别模拟器对这个模式兼容性差 —— 这时用 ``instance_options`` 覆盖成 ``"0"``，
  而不是改这里的默认值（默认值要对大多数人是对的）。
* ``DeploymentWithPause = 0``：本插件**不部署**，这一项只影响"暂停时是否自动部署"；
  显式写 0 是为了防止某天有人在别处把它打开，让一个只读插件开始动手。

不存在"引擎自动探测最优值"这回事：C API 只接受调用方给的字符串。
"""

INSTANCE_OPTION_KEYS: Final[Mapping[str, AsstInstanceOptionKey]] = {
    "TouchMode": AsstInstanceOptionKey.TOUCH_MODE,
    "DeploymentWithPause": AsstInstanceOptionKey.DEPLOYMENT_WITH_PAUSE,
    "AdbLiteEnabled": AsstInstanceOptionKey.ADB_LITE_ENABLED,
}
"""选项名 → C 枚举。名字用**可读名**而不是枚举值，是为了让日志/诊断能自解释。"""

SUPPORTED_CLIENT_SCOPE: Final[str] = "cn-official"
"""本插件**只支持国服官服**（官服 = 鹰角官方客户端；国服 = 中国大陆区服）。

为什么是"声明"而不是"检测"：MaaCore **没有任何 C API 能查询当前连接的客户端类型**
（客户端类型是识别阶段模板匹配出来的内部状态，``AsstGetImage`` / ``AsstConnected``
都给不出来）。所以这里不写"检测到外服就抛异常"这种看着很聪明、实际永远不会触发的
代码 —— 那正是上一轮刚清理掉的"死代码假绿"。

真正的防线放在两处：

* **声明**：这个常量进 ``status_snapshot()['client_scope']``，用户报障时一眼能看到
  "我们本来就没打算支持外服"，而不是去猜"为什么识别不准"；
* **文案**：``resource.*`` 一类失败的 hint 里明确写"只支持国服官服"，
  让外服用户**在第一次失败时**就知道原因，而不是反复重启。

为什么不做多资源（``cache`` 增量 / ``global`` 外服）：MAA 的 ``AsstLoadResource``
只接受"包含 ``resource`` 的那一层"，没有按子集加载的 API；要支持多客户端就得
同时分发多份模板（体积翻倍），而我们**一个国服都还没在真机上验过**。
按 ``docs/03-engine-provisioning.md`` 的原则：先锁一个范围把它做对。
"""


class EngineState(enum.Enum):
    ABSENT = "absent"            # 本地没有可用引擎（首次运行 / 用户清空）
    DOWNLOADING = "downloading"  # 正在下载归档
    VERIFIED = "verified"        # 归档落盘且 SHA256 匹配
    UNPACKED = "unpacked"        # 解压完成，磁盘上 lib + resource/ 齐备
    LOADED = "loaded"            # dlopen + 签名绑定 + AsstLoadResource + 实例创建 均成功
    READY = "ready"              # 以上全部 + ADB 已连接
    FAILED = "failed"            # 终态：某一步失败，last_error 非空


_TRANSITIONS: Final[dict[EngineState, frozenset[EngineState]]] = {
    EngineState.ABSENT: frozenset({EngineState.ABSENT, EngineState.DOWNLOADING,
                                   EngineState.UNPACKED, EngineState.FAILED}),
    EngineState.DOWNLOADING: frozenset({EngineState.DOWNLOADING, EngineState.VERIFIED,
                                        EngineState.ABSENT}),
    EngineState.VERIFIED: frozenset({EngineState.UNPACKED, EngineState.ABSENT,
                                     EngineState.FAILED}),
    EngineState.UNPACKED: frozenset({EngineState.LOADED, EngineState.ABSENT,
                                     EngineState.DOWNLOADING, EngineState.FAILED}),
    EngineState.LOADED: frozenset({EngineState.READY, EngineState.ABSENT,
                                   EngineState.DOWNLOADING, EngineState.FAILED}),
    EngineState.READY: frozenset({EngineState.LOADED, EngineState.ABSENT, EngineState.FAILED}),
    EngineState.FAILED: frozenset({EngineState.DOWNLOADING, EngineState.UNPACKED,
                                   EngineState.LOADED, EngineState.ABSENT,
                                   EngineState.FAILED}),
}
"""合法迁移表。**禁止**：``ABSENT→READY`` / ``ABSENT→LOADED`` / ``VERIFIED→READY`` /
``READY→DOWNLOADING`` / ``DOWNLOADING→UNPACKED`` / ``DOWNLOADING→LOADED`` /
``DOWNLOADING→FAILED``。非法迁移由 :meth:`MaaRuntime._set_state` 抛 ``EngineNotReady``，
而不是静默写入。

``DOWNLOADING→FAILED`` 被**刻意**排除：下载失败（网络/限流/磁盘满/哈希不符）与取消
一律回 ``ABSENT``，原因记 ``last_error``。落 ``FAILED`` 意味着"这台机器上引擎坏了、
需要人介入"，而一次网络抖动不该有这种语义——否则用户会被永久钉死在 ``FAILED``，
唯一的出路是重装。``FAILED`` 只留给"文件在磁盘上但装不起来"（布局歧义、dlopen 失败）。
"""


_PROVISIONING_STATES: Final[frozenset[EngineState]] = frozenset({
    EngineState.DOWNLOADING,
    EngineState.VERIFIED,
    EngineState.UNPACKED,
})
"""**有已知进度可报**的三态：下载 → 校验 → 解压/换入。

``download_progress`` / ``progress_phase`` 只在这三态有值（A1898 ⑦）。把它做成一个
常量而不是三处手写元组：``_apply_progress`` 的推进判据与 ``download_progress`` 的
取值窗口**必须**是同一集合，否则会出现"推得进去但读不出来"（旧实现正是这个形态：
60/90/100 被推进入 ``_progress``，而属性窗口只有 ``DOWNLOADING``）。
"""

# `_claim_stall_placeholder()` 的三种返回。用常量而不是布尔：三个结果对调用方的
# **处置**完全不同（写占位 / 直接返回 / 补一次 FAILED 落态），折成 bool 就必然要
# 在调用侧再猜一次"false 是哪一种"，而这正是 N2 那条竞态当初被写错的地方。
_STALL_INSTALLED: Final = "installed"
_STALL_PUBLISHED: Final = "published"
_STALL_SETTLED: Final = "settled"

_PROVISION_PHASE_TEXT: Final[Mapping[str, str]] = {
    "download": "下载引擎中…",
    "verify": "校验引擎包…",
    "unpack": "解压引擎中…",
    "commit": "落定引擎文件…",
    "finalize": "引擎包就绪，开始装载…",
}
"""阶段键 → 进度文案（喂 ``progress_sink``）。**不写进 entry 的用户文案**：
用户可见文案归 ``companion/service.py``（ADR-003），这里只用于宿主进度回调与日志。
阶段键本身是稳定诊断值，进 ``status_snapshot()['progress_phase']``。
"""


@dataclass(frozen=True, slots=True)
class RuntimeLayout:
    """磁盘布局的唯一推导点。

    存在的理由（旧实现的教训）：``resource`` 该传哪一层，上一版用"名字像不像 resource"
    猜过一次，猜错的代价是 ``AsstLoadResource`` 恒为 False 而用户看到"ADB 连不上"。
    本类要求**列全搜索路径 + 用磁盘事实判定**，且是全仓库唯一的推导入口。

    搜索范围刻意收窄：只在 ``engine_root`` 本身、``engine_root/bin``、
    ``engine_root/lib`` 三处找核心库（``engine_root`` 本身是主路径）。**命中两处即判
    歧义失败**，不取第一个（否则预放一份同名库就能顶掉真库）。
    """

    engine_root: Path
    library_path: Path | None
    resource_parent: Path | None
    resource_dir: Path | None
    marker_path: Path
    user_dir: Path
    data_dir: Path
    cache_dir: Path
    searched: tuple[Path, ...] = ()

    @classmethod
    def resolve(
        cls,
        *,
        engine_root: Path,
        user_dir: Path,
        data_dir: Path,
        cache_dir: Path,
    ) -> "RuntimeLayout":
        """纯函数：只看磁盘事实，**任一项缺失都不抛错**。"""
        root = Path(engine_root)
        names = MaaCoreWrapper.default_library_names()
        searched = tuple(
            directory / name
            for directory in (root, root / "bin", root / "lib")
            for name in names
        )
        found = [path for path in searched if path.is_file()]
        library_path = found[0] if len(found) == 1 else None

        resource_dir = root / "resource"
        resource_parent = root if resource_dir.is_dir() else None
        return cls(
            engine_root=root,
            library_path=library_path,
            resource_parent=resource_parent,
            resource_dir=resource_dir if resource_dir.is_dir() else None,
            marker_path=root / _MARKER_NAME,
            user_dir=Path(user_dir),
            data_dir=Path(data_dir),
            cache_dir=Path(cache_dir),
            searched=searched,
        )

    def compiled_libraries(self) -> tuple[Path, ...]:
        """实际存在的核心库（可能 >1 → 歧义）。"""
        return tuple(path for path in self.searched if path.is_file())

    def missing_pieces(self) -> Sequence[str]:
        """缺哪些自证件。名字是稳定的诊断键，不是文案。"""
        missing: list[str] = []
        if self.library_path is None:
            missing.append("library")
        if self.resource_parent is None:
            missing.append("resource")
        if not self.marker_path.is_file():
            missing.append(_MARKER_NAME)
        return tuple(missing)


@dataclass(frozen=True, slots=True)
class HealthSnapshot:
    """``health()`` 的返回值：不可变、可序列化、可直接塞进 entry 的 data。"""

    state: EngineState
    connected: bool
    version: str
    library_path: str | None
    resource_parent: str | None
    device: DeviceProfile | None
    resolution: Resolution | None
    image_size: tuple[int, int] | None
    download_progress: int | None
    error_code: str | None
    error_context: dict[str, Any]
    adapter_stats: dict[str, int]
    # 进度所处的阶段（``download`` / ``verify`` / ``unpack`` / ``commit`` / ``finalize``）。
    # 与 ``download_progress`` 成对读：数字回答"到多少"，阶段回答"在干什么"。
    # 有默认值是为了不破坏已经按 12 个字段构造它的外部代码（本仓没有，但它是公开类型）。
    progress_phase: str | None = None


@dataclass(frozen=True, slots=True)
class ProvisionPorts:
    """引导链路的两个可替换端口。**只服务测试**（R 组绝不发真网络、不真解压 295 MB）。

    Args:
        fetcher: ``(release: ReleaseSpec, target: Path, on_progress) -> Path``；
            默认走 :func:`provision.atomic_download`。签名里**只有一个 spec**：URL 由
            ``release.url`` 派生、期望哈希由 ``release.sha256`` 提供 —— "让用户/模型
            指定下载源"在这个接口上根本不存在（``atomic_download`` 已不再接受分开传的
            ``url`` / ``sha256``）。
        extractor: ``(archive: Path, target_dir: Path, release) -> Path | ExtractResult``；
            默认走 :func:`provision.safe_extract`（第三个参数只影响 0 命中时的诊断
            字段）。返回 ``Path`` 时 runtime 会自己定位核心库（只为兼容注入的简单
            解压器，生产路径永远返回 ``ExtractResult``）。
    """

    fetcher: Callable[..., Path] | None = None
    extractor: Callable[..., Any] | None = None


class _ExtractView:
    """注入式 extractor 只返回 ``Path`` 时的最小视图（字段名与 ``ExtractResult`` 对齐）。"""

    __slots__ = ("core_lib", "resource_dir", "selected", "skipped", "excluded", "skipped_sample")

    def __init__(self, root: Path, core_lib: Path | None) -> None:
        self.core_lib = core_lib
        self.resource_dir = root / "resource"
        self.selected = 0
        self.skipped = 0
        self.excluded = 0
        self.skipped_sample = ()


@dataclass(frozen=True, slots=True)
class PurgeOutcome:
    """一次 :meth:`MaaRuntime.purge` 的**实际**结果。

    存在理由：``repair --clean`` 承诺的是"清盘"，而 ``shutil.rmtree(..., ignore_errors=True)``
    在 Windows 上对**被映射的核心库**会静默失败（`[FACT]` 实测 ``os.remove`` 一个已
    ``ctypes.CDLL`` 加载的 DLL → ``PermissionError winerror=5``：模块句柄没有
    ``FILE_SHARE_DELETE``）。于是"清完了"这句话在一部分机器上是假的，而调用方
    **没有任何办法知道**。本类型就是把"到底删干净没有"变成返回值。

    为什么不在 purge 里重试几次：那不会改变结果 —— DLL 句柄要等**进程退出**才会释放
    （``wrapper.close()`` 只解 Python 侧引用，见 ``MaaCoreWrapper.close`` 的说明）。
    所以正确做法是如实上报 + 让下次清理回收，而不是假装删掉了。

    Attributes:
        root_removed: ``engine_root`` 整个消失（symlink 情形下指链接本身消失）。
        archive_removed: 已校验的归档（``cache_dir`` 里那份 295 MB）消失。
        residue: 仍然存在的**顶层**条目名（最多 8 个，只用于诊断，不是全量清单）。
        residue_count: 残留顶层条目总数（``> 0`` 就是"这次没清干净"）。
    """

    root_removed: bool
    archive_removed: bool
    residue: tuple[str, ...] = ()
    residue_count: int = 0

    @property
    def clean(self) -> bool:
        """是否真的清干净了。**唯一的判据来源**，不要在调用方各拼一次。"""
        return self.root_removed and self.archive_removed and self.residue_count == 0


class MaaRuntime:
    """引擎生命周期。**唯一**允许推进 :class:`EngineState` 的对象。

    路径全部构造注入，不接受插件实例：``__init__.py`` 负责把
    ``self.data_path("maa")`` / ``self.cache_path("maa")`` 展开成 ``Path`` 再传进来，
    runtime 本身不知道宿主存在（测试才能断言"产物全部落在注入目录下"）。
    """

    def __init__(
        self,
        *,
        engine_root: Path,
        user_dir: Path,
        data_dir: Path,
        cache_dir: Path,
        release: ReleaseSpec | None,
        progress_sink: Callable[[int, str], None] | None = None,
        provision_ports: "ProvisionPorts | None" = None,
        wrapper_factory: Callable[..., MaaCoreWrapper] | None = None,
        max_image_buffer_bytes: int = 64 * 1024 * 1024,
        max_buffer_grow: int = DEFAULT_MAX_BUFFER_GROW,
        connect_timeout: float = 15.0,
        capture_timeout: float = 8.0,
        resolution_grace: float = 2.0,
        load_timeout: float = 60.0,
        destroy_timeout: float = 5.0,
        cancel_grace: float = 5.0,
        use_env_proxy: bool = True,
        instance_options: Mapping[str, str] | None = None,
        trace_enabled: Callable[[], bool] | None = None,
    ) -> None:
        self._engine_root = Path(engine_root)
        self._user_dir = Path(user_dir)
        self._data_dir = Path(data_dir)
        self._cache_dir = Path(cache_dir)
        self._release = release
        self._progress_sink = progress_sink
        # 配置现读回调由宿主注入；None / 回调故障均关闭诊断，绝不在 maa/ 读配置。
        self._trace_enabled = trace_enabled
        self._ports = provision_ports or ProvisionPorts()
        self._wrapper_factory = wrapper_factory or MaaCoreWrapper

        self._max_image_buffer_bytes = int(max_image_buffer_bytes)
        self._max_buffer_grow = int(max_buffer_grow)
        self._connect_timeout = float(connect_timeout)
        self._capture_timeout = float(capture_timeout)
        self._resolution_grace = float(resolution_grace)
        self._load_timeout = float(load_timeout)
        self._destroy_timeout = float(destroy_timeout)
        # 取消下载时"等 worker 自己收尾"的宽限（秒）。只影响 ``_fetch`` 的取消分支：
        # 它是"给协作式取消留多久"，不是"下载要多久"。默认 5.0 保持不变；
        # 插件在关停路径上按预算传更小的值（``cancel_download(grace=...)``）。
        self._cancel_grace = float(cancel_grace)
        # 下载是否尊重 ``HTTP(S)_PROXY`` / ``ALL_PROXY``（以及 Windows 注册表里的系统代理）。
        # **产品层默认 True**：国内用户几乎都靠代理出网，"固定忽略环境代理"会让首次
        # 引导直接失败。低层 ``provision.atomic_download`` 的默认值仍是 ``False``
        # （T11 的保守基元，P24 守那条）—— 分层是刻意的：安全姿势归基元，产品体感归这里。
        # 代理只影响连接建立，白名单校验的是 URL、完整性由 pin 住的 sha256 兜住。
        self._use_env_proxy = bool(use_env_proxy)

        # 实例选项：**在默认值上覆盖**，不是"给了就用给的"。
        # 只给 AdbLiteEnabled 一个值时，TouchMode 仍要有值 —— 否则等于把其余开关
        # 交回给 MaaCore 的内部默认，而"部分设置"比"完全不设置"更难排查。
        merged: dict[str, str] = dict(DEFAULT_INSTANCE_OPTIONS)
        if instance_options:
            for name, value in instance_options.items():
                if name not in INSTANCE_OPTION_KEYS:
                    logger.warning("unknown instance option %r ignored", name)
                    continue
                merged[name] = str(value)
        self._instance_options: dict[str, str] = merged
        self._applied_options: dict[str, str] = {}
        self._rejected_options: dict[str, str] = {}

        self._state = EngineState.ABSENT
        self._last_error: EngineError | None = None
        self._progress: int | None = None
        # 当前进度所处的阶段（None = 没有正在推进的引导）。与 `_progress` 同生同灭：
        # 它们是一个事实的两半（"到多少" + "在干什么"），清空必须在同一处，
        # 所以只由 `_reset_progress()` / `_apply_progress()` 写。
        self._progress_phase: str | None = None
        # 进度的**单调高水位**：只由 `_apply_progress` 抬、只在 `_start_download` 清零。
        # 为什么不能拿 `_progress` 当基准：它在取消/结束时会被置 None，"迟到的 worker
        # 回调"随后就能把进度推回去；高水位不会被这些路径清掉。
        self._progress_max = 0
        self._download_task: asyncio.Task[None] | None = None
        self._cancel_event: threading.Event | None = None
        self._executor: ThreadPoolExecutor | None = None
        # 跨循环取消降级是否发生过（>0 表示"取消没能 await 收尾"）。只可观测，不参与判断。
        self._cancel_unawaited = False
        # "这次取消是为了**重启**，不是终止"——由 `cancel_download(to_absent=False)` 置位。
        # 只压 `cancel_download` 自己的落态是不够的：被取消的 `_run_provision` 在
        # `except CancelledError` 里还会独立把状态推成 `ABSENT`，于是 repair 的
        # cancel→restart 窗口里驱动协程看到 `absent` 就按"结束"退出，修完引擎也不连接。
        self._suppress_terminal_on_cancel = False

        self._wrapper: MaaCoreWrapper | None = None
        self._adapter: MaaAdapter | None = None
        # --- 装载单飞（⑩ M2）：同一时刻**最多一条** `maa-load` 线程 ---
        # `_load_flight` 是那条线程的 Future；`_load_inflight` 是给 status 用的只读事实。
        # 为什么需要：`wait_for` 超时只放弃**等待**，线程照旧跑完（Python 杀不了线程），
        # 于是 repair 的 `bootstrap(force=True)` 会和上一条线程并发穿过 `_load_chain` 的
        # 幂等判据（`self._handle` 要到 `create_instance()` 内部才非 0）→ 两个 AsstHandle、
        # 先那个永不 `AsstDestroy`。所以"有没有在飞"必须是一个**字段**，不能靠状态猜。
        self._load_flight: Future[None] | None = None
        self._load_inflight = False
        # "装载等待超时"留下的那条**占位** last_error 的身份（⑩ 的另一半）。
        # 存对象而不是 bool 是为了能在装载真的成功时**按身份**清掉它：
        # 只清自己写的那一条，别的错误（比如一次真实 adb 掉线）不许被抹掉。
        self._load_stall_error: EngineError | None = None
        # **哪一份 flight 已经公布过结论**（⑩ N2 窄竞态的另一半）。
        # 存 flight 身份而不是 bool / 计数器：超时分支要判的正是"**我等的这一份**有没有
        # 给出结论"。bool 会被上一轮/下一轮的 True 污染；计数器只能靠"等之前拍快照"比较，
        # 而"线程在我拍快照之前就成功、结果在我超时之后才被我看见"这条缝它盖不住
        # （公布发生在 future 置 done **之前**，中间差着一次 `set_result`）。
        # 身份比较对陈旧值天然免疫：旧 flight 的登记不会被我误认成自己。
        self._load_published_flight: Future[None] | None = None
        # 本进程是否曾经"等装载等到超时"（粘性，只在新一轮引导开始时归零）。
        # 与 `_load_stall_error` 分开：error 会被成功清掉，而这个事实**不该**跟着消失
        # —— 否则"这下怎么慢了一分钟"在事后快照里再也查不到。
        self._load_wait_timed_out = False
        # RLock 不是随手选的：`Future.add_done_callback` 在 future **已经完成**时会
        # **立刻在调用方线程**执行回调，而调用方此刻正持锁 → 普通 Lock 会自锁死。
        self._load_lock = threading.RLock()
        # 上一次 `purge()` 的实际结果（None = 本进程还没 purge 过）。见 PurgeOutcome。
        self._purge_outcome: PurgeOutcome | None = None
        self._handle: AsstHandle = 0
        self._resource_loaded = False
        self._device: DeviceProfile | None = None
        self._address = ""
        self._adb_path = ""
        self._connect_config = "General"
        # --- 销毁路径的可观测面（不参与任何业务判断，只为了让"有没有真的拆干净"
        #     在测试/真机复盘里能被断言，而不是靠读日志） ---
        self._teardown_in_progress = False
        self._stop_calls = 0            # 真的发出过几次 AsstStop
        self._destroy_calls = 0         # 真的发过几次销毁线程（=0 表示从未建实例）
        self._destroy_abandoned = 0     # 放弃等待的次数（>0 就是"已知会崩的窗口"）
        self._destroy_nowait_calls = 0  # 超闸兜底的"不等待销毁"跑了几次（≠ 放弃：它不等，所以无从判断成败）
        self._detach_invocations = 0    # 主动摘钩子成功了几次（仅放弃路径会 >0）
        # 被保活的实例：**唯一**被允许的有界泄漏。保活它不只是"方便诊断"——
        # C 线程可能还在里面跑，解引用 wrapper 会让 `_lib` / `add_dll_directory`
        # 句柄提前消失（见 destroy() 的不变量）。
        # 两个来源：超时放弃（`_teardown_instance`）与超闸兜底（`destroy_nowait`）。
        self._abandoned_wrappers: list[MaaCoreWrapper] = []
        # 上一次**成功**连接用的全部参数（address / adb_path / config / extras）。
        # 只在 READY 时用来做幂等短路：参数一模一样就没必要重连（见 _connect_serialized）。
        # 存参数而不是存"连过了"这个布尔，是因为"用户显式换了设备/配置"必须能重连。
        self._connected_params: (
            tuple[str, str, str, tuple[tuple[str, str], ...]] | None
        ) = None
        # 上一次真连时 extras 的**下发结果**（None = 没配 extras）。
        # 形状：{"keys": tuple[str, ...], "dispatched": bool, "error": str | None}。
        # 只记键名不记值；写进 status_snapshot()['connection_extras']，见 _dispatch_connection_extras。
        self._extras_status: dict[str, Any] | None = None
        # 连接互斥：``adapter.connect()`` 的第一件事是 ``_reset_session()``，
        # 两个 Connect 并发时后一个会把前一个正在等的分辨率/uuid 清掉（"冲掉状态"）。
        # 锁放在 runtime 而不是 adapter：adapter 的调用方只有这里，
        # 而锁跨"发号 → 等回调 → 等分辨率"三段，属于会话级，不是单次 C 调用级。
        self._connect_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # 只读快照
    # ------------------------------------------------------------------
    @property
    def state(self) -> EngineState:
        return self._state

    @property
    def last_error(self) -> EngineError | None:
        """最近一次**当前仍然成立**的失败原因。**派生快照**，不是可变共享字段。

        清空点一共四处（其余地方一律只写不清）：
          * :meth:`_start_download` —— 新一轮引导开始，上一轮的准备阶段错误全部过期；
          * :meth:`_clear_stale_provision_error` —— 进 ``LOADED`` 时按**错误码家族**
            （``PROVISION_CODES``）清，运行期故障（``AdbDisconnected`` 等）不在家族里，
            因此不会被顺带抹掉；
          * :meth:`_publish_load_success` —— 按**对象身份**清掉"装载等超时"那条占位；
          * :meth:`connect` 的成功出口 —— 连上了就是"现在没有故障"，无条件清。
        """
        return self._last_error

    @property
    def adapter(self) -> MaaAdapter | None:
        return self._adapter

    @property
    def lifecycle_stats(self) -> dict[str, int]:
        """销毁路径的计数器。**只读、纯整数、可直接断言**。

        为什么把它们做成公开属性而不是只写日志：``on_shutdown`` 是宿主最后调用的
        那个钩子，事后没人能再问 ``wrapper.callback_attached``（那时 wrapper 已经是
        ``None``）。"超时放弃后到底有没有摘钩子"这条安全断言必须能在**销毁之后**
        查到，否则它就只是一句注释。

        键的含义：

        * ``stop_calls`` / ``destroy_calls``：真的发出去的 C 调用次数。重复关机的
          正确表现是**各为 1**（不是 2、3），这是幂等性的可断言形式；
        * ``destroy_abandoned``：放弃等待的次数，``> 0`` 就是那个"已知会崩的窗口"；
        * ``destroy_nowait_calls``：``on_shutdown`` 超闸后走的那条"不等待销毁"跑了几次。
          **刻意与 ``destroy_abandoned`` 分开**：那条路径根本不等，所以"Stop→Destroy 到底
          成没成"无从判断 —— 混进 ``destroy_abandoned`` 会把一次顺利的原生销毁报成放弃；
        * ``detach_invocations``：成功摘钩子的次数，正常路径恒为 0
          （正常路径由 ``wrapper.close()`` 摘，那条路不算"主动摘钩子"）；
        * ``abandoned_wrappers``：被保活的 wrapper 个数，**≥** ``destroy_abandoned +
          destroy_nowait_calls``（两条路径都把 wrapper 留给进程生命周期，因为 C 线程可能
          还在里面跑）；
        * ``teardown_in_progress``：当前是否正有一次销毁在跑（并发重入的保护标志）。
        """
        return {
            "stop_calls": self._stop_calls,
            "destroy_calls": self._destroy_calls,
            "destroy_abandoned": self._destroy_abandoned,
            "destroy_nowait_calls": self._destroy_nowait_calls,
            "detach_invocations": self._detach_invocations,
            "abandoned_wrappers": len(self._abandoned_wrappers),
            "teardown_in_progress": int(self._teardown_in_progress),
            # 跨循环取消降级是否发生过：`1` 表示"取消了但没能 await 收尾"。
            # 只可观测、不参与判断 —— 没有它，这条降级路径在真机上发生了也看不出来。
            "cancel_unawaited": int(self._cancel_unawaited),
        }

    @property
    def layout(self) -> RuntimeLayout:
        """每次现算：下载/解压会改变磁盘事实，缓存就必然撒谎。"""
        return RuntimeLayout.resolve(
            engine_root=self._engine_root,
            user_dir=self._user_dir,
            data_dir=self._data_dir,
            cache_dir=self._cache_dir,
        )

    @property
    def download_task(self) -> asyncio.Task[None] | None:
        """当前后台引导任务（``None`` 或已完成）。**只读**。"""
        return self._download_task

    @property
    def load_inflight(self) -> bool:
        """是否还有一条 ``maa-load`` 线程在飞。**只读、不碰磁盘、不碰事件循环。**

        与 ``status_snapshot()['load_inflight']`` 同源，区别只在于**代价**：那个快照每次
        都要 ``RuntimeLayout.resolve`` 去探三处核心库（3×N 次 ``is_file()``），
        给"每 20ms 轮询一次"当信号用等于拿磁盘 I/O 换进度确定性。驱动协程要等装载落定
        时应该用它或 :meth:`wait_load_settled`，**不要**轮询整份 status。
        """
        return bool(self._load_inflight)

    async def wait_load_settled(self, *, timeout: float | None = None) -> bool:
        """等"当前这条装载线程"落定。**只观测**：不推状态、不连接、不发任何 C 调用。

        A1898 ⑩ 的接手面：装载等待超时后 :meth:`_load_engine` 只是放弃**等待**，
        ``maa-load`` 线程仍会跑完并把状态推到 ``LOADED``（`create_instance` 里那句）
        或 ``FAILED``（:meth:`_publish_load_failure`）。但那时 ``_run_provision`` 早已返回、
        ``__init__`` 的驱动协程也已经跳出循环 —— "晚到的成功"没人接手，用户停在
        ``unpacked``，直到他手动点一次修复。状态本身是**对的**，缺的是"谁来接着连"。

        为什么本方法**不**自己 connect：address / adb_path / config 的权威在 ``__init__``
        （配置在那一边解析，runtime 不知道宿主存在）。runtime 自己发一次 Connect 就得
        复制一份配置解析逻辑，那正是"两个真相"。所以这里只提供**可等待的信号**：
        调用方 ``await`` 它，醒来后按 ``state`` 决定"连"还是"报错"。

        相比轮询 ``load_inflight`` 的两个好处：不必反复打盘（见 :attr:`load_inflight`），
        也不会因为采样间隔把"装完了"漏成一个 `sleep` 抖动。

        Args:
            timeout: 最长等多久（``None`` = 一直等到落定）。

        Returns:
            ``True`` = 已落定（成功、失败、本来就没有在飞的装载都算）；
            ``False`` = 等到 ``timeout`` 还没落定（线程还在跑）。

        **失败不在这里抛**：真因已由 :meth:`_publish_load_failure` 公布进
        ``state`` / ``last_error``，调用方读快照即可。这里抛错只会让"装载失败"和
        "等待方自己被取消"混成一种。
        """
        with self._load_lock:
            flight = self._load_flight
        if flight is None or flight.done():
            return True
        # shield：`wrap_future` 在 asyncio 侧挂了取消传导，超时取消包装器会把
        # `source.cancel()` 打到**共享的** concurrent future 上，而
        # `_spawn_daemon_call` 的 runner 第一句是 `set_running_or_notify_cancel()`
        # —— 那会在窄窗口里把装载**静默**取消掉（与 `_load_engine` 里的 shield 同因）。
        #
        # `_retire_wrapped_future`：超时那一趟我们只取消 shield，内层这个 future 会在
        # "晚到失败"时带着一条没人读的异常被 GC（一条 `Future exception was never
        # retrieved` + 创建点 traceback）。给它挂上回收路径 —— 只回收噪声，
        # 不改变 await 的抛出语义，也不改 shield 的取消隔离。
        waiter = asyncio.shield(_retire_wrapped_future(asyncio.wrap_future(flight)))
        try:
            if timeout is None:
                await waiter
            else:
                await asyncio.wait_for(waiter, timeout=float(timeout))
        except asyncio.TimeoutError:
            return False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 装载失败也算"落定"，真因在 state/last_error
            return True
        return True

    @property
    def purge_outcome(self) -> PurgeOutcome | None:
        """上一次 :meth:`purge` 的实际结果（``None`` = 本进程还没清过盘）。**只读**。

        与 ``status_snapshot()['purge']`` 同源。之所以单独开一个属性：服务层的文案
        （"有几项要重启宿主才能删"）不该去解析 status 字典，也不该读私有字段；
        它按**能力探测**取用（``getattr(runtime, "purge_outcome", None)``，与探测
        ``purge`` 本身同一套写法），所以老实现/测试替身没有这个属性也不会炸。
        """
        return self._purge_outcome

    @property
    def download_progress(self) -> int | None:
        """引擎就绪度 0–100，覆盖**整条引导链**：下载 0–49 → 校验 55 → 解压/换入 60–100。

        只在"正在推进且有已知进度"的三态（``DOWNLOADING`` / ``VERIFIED`` / ``UNPACKED``，
        见 :data:`_PROVISIONING_STATES`）有值；其余状态（``ABSENT`` / ``LOADED`` /
        ``READY`` / ``FAILED``）为 ``None``。**``None`` 从不等于 0%**。

        A1898 ⑦（为什么窗口从"只有 DOWNLOADING"放宽到这三态）：旧实现的 55/60/90/100
        只发往 ``progress_sink``，而 ``__init__._on_progress`` 只把它写进一个**全仓没人读**
        的 ``_last_progress``；于是用户看到"下载 49%"之后，校验（295 MB 重读）与解压
        （≈1 GB 落盘，几十秒到几分钟）整段**一个百分比都没有**。用户在最长的那一段里
        拿到的是"没动静"。

        为什么不新开一个 ``phase_progress``：``companion/service.py::_snapshot`` 的白名单、
        ``_state_line`` 的进度渲染、``EngineNotReady.progress`` 三处**已经**把
        ``download_progress`` 接到用户面前了。再加一个字段等于同一个事实两个真相
        （谁来保证两者单调一致？），而且新字段要连改三处白名单才到得了用户 ——
        "名字里多一个 download"的代价远小于此。

        **"不在下载"与"还没报上来"这条区分没有丢**：它一直是 ``(state, progress)``
        **成对**读出来的 —— ``downloading + None`` = 还没报上来（``_start_download``
        会先写 0，这个窗口只有一瞬），非推进态 ``None`` = 确实没有进度可报；
        任何状态下都不会把 ``None`` 渲染成 0%。
        """
        if self._state not in _PROVISIONING_STATES:
            return None
        return self._progress

    @property
    def progress_phase(self) -> str | None:
        """进度所处阶段：``download`` / ``verify`` / ``unpack`` / ``commit`` / ``finalize``。

        与 :attr:`download_progress` 同窗口（不在那三态时一律 ``None``）。分开给是因为
        "49% 在下载"和"55% 在校验"对同一句"已 55%"的解释完全不同 —— 没有这个字段，
        用户只能靠状态名去猜那 50–100 到底在干什么。
        """
        if self._state not in _PROVISIONING_STATES:
            return None
        return self._progress_phase

    def health(self) -> HealthSnapshot:
        # 惰性收敛：断线后不该继续报 READY（理由见 _converge_link_state）。
        self._converge_link_state()
        layout = self.layout
        error = self._last_error
        adapter = self._adapter
        stats: dict[str, int] = {}
        if adapter is not None:
            snapshot = adapter.stats()
            stats = {
                "events_received": snapshot.events_received,
                "events_dropped_late": snapshot.events_dropped_late,
                "events_dropped_broken": snapshot.events_dropped_broken,
                "pending_calls": snapshot.pending_calls,
                "loop_binds": snapshot.loop_binds,
                "resolution_events": snapshot.resolution_events,
            }
        # ``connected`` 不许和链路事实打架：``AsstConnected`` 是 C 侧探针，掉线瞬间
        # 它可能还返回 true（controller 对象还在）。链路已断就是 false —— 这条判据的
        # 语义是"现在能不能用"，不是"对象还在不在"。
        link_down = adapter is not None and adapter.link_state is LinkState.DISCONNECTED
        return HealthSnapshot(
            state=self._state,
            connected=bool(adapter is not None and not link_down and adapter.is_healthy()),
            version=self._wrapper.version if self._wrapper is not None else "",
            library_path=str(layout.library_path) if layout.library_path else None,
            resource_parent=str(layout.resource_parent) if layout.resource_parent else None,
            device=self._device,
            resolution=self._adapter.resolution() if self._adapter is not None else None,
            image_size=None,
            download_progress=self.download_progress,
            error_code=error.code.value if error is not None and error.code else None,
            error_context=dict(error.context) if error is not None else {},
            adapter_stats=stats,
            progress_phase=self.progress_phase,
        )

    def status_snapshot(self) -> dict[str, Any]:
        """给 entry 的完整诊断（结构化字段，不含文案）。"""
        # 与 health() 同一个收敛点：status 是用户第一个会看的地方，
        # 断线后它必须显示 loaded + link_state=disconnected，而不是"一切就绪"。
        self._converge_link_state()
        layout = self.layout
        return {
            "state": self._state.value,
            "engine_root": str(self._engine_root),
            "library_path": str(layout.library_path) if layout.library_path else None,
            "resource_parent": str(layout.resource_parent) if layout.resource_parent else None,
            "missing_pieces": list(layout.missing_pieces()),
            "searched": [str(path) for path in layout.searched],
            "release_version": self._release.version if self._release is not None else None,
            "download_progress": self.download_progress,
            # 55/60/90/100 这四个数在 A1898 之前只发给 `progress_sink`（`__init__._on_progress`
            # 只写进一个没人读的字段）。现在它们随 `download_progress` 一起可见，阶段名单独
            # 给一位：`download_progress=55, progress_phase="verify"` 读作"校验中 55%"。
            "progress_phase": self.progress_phase,
            # 客户端范围是**声明**，不是检测结果（见 SUPPORTED_CLIENT_SCOPE）：
            # 写进诊断是为了让"识别不准"的报障能第一时间排除"外服"这个变量。
            "client_scope": SUPPORTED_CLIENT_SCOPE,
            "connect_config": self._connect_config,
            "link_state": (
                self._adapter.link_state.value if self._adapter is not None else "unknown"
            ),
            "instance_options": {
                "requested": dict(self._instance_options),
                "applied": dict(self._applied_options),
                "rejected": dict(self._rejected_options),
            },
            # None = 这次连接没配 extras；否则 {"keys", "dispatched", "error"}。
            # dispatched=True 只表示"调用发出去了"（C 侧是 void + 静默 return），
            # 不代表 MaaCore 解析成功 —— 字段名刻意不叫 applied。
            "connection_extras": self._extras_snapshot(),
            # 装载是否还在飞（⑩ M3）。`state=unpacked` + `load_inflight=true` 读作
            # "正在装，别催"；`false` 才是"装完了/装不动了"。没有这一位的话，
            # "超时放弃等待但线程还在跑"在快照上与"真的失败了"无法区分。
            "load_inflight": bool(self._load_inflight),
            # 本进程**曾经**等到装载超时（⑩）：粘性，只在新一轮引导（`_start_download`）
            # 开始时归零。装载随后成功的话 `error` 会被清空（那条占位 error 是"我等到超时了"，
            # 不是"装载失败了"），但"这次慢过"这个事实仍要留得下来 —— 否则事后复盘
            # "为什么晚了一分钟才连上"在快照里一个字都查不到。
            "load_wait_timed_out": bool(self._load_wait_timed_out),
            # 上一次 `purge()` 的实际结果（None = 本进程还没清过盘）。
            # `residue_count > 0` = 有文件被**本进程**映射，要等进程退出才删得掉；
            # 只写日志不够 —— 用户看到的是"清了但磁盘没全回来"，必须能被查询。
            "purge": (
                None
                if self._purge_outcome is None
                else {
                    "root_removed": self._purge_outcome.root_removed,
                    "archive_removed": self._purge_outcome.archive_removed,
                    "residue": list(self._purge_outcome.residue),
                    "residue_count": self._purge_outcome.residue_count,
                    "clean": self._purge_outcome.clean,
                }
            ),
            "error": self._last_error.to_dict() if self._last_error is not None else None,
            "device": None if self._device is None else {
                "connected": self._device.connected,
                "uuid": self._device.uuid,
                "resolution": self._device.resolution.status.value,
                "width": self._device.resolution.width,
                "height": self._device.resolution.height,
            },
        }

    # ------------------------------------------------------------------
    # 阶段 1~3：获取引擎
    # ------------------------------------------------------------------
    async def bootstrap(self, *, force: bool = False) -> EngineState:
        """幂等主入口：**起任务 / 立即返回，绝不等下载完成**。

        判据顺序：

          1. 已有一条后台任务在跑：``force=False`` 直接返回当前 state；
             ``force=True`` 先 ``cancel()`` 旧任务并 **await 收尾**，再起新任务；
          2. 布局完整（三件套齐全）：不动下载，直接 ``UNPACKED`` → 尝试装载 ``LOADED``；
             若只是 ``engine.json`` 缺失/哈希不符（用户手动放置），**补写标记**后同样进入；
          3. 布局歧义（核心库命中 >1 处）：落 ``FAILED``（``EngineLayoutInvalid``），不下载；
          4. 真缺引擎：``release is None`` → ``PlatformUnsupported``；否则起后台任务 →
             ``DOWNLOADING``。

        除 ``PlatformUnsupported`` 外**不抛错**：所有失败都落成状态 + ``last_error``
        （``on_startup`` 是 lifecycle 钩子，抛错会被宿主判 startup-failed）。
        """
        self._loop_hint()
        task = self._download_task
        if task is not None and not task.done():
            if not force:
                return self._state
            # 不落 ABSENT：这条路径紧接着会起新任务，中间那一瞬是**假终态**。
            await self.cancel_download(to_absent=False)

        self._download_task = None
        if self._state in (EngineState.READY, EngineState.LOADED):
            return self._state

        layout = self.layout
        ambiguous = layout.compiled_libraries()
        if len(ambiguous) > 1:
            self._last_error = EngineLayoutInvalid(
                root=self._engine_root,
                missing=(),
                found=tuple(str(path) for path in ambiguous),
            )
            self._set_state(EngineState.FAILED)
            return self._state

        missing = list(layout.missing_pieces())
        if not missing:
            if self._state is not EngineState.UNPACKED:
                self._set_state(EngineState.UNPACKED)
            await self._load_engine()
            return self._state
        if set(missing) == {_MARKER_NAME}:
            # 手动放置：磁盘事实完整，只缺/错版本标记 → 补写，绝不下载、绝不覆盖用户文件。
            self._write_marker(
                self._engine_root, source="manual", version="unknown", sha256=None
            )
            self._set_state(EngineState.UNPACKED)
            await self._load_engine()
            return self._state

        if self._release is None:
            raise PlatformUnsupported(
                system=_platform_key(), supported=tuple(KNOWN_RELEASES)
            )

        self._start_download()
        return EngineState.DOWNLOADING

    async def cancel_download(self, *, grace: float = 5.0, to_absent: bool = True) -> None:
        """取消后台引导任务并 **await 其收尾**，然后 ``state → ABSENT``。

        必须 await：只 ``cancel()`` 不 await 的话，``finally`` 里的清理还没跑完就被
        下一次 ``bootstrap`` 覆盖，半包残留 → 下一轮 ``verify_sha256`` 直接 mismatch。

        Args:
            grace: 等下载 worker 自己收尾的宽限（秒）。会写进 ``self._cancel_grace``，
                由在飞的 :meth:`_fetch` 在取消分支读走（默认 5.0 不变；关停路径传更小的值）。
            to_absent: 是否把 ``DOWNLOADING`` 落成 ``ABSENT``。``bootstrap(force=True)``
                传 ``False``：它紧接着就会起新任务，中间那一下 ``ABSENT`` 是**假终态**，
                状态轮询会看到"消失又出现"，把"重启中"误读成"被取消了"。

        **跨循环降级（不抛错）**：宿主有多个 ``asyncio.run`` 循环（startup / 命令循环 /
        shutdown 各一个）。下载任务若生在循环 A、而本方法在循环 B 上被调用，
        ``await task`` 会抛 ``ValueError: The future belongs to a different loop``、
        ``task.cancel()`` 还可能抛 ``RuntimeError: Event loop is closed``
        （[FACT] 3.11 实测）。这时**只降级不报错**：置协作取消标记 + 尽力 cancel，
        不 await，然后照常落 ``ABSENT``。代价是"半包清理交给那个循环自己的 finally"，
        比在关停路径上抛异常好得多 —— 后者会让宿主直接 terminate 整个进程。
        """
        task, self._download_task = self._download_task, None
        # 告诉"被取消的那个任务"：这次取消是重启的前半段，别把状态推成终态。
        self._suppress_terminal_on_cancel = not to_absent
        cancel = self._cancel_event
        self._cancel_event = None
        if cancel is not None:
            cancel.set()
        if task is not None and not task.done():
            # 宽限只在"等这个任务收尾"这段窗口内生效，结束就恢复原值：
            # 若把 0.3 留在字段上，后续 `bootstrap(force=True)` / `repair` 的取消
            # 会静默用上关停口径，语义被上一次关停污染。
            previous_grace = self._cancel_grace
            self._cancel_grace = float(grace)
            try:
                if _task_foreign_loop(task):
                    # 绝不能 await / 依赖 cancel 生效：那个循环可能已经关掉了。
                    self._cancel_unawaited = True
                    logger.warning(
                        "download task belongs to another event loop; cancelling without "
                        "awaiting it (cancel_unawaited=True) — partial cleanup is left to "
                        "that loop's own finally, state still drops to ABSENT"
                    )
                    with contextlib.suppress(Exception):
                        task.cancel()
                else:
                    task.cancel()
                    # **有上界**地给任务一个收尾窗口，但**不 await 它**。
                    #
                    # 为什么不是 `await asyncio.wait_for(task, timeout=grace)`：
                    # 3.11+ 的 `wait_for` 靠"取消等待方"来传导超时；如果被等的任务正卡在
                    # **同步**的 finally 里（`_run_provision` 的 finally 是
                    # `_cleanup_partials`，纯 unlink/rmtree，没有 await 点），取消投递不
                    # 进去，等待方会一起挂住 —— 实测 `wait_for(task, 0.3)` 在"finally 同步
                    # 阻塞 2s"的场景下跑了 **2.32s**，宽限形同虚设。
                    # `asyncio.wait` 的超时由定时器驱动，到点就返回 (done, pending)，
                    # 不关心那个任务是否还在收尾，所以它是这里唯一能真正兜住墙钟的原语。
                    done, pending = await asyncio.wait({task}, timeout=float(grace))
                    if pending:
                        logger.warning(
                            "download task did not finish within %.2fs grace; "
                            "abandoning wait (its finally may still be running)",
                            float(grace),
                        )
                    for finished in done:
                        # `Task.exception()` 在**被取消**的任务上会抛 CancelledError
                        # （不是返回它）。取消是这条路径的常态，必须先判 cancelled，
                        # 否则 `cancel_download()` 自己会把取消当异常抛给调用方。
                        if finished.cancelled():
                            continue
                        exc = finished.exception()
                        if exc is not None:
                            logger.debug(
                                "download task ended with error while cancelling",
                                exc_info=exc,
                            )
            finally:
                self._cancel_grace = previous_grace
        if task is not None:
            # 即使任务还没来得及跑第一行，取消这个事实也必须留下来（否则用户点取消后
            # 状态机回到 ABSENT 却没有任何原因，看起来像"什么都没发生"）。
            self._last_error = EngineDownloadFailed(
                url=self._release.url if self._release is not None else "",
                target=self._archive_path(),
                kind=DownloadFailure.CANCELLED,
                detail="cancelled by host/user",
            )
        if to_absent and self._state is EngineState.DOWNLOADING:
            self._set_state(EngineState.ABSENT)
        self._reset_progress()
        self._cleanup_partials(self._archive_path(), None)

    async def ensure_ready(self) -> None:
        """业务侧的"我要用引擎"守卫。**不推进状态机**，只断言。

        未就绪时**快速失败**（不等），并把进度带出去：``progress`` 覆盖下载 / 校验 /
        解压三态（见 :attr:`download_progress`），所以"卡在解压"与"还没开始"在
        ``EngineNotReady`` 上就能分开；``progress=None`` 表示**没有正在推进的引导**，
        不是 0%（下载入口会先写 ``progress=0``，所以真在下的时候拿到的是 0–100）。

        Raises:
            EngineNotReady: ``state`` 未到 READY
            AdbDisconnected: 状态说 READY 但链路已断（``Disconnect`` 事件）或
                ``is_connected()`` 已为假
            EngineLoadFailed: 库根本没加载成功（state 停在 FAILED）
        """
        if self._state is EngineState.READY:
            # 先收敛链路事实：DISCONNECTED 时立刻用**真实原因**失败，
            # 而不是让调用方先去等满 capture_timeout（那会报成"截图卡住"，
            # 把"掉线"这个真因藏起来）。
            link_down = self._converge_link_state()
            if link_down is not None:
                raise link_down
            if not self._is_connected():
                # 状态说 READY、C 侧探针却说没连着：必须落回 `LOADED`，而且**这条掉线原因
                # 必须落进 `last_error`**。
                #
                # 旧实现只 `_set_state(LOADED)` 就 raise：用户拿到一句"掉线"，事后
                # `status_snapshot()['error']` 却是 `None` —— 原因被 `raise` 带走了，
                # 谁都没留下记录。快照说"loaded 但没错误"、用户说"刚才提示我掉线"，
                # 这是同一类"文案与诊断不一致"（A1920 同源）。
                #
                # 走 `_sink_to_loaded()` 而不是手写"写 error + 落状态"两行：它是"沉到
                # LOADED"的**唯一收口**（写 error → 丢会话缓存 → READY→LOADED），
                # 与 `note_link_down()` / `mark_degraded()` 同一条路径；手写就是第二份真相，
                # 下次加字段（比如会话缓存里再多一样）又会漏一处。
                #
                # `raise` 序列不变：仍然是 `AdbDisconnected`，仍然在状态落定之后抛。
                exc = AdbDisconnected(
                    address=self._address,
                    why="engine state was READY but is_connected() is false",
                    adb_path=self._adb_path,
                )
                self._sink_to_loaded(exc)
                raise exc
            return
        if self._state is EngineState.FAILED and isinstance(self._last_error, EngineLoadFailed):
            raise self._last_error
        required = {
            EngineState.DOWNLOADING: ("download_complete",),
            EngineState.ABSENT: ("engine",),
            EngineState.FAILED: ("engine",),
            EngineState.VERIFIED: ("engine_unpacked",),
            EngineState.UNPACKED: ("engine_loaded",),
            EngineState.LOADED: ("connection",),
        }.get(self._state, ("engine_ready",))
        raise EngineNotReady(
            state=self._state.value,
            required=required,
            progress=self.download_progress,
        )

    def _trace_is_enabled(self) -> bool:
        """安全读取宿主注入的现值；缺省与判定故障都视为关闭。"""
        callback = self._trace_enabled
        if callback is None:
            return False
        try:
            return bool(callback())
        except Exception:  # noqa: BLE001 - 观测开关不得影响截图主路径
            return False

    async def capture(self) -> bytes:
        """薄编排：``ensure_ready()`` → ``adapter.capture()``。不吞 ``EngineError``。"""
        started = time.perf_counter()
        stage = "ensure_ready"
        try:
            await self.ensure_ready()
            stage = "adapter"
            adapter = self._adapter
            if adapter is None:
                raise EngineNotReady(state=self._state.value, required=("adapter",))
            stage = "device/screencap"
            data = await adapter.capture()
        except asyncio.CancelledError:
            if self._trace_is_enabled():
                trace_logger.info(
                    "capture failed stage=%s error_code=cancelled error_type=CancelledError "
                    "elapsed_ms=%.1f",
                    stage,
                    (time.perf_counter() - started) * 1000,
                )
            raise
        except Exception as exc:
            if self._trace_is_enabled():
                error_code = getattr(exc, "code", None)
                trace_logger.info(
                    "capture failed stage=%s error_code=%s error_type=%s elapsed_ms=%.1f",
                    stage,
                    getattr(error_code, "value", error_code) or "unknown",
                    type(exc).__name__,
                    (time.perf_counter() - started) * 1000,
                )
            raise

        if self._trace_is_enabled():
            try:
                width, height = _png_dimensions(data)
            except Exception:  # noqa: BLE001 - 尺寸诊断的任何异常都不得让截图失败
                width, height = None, None
            trace_logger.info(
                "capture succeeded source=device/screencap png_bytes=%d width=%s height=%s "
                "elapsed_ms=%.1f",
                len(data),
                width if width is not None else "unknown",
                height if height is not None else "unknown",
                (time.perf_counter() - started) * 1000,
            )
        # 本层原样透传 MAA PNG（不缩放/裁剪/重编码）；二次压缩只可能在宿主 images.upload。
        return data

    # ------------------------------------------------------------------
    # 后台任务本体
    # ------------------------------------------------------------------
    def _start_download(self) -> None:
        self._cancel_event = threading.Event()
        # 新任务接手：重启意图到此结束，之后任何取消都按调用方给的 `to_absent` 走。
        self._suppress_terminal_on_cancel = False
        self._progress = 0
        self._progress_phase = "download"
        # 高水位只在新一轮 provision 开始时清零（`_apply_progress` 用它挡迟到/乱序回调）。
        # **不要**在 `_run_provision` 的 finally 里清：那之后 worker 的一条迟到回调
        # 就能把已经走到 100 的进度条推回 49。
        self._progress_max = 0
        # "这次装载等超时"是**单轮**事实：新一轮引导开始时归零，否则上一轮的慢
        # 会永久挂在状态页上（用户会以为现在也慢）。
        self._load_wait_timed_out = False
        self._load_stall_error = None
        # **无条件**清 `last_error`：走到这里必然意味着"要下/要装一份新引擎"
        # （`bootstrap` 在 `READY`/`LOADED` 已经提前返回，缺引擎才会落到这里），
        # 所以此刻磁盘上没有可用引擎、也就不存在"正在生效的运行期故障"可被抹掉 ——
        # 而上一轮的下载/校验/解压/装载错误在**新一轮开始**这一刻已经过期。
        #
        # 不清的后果（复审原文）：下载被取消或失败 → 重下成功 → 用户没配 `adb_address`
        # → 状态是 `loaded` 却带着旧的 `download.cancelled` / `download_failed`；
        # `handle_status` 照样播"最近一次故障码是…"，用户被推去修一个不存在的故障。
        # 取消那条尤其明显：`cancel_download()` 为了"取消也要留痕"写了 CANCELLED，
        # 而 `bootstrap(force=True)` 紧接着就 `_start_download()` —— 新一轮已经开始，
        # 那条留痕不该跟到下一轮的结果里（它属于**上一轮**的结束，不是这一轮的原因）。
        #
        # 那"完整重装"（destroy → ABSENT → bootstrap）顺手清掉一条旧 `AdbDisconnected`
        # 算不算抹掉真故障？**不算**：`destroy()` 已经把会话拆了，那条 error 描述的是
        # 一个**已经不存在的**连接；"生效中的故障"必须有一个还活着的对象来承载，
        # 这里没有。留下它反而会让新一轮的 fast-path 短路（见 `bootstrap` 对
        # `FAILED` + `EngineLoadFailed` 的短路逻辑）与状态页读到一个双主语快照。
        self._last_error = None
        self._set_state(EngineState.DOWNLOADING)
        self._emit(0, _PROVISION_PHASE_TEXT["download"])
        self._download_task = asyncio.create_task(self._run_provision(), name="maa-provision")

    def _reset_progress(self) -> None:
        """清掉"本轮引导"的进度事实（取消 / 销毁 / 真终态三个出口共用的唯一清空点）。

        为什么要收成一个方法：`_progress` 与 `_progress_phase` 是同一个事实的两半，
        任何一处只清一个，都会留下"有阶段没数字"或"有数字没阶段"的自相矛盾快照
        —— 而 status 是用户第一个会看的地方。
        """
        self._progress = None
        self._progress_phase = None

    async def _run_provision(self) -> None:
        """**后台任务本体**。顺序：下载 → 校验 → 解压 → 写标记 → 原子换入 → 回写状态。

        清理只有一个 ``finally`` 出口（成功路径也要删 ``.part``：残留的 ``.part``
        会让下一次以为"有进度可续"）。失败/取消一律落 ``ABSENT``，原因记 ``last_error``。
        """
        release = self._release
        if release is None:  # bootstrap 已挡，防御性返回
            self._set_state(EngineState.ABSENT)
            return

        archive = self._archive_path()
        staging: Path | None = None
        try:
            archive.parent.mkdir(parents=True, exist_ok=True)
            await self._fetch(release, archive)

            self._apply_progress(55, phase="verify")
            self._set_state(EngineState.VERIFIED)
            await self.verify_archive(archive, expected_sha256=release.sha256)

            self._apply_progress(60, phase="unpack")
            self._engine_root.parent.mkdir(parents=True, exist_ok=True)
            staging = self._staging_path()
            await self.unpack(archive, target_dir=staging, release=release)
            # safe_extract 只往 target_dir 里写（且要求它事先不存在），产物根即 staging。
            dest = staging
            self._write_marker(
                dest, source="download", version=release.version, sha256=release.sha256
            )

            self._apply_progress(90, phase="commit")
            # daemon 线程而不是 ``to_thread``：整棵目录树的原子换入可能因杀软/索引器
            # 卡住几十秒，落在默认执行器上会让 ``asyncio.run()`` 收尾 join 住它（见
            # ``_spawn_daemon_call`` 的实测记录）。
            await asyncio.wrap_future(
                _spawn_daemon_call(self._commit, dest, thread_name="maa-commit")
            )
            staging = None  # 已被整体换入 engine_root
            self._set_state(EngineState.UNPACKED)
            self._apply_progress(100, phase="finalize")
            # 后台把最后一段也走完（UNPACKED → LOADED）：否则用户要等下一次 bootstrap
            # 才拿到可用引擎，而"下载完成"在他的视角里就等于"能用了"。
            await self._load_engine()
        except asyncio.CancelledError:
            self._last_error = EngineDownloadFailed(
                url=release.url,
                target=archive,
                kind=DownloadFailure.CANCELLED,
                detail="cancelled by host/user",
            )
            # 取消可能落在**解压阶段**（此时 state=VERIFIED，engine_root 还不存在）。
            # 只降级 DOWNLOADING 会留下 "verified + cancelled" 的自相矛盾快照，
            # 窗口内 ensure_ready() 会按 VERIFIED 报 engine_unpacked，而磁盘上什么都没有。
            #
            # 两个例外（都属于"这次取消是重启的一部分"）：
            #   * `_suppress_terminal_on_cancel`：调用方明确说"别落终态"；
            #   * `_download_task` 已指向**新任务**：迟到的取消不能把新任务的进度抹掉。
            if (
                not self._suppress_terminal_on_cancel
                and self._download_task is None
                and self._state in (EngineState.DOWNLOADING, EngineState.VERIFIED)
            ):
                self._set_state(EngineState.ABSENT)
            raise
        except EngineError as exc:
            self._last_error = exc
            if isinstance(exc, EngineHashMismatch):
                # 坏包必须删：留着它，下次会直接复用（P16 的最关键一条）。
                with contextlib.suppress(OSError):
                    archive.unlink(missing_ok=True)
            if self._state in (EngineState.DOWNLOADING, EngineState.VERIFIED):
                self._set_state(EngineState.ABSENT)
        except BaseException as exc:  # noqa: BLE001 - 后台任务不许把异常留给 "never retrieved"
            self._last_error = EngineDownloadFailed(
                url=release.url,
                target=archive,
                kind=DownloadFailure.WRITE_ERROR,
                detail=f"{type(exc).__name__}: {exc}",
            )
            if self._state in (EngineState.DOWNLOADING, EngineState.VERIFIED):
                self._set_state(EngineState.ABSENT)
        finally:
            # ⑦：**只在三态之外**清进度。成功路径结束时状态已经是 `UNPACKED`（装载还在飞）
            # 或 `LOADED`（装载已落地）—— 前者若把 100 抹成 None，用户侧就是"100% 之后
            # 进度凭空消失"，与"下载完跳空"是同一类观感问题。真正的清空点是
            # `_reset_progress()`（取消 / 销毁）与 `_start_download()`（新一轮归零）。
            if self._state not in _PROVISIONING_STATES:
                self._reset_progress()
            # 新旧 provision 不许互踩：`cancel_download` 现在**不等**旧任务收尾
            # （只给 grace 窗口），所以 `bootstrap(force=True)` 起的新任务可能已经写出
            # 新的 `.part` —— 旧任务的 finally 若照删，就会把新半包清掉，第二次下载
            # 永远完不成。判据是"字段还指着我"：被换掉就跳过删除，清理交给新任务。
            try:
                current = asyncio.current_task()
            except RuntimeError:
                # 循环已经关了（宿主收尾时取消任务会走到这里）。此时**不能**假定
                # "没有更新的任务"：新循环里可能已经起了新下载并写出 `.part`，
                # 无条件清理会把新半包删掉。跳过删除，留给下一次 bootstrap 的
                # 前置清理（`atomic_download` 开跑前会删陈旧 `.part`）。
                current = None
            if current is None:
                logger.debug(
                    "event loop already closed while finalizing provision; "
                    "deferring partial cleanup to the next bootstrap"
                )
            elif self._download_task is None or self._download_task is current:
                self._cleanup_partials(archive, staging)
            else:
                logger.debug(
                    "a newer provision task superseded this one; skipping partial cleanup"
                )

    async def verify_archive(self, archive: Path, *, expected_sha256: str) -> None:
        """校验归档哈希。

        ``provision.verify_sha256`` **自己抛** ``EngineHashMismatch``（返回实际 hex 只
        是给审计日志/异常上下文用的）；本方法不要重新判一次"对不对"——``bool`` 语义
        在 provision 侧已经作废，再包一层就会变成两份不一致的处置。这里只负责把它
        搬到 daemon 线程（295 MB 的流式读盘不能占事件循环，也不能占宿主的默认执行器：
        那个池会被 ``asyncio.run()`` 收尾 join，见 ``_spawn_daemon_call``）。

        Raises:
            EngineHashMismatch: ``archive`` 不可读、期望值不合法或内容不符
        """
        # ``version`` 按关键字传（位置参数漏传过一次，下游 signature 变更时尤其危险）。
        await asyncio.wrap_future(
            _spawn_daemon_call(
                verify_sha256,
                archive,
                expected_sha256,
                version=self._release.version if self._release is not None else "",
                thread_name="maa-verify",
            )
        )

    async def unpack(
        self,
        archive: Path,
        *,
        target_dir: Path,
        release: ReleaseSpec | None = None,
    ) -> ExtractResult:
        """安全解压并校验布局。

        放行规则与攻击面在 ``provision.safe_extract``（那里是唯一实现点）；本方法只做
        "解完之后必须是可加载的树"这一条运行时检查。

        Args:
            archive: 已通过哈希校验的 zip。
            target_dir: **必须不存在**的落盘目录（``safe_extract`` 用
                ``mkdir(exist_ok=False)`` 原子占位，绝不与已有目录合并）。
            release: 清单条目。传给 ``safe_extract`` 只影响 0 命中时的**诊断字段**
                （用版本 pin 的 ``core_hint`` 而不是通用默认名）；安全行为不随之变化。
                省略时**落到 ``self._release``**（生产路径 ``_run_provision`` 也显式传，
                两条路都指向同一个 ``ReleaseSpec``）。

        Returns:
            ``ExtractResult``；``core_lib`` 已 resolve。注入式 extractor 只返回
            ``Path`` 时，这里补成 :class:`_ExtractView`（字段名与之一致）。

        Raises:
            EngineUnpackFailed / EngineLayoutInvalid
        """
        # 默认落到本 runtime 的清单条目（不再把 None 传下去）：
        # ``safe_extract`` 现在**要求** release 非空 —— 它要靠 release 做版本/尺寸比对，
        # 传 None 会让那道比对静默退化成"没有比对"（形同虚设）。
        effective_release = release if release is not None else self._release
        if effective_release is None:
            # 两条来源都空 → 没有任何版本可以比对。**不能**把 None 继续传给
            # ``safe_extract``：那里的不变量会直接拒绝（ReleaseSpec 是必需的），
            # 那属于"下游才发现"，这里提前用本层的语义说清楚缺什么。
            raise EngineNotReady(state=self._state.value, required=("engine_release",))
        extractor = self._ports.extractor
        if extractor is not None:
            # 解压是**两处**可能长达几十秒的阻塞（295 MB 展开 + 杀软扫描），所以两处
            # 都走 daemon 线程：宿主的默认执行器会被 ``asyncio.run()`` 收尾 join。
            raw = await asyncio.wrap_future(
                _spawn_daemon_call(extractor, archive, target_dir, thread_name="maa-unpack")
            )
        else:
            # 显式按关键字传 release：位置参数漏传过一次（下游 signature 变更时尤其危险），
            # 写成关键字后少一个参数就是 TypeError 而不是"悄悄用默认值"。
            raw = await asyncio.wrap_future(
                _spawn_daemon_call(
                    safe_extract,
                    archive,
                    target_dir,
                    release=effective_release,
                    thread_name="maa-unpack",
                )
            )

        result = raw if hasattr(raw, "core_lib") else _ExtractView(
            Path(raw), self._locate_core_library(Path(raw))
        )
        # 两个分支的产物根目录**都是** target_dir（safe_extract 只会写在它下面，
        # _ExtractView 也是拿 target_dir 构造的）——不去猜 result 上的路径字段。
        dest = target_dir
        core_lib = getattr(result, "core_lib", None)
        missing: list[str] = []
        if core_lib is None or not Path(core_lib).is_file():
            missing.append("library")
        if not (dest / "resource").is_dir():
            missing.append("resource")
        if missing:
            raise EngineLayoutInvalid(root=dest, missing=tuple(missing), found=())
        return result  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # 阶段 4：装载（同步，调用方负责丢到线程）
    # ------------------------------------------------------------------
    def load_library(self, *, library_path: Path | None = None) -> MaaCoreWrapper:
        """dlopen + 绑签名。幂等（已加载则直接返回）。

        必须把 ``library_path.parent`` 作为 ``dll_directory`` 传给 ``wrapper.load()``：
        Windows 上 ``add_dll_directory`` 决定同目录依赖能否被解析。

        Raises:
            EngineLoadFailed: 缺文件（``oserror``）/ 缺符号（``symbol``）/ 签名不符（``TypeError``）
        """
        if self._wrapper is not None:
            return self._wrapper

        layout = self.layout
        path = Path(library_path) if library_path is not None else layout.library_path
        if path is None:
            raise EngineLayoutInvalid(
                root=self._engine_root,
                missing=("library",),
                found=tuple(str(item) for item in layout.compiled_libraries()),
            )

        wrapper = self._wrapper_factory(
            library_path=path,
            max_image_buffer_bytes=self._max_image_buffer_bytes,
            max_buffer_grow=self._max_buffer_grow,
        )
        try:
            wrapper.load(dll_directory=path.parent)
        except OSError as exc:
            raise EngineLoadFailed(
                library_path=path, symbol=None, reason="dlopen failed", oserror=str(exc)
            ) from exc
        except AttributeError as exc:
            raise EngineLoadFailed(
                library_path=path, symbol=_symbol_from(exc), reason="missing symbol"
            ) from exc
        except TypeError as exc:
            raise EngineLoadFailed(
                library_path=path, symbol=_symbol_from(exc), reason="signature mismatch"
            ) from exc

        # 回调必须在 create_instance() 之前设置；此刻 adapter 还不存在，
        # 所以先挂一个转发器，等实例建好再接上真正的 adapter。
        wrapper.set_callback(self._on_raw_event)
        self._wrapper = wrapper
        return wrapper

    def _on_raw_event(self, msg: int, details_json: str | None, custom_arg: int | None) -> None:
        adapter = self._adapter
        if adapter is not None:
            adapter._on_thread_event(msg, details_json, custom_arg)

    def load_resource(self, *, parent_dir: Path) -> None:
        """``AsstSetUserDir`` + ``AsstLoadResource``。

        先做**存在性预检**（给 ``ResourceMissing`` 列出 searched），再调 C；
        C 返回 False 抛 ``ResourceLoadRejected``（带 ``load_ok`` / ``user_dir_ok``）。

        Raises:
            ResourceMissing, ResourceLoadRejected, EngineLoadFailed
        """
        wrapper = self._require_wrapper()
        layout = self.layout
        if not Path(parent_dir).is_dir():
            raise ResourceMissing(expected_dir=Path(parent_dir), searched=layout.searched)

        self._user_dir.mkdir(parents=True, exist_ok=True)
        user_dir_ok = True
        try:
            wrapper.set_user_dir(layout.user_dir)
        except MaaCallError:
            user_dir_ok = False
            logger.debug("AsstSetUserDir rejected; continuing", exc_info=True)

        try:
            wrapper.load_resource(Path(parent_dir))
        except MaaCallError as exc:
            raise ResourceLoadRejected(
                resource_parent=Path(parent_dir),
                load_ok=False,
                user_dir_ok=user_dir_ok,
                user_dir=layout.user_dir,
            ) from exc
        self._resource_loaded = True

    def create_instance(self) -> AsstHandle:
        """``AsstCreateEx``。返回 0 抛 ``InstanceCreateFailed``。

        ``[FACT]`` 它只在 ``!inited()``（资源未加载成功）时返回 ``nullptr``，
        所以异常的 ``resource_loaded`` 字段把因果写死，别去猜"MaaCore 内部炸了"。
        """
        wrapper = self._require_wrapper()
        handle = wrapper.create_instance()
        if not handle:
            raise InstanceCreateFailed(
                resource_loaded=self._resource_loaded,
                library_path=self.layout.library_path,
            )
        # 官方 GUI 的下一步就是设实例选项（``AsstProxy.cs``：Create → SetInstanceOption
        # → Connect）。**必须在 Connect 之前**：TouchMode 是连接/截图时才被 controller
        # 读走的，连完再设等于这一会话白设。
        self._apply_instance_options(handle)
        adapter = MaaAdapter(
            wrapper=wrapper,
            handle=handle,
            connect_timeout=self._connect_timeout,
            capture_timeout=self._capture_timeout,
            resolution_grace=self._resolution_grace,
        )
        self._handle = handle
        self._adapter = adapter
        self._set_state(EngineState.LOADED)
        return handle

    def _apply_instance_options(self, handle: AsstHandle) -> dict[str, str]:
        """逐项设实例选项，返回**被接受**的那些。失败的记进诊断，不阻断装载。

        为什么不因为设不上就抛错：这些是"体验调节项"，不是"能不能跑"的前提。
        真正的后果是截图变慢或触摸退化，那属于降级，不是装载失败 ——
        而把一个可用的引擎因为"某项开关不被这个版本支持"判死，才是真正的坏决定。

        也不逐项``raise``：C 侧对"句柄空 / key 越界 / value 不被接受"统一返回 0，
        没有任何区分手段，编造原因就等于撒谎。这里只如实记"哪项没设上"。
        """
        wrapper = self._require_wrapper()
        applied: dict[str, str] = {}
        rejected: dict[str, str] = {}
        for name, value in self._instance_options.items():
            key = INSTANCE_OPTION_KEYS[name]
            try:
                ok = wrapper.set_instance_option(handle, key, value)
            except MaaCallError:
                logger.debug("set_instance_option(%s=%s) raised", name, value, exc_info=True)
                ok = False
            except Exception:  # noqa: BLE001 - 选项是体验项，任何异常都降级为"没设上"
                logger.debug("set_instance_option(%s=%s) failed", name, value, exc_info=True)
                ok = False
            if ok:
                applied[name] = value
            else:
                rejected[name] = value
                logger.debug("instance option not applied: %s=%s", name, value)
        self._applied_options = applied
        self._rejected_options = rejected
        return applied

    def _ensure_load_flight(self) -> Future[None]:
        """取"当前这次装载"的**单飞**句柄：有活着的就复用，没有才起一条。

        为什么必须单飞（⑩ M2）：``_load_engine()`` 可能在同一进程里被调两次 ——
        ``repair`` 走 ``bootstrap(force=True)`` 时，上一条 ``maa-load`` 线程常常只是
        "慢"而不是"死了"（``wait_for`` 超时只放弃等待，线程照旧跑完）。没有单飞时两条
        线程会各自 ``create_instance()``：后完成者覆盖 ``_handle``/``_adapter``，先那个
        实例**永远不会 AsstDestroy** —— C 侧三条线程留在进程里（退出时是已知崩溃窗口），
        而且两条线程会并发调 ``AsstLoadResource``（MaaCore 不保证线程安全）。

        **状态机零参与**：这里只记"有没有一条在飞"，不推任何状态。状态的唯一写入点仍是
        ``_load_chain``（成功 → LOADED）与 ``_publish_load_failure``（失败 → FAILED）。

        **已知边界**：``purge()`` 期间还没结束的装载不会被取消（Python 杀不了线程），
        它仍是唯一在飞的 flight。之后若它失败，会落一次 ``FAILED``，用户点一次修复即可
        重试 —— 这比"并发建第二个实例"安全得多，所以这里刻意**不**在 ``destroy()``
        里把 ``_load_flight`` 置空。

        **类型必须是 ``concurrent.futures.Future``**（不是 ``asyncio.wrap_future`` 的结果）：
        宿主有三代一次性循环（startup / 命令循环 / shutdown，L06 跑三次 ``asyncio.run()``），
        把 asyncio Future 存进字段、再被第二个循环 await 就是
        ``RuntimeError: Future attached to a different loop``。正确形态是每个 waiter
        **各自**在自己的循环上 ``wrap_future`` 同一个 concurrent Future。

        判据只有"未完成"：``done()`` 为真（**包括被 cancelled**）就视同"没有 flight"，
        下一次调用直接重开一条 —— 否则会去 await 一个已取消的 future，
        ``await`` 抛的 ``CancelledError`` 是 ``BaseException``，``_load_engine`` 的
        ``except EngineError/Exception`` 全接不住。
        """
        with self._load_lock:
            flight = self._load_flight
            if flight is not None and not flight.done():
                return flight
            flight = _spawn_daemon_call(self._load_chain, thread_name="maa-load")
            self._load_flight = flight
            self._load_inflight = True
            flight.add_done_callback(self._on_load_flight_done)
            return flight

    def _on_load_flight_done(self, flight: Future[None]) -> None:
        """**跑在完成它的那条线程上**：只清登记、关掉"在飞"标记。

        这里刻意不碰事件循环、不 ``_set_state``、不 ``await`` 任何东西：完成回调可能
        在宿主已经收尾之后才执行（daemon 线程），碰 loop 就会变成
        ``RuntimeError: Event loop is closed``。状态的公布由 ``_load_chain`` 自己负责。
        """
        with self._load_lock:
            if self._load_flight is flight:
                self._load_flight = None
                self._load_inflight = False

    async def _load_engine(self) -> None:
        """``UNPACKED → LOADED`` 的三步，整体带超时。**边界捕获，不改异常类型。**

        跑在 daemon 线程而不是宿主的默认执行器：``dlopen`` + ``AsstLoadResource`` 是
        秒级阻塞，落在默认执行器上会被 ``asyncio.run()`` 收尾 join（见
        ``_spawn_daemon_call``）。

        超时语义（⑩ M3）：``wait_for`` 只放弃**等待**，线程跑完即弃（Python 杀不了线程），
        所以"超时"不等于"装载失败"，分两种走：
          * 线程**仍在跑** → 不判死，状态保持 ``UNPACKED``，只记 ``last_error`` + warning，
            ``status_snapshot()['load_inflight']`` 为 True。它随后成功会自己把状态推到
            ``LOADED``（``create_instance()`` 里那一句），失败由 ``_load_chain`` 公布成
            ``FAILED``。旧实现在这里直接落 ``FAILED``，于是"引擎其实装好了"被报成
            "装不起来、要人介入"。
          * 线程**已经结束**（超时与完成撞在同一刻）→ 真因已由 ``_load_chain`` 公布，
            这里只补一次 ``FAILED`` 落态（与旧行为一致），**不覆盖** ``last_error``。
          * 线程**已经公布过结论、但 flight 还没被置 done**（N2）→ 同上：不写占位。
            这一段不能用"先查 ``flight.done()`` 再写占位"两步来做 —— 见 :attr:`_load_published_flight`。

        **"晚到的成功"怎么收尾（A1898 ⑩）**：这条线程成功时 ``_load_chain`` 会调
        :meth:`_publish_load_success` 把上面那条占位 ``last_error`` 清掉，并把状态推到
        ``LOADED``。但**连接**不会自己发生 —— address 的权威在 ``__init__``，runtime 不
        自己发 Connect。调用方（``__init__`` 的驱动协程）醒来接手的信号是
        :meth:`wait_load_settled` / :attr:`load_inflight`；没有这一步，用户会停在
        ``unpacked`` 直到手动点一次修复。
        """
        flight = self._ensure_load_flight()
        try:
            # **必须 shield**：`wrap_future` 在 asyncio 侧挂了 `_call_check_cancel`，
            # 取消包装器会 `source.cancel()` 打到**共享的** concurrent future 上，而
            # `_spawn_daemon_call` 的 runner 第一句是 `set_running_or_notify_cancel()`
            # —— 「waiter 超时那一刻 flight 还是 PENDING」这个窄窗口里，装载会被**静默
            # 取消**（连 last_error 都没有，比超时更糟）。`[FACT]` 实测：
            #   不加 shield → flight.cancelled()=True，runner 记 'skipped(before-start)'；
            #   加 shield   → flight 存活并跑完。
            # shield 只保护**内层**，`wait_for` 的墙钟语义不变（照样到点抛 TimeoutError）。
            #
            # `_retire_wrapped_future`：超时之后这个包装 future 就没人 await 了，
            # `maa-load` 线程晚到失败时它会被 `set_exception` 后丢弃 —— 那是一条
            # `Future exception was never retrieved`（A1898：真机上每次"超时 + 晚到失败"
            # 都刷一条 traceback）。挂上回收路径只吃掉这条噪声，异常传播与状态公布不变。
            await asyncio.wait_for(
                asyncio.shield(_retire_wrapped_future(asyncio.wrap_future(flight))),
                timeout=self._load_timeout,
            )
        except asyncio.CancelledError:
            # 谁能真的取消这份 flight：只有外部误用（我们的代码不发 cancel）。
            # 区分"自己被取消（关停，必须往上抛）"与"flight 被别人取消了"：后者当成
            # 一次装载失败公布，否则状态会永远停在 unpacked 且没有任何原因。
            if flight.cancelled():
                self._publish_load_failure(
                    EngineLoadFailed(
                        library_path=self.layout.library_path,
                        symbol=None,
                        reason="load flight was cancelled before it could finish",
                    )
                )
                return
            raise
        except asyncio.TimeoutError:
            # 「我等到了超时」是**事实**，不论下面走哪个分支都要留痕（粘性的，
            # 只在新一轮引导时由 `_start_download` 归零）。旧实现只在"仍在飞"那一条
            # 分支里置它，另外两条（flight 恰好完成 / 线程已公布结论）明明是同一件事
            # 却没留痕 —— 那两条恰恰是"事后想查'为什么慢了'时最需要痕迹"的路径。
            #
            # ⚠️ A1920 定案：**有意扩到三条分支**，不是回归。判据是 docstring 那句
            # "本进程曾经等到装载超时" —— 到点了就是到点了，与线程当时在干什么无关。
            # 改回去之前先想清楚：这三条里只有第一条落占位，"有占位"与"留过痕"本来就是
            # 两件事（`load_inflight` 那一位承担"现在还在装吗"）。
            self._load_wait_timed_out = True
            placeholder = EngineLoadFailed(
                library_path=self.layout.library_path,
                symbol=None,
                reason=f"load still running after {self._load_timeout}s",
            )
            outcome = self._claim_stall_placeholder(flight, placeholder)
            if outcome == _STALL_PUBLISHED:
                # 线程已经给出了**结论**（真因/真成功），它自己会（或已经）落态；
                # 这里写占位就是拿"我等到超时了"去尾随一个已知的真结果 —— 而且那条
                # 占位**永远不会**被清（清它的 `_publish_load_success` 已经跑过了）。
                logger.debug(
                    "load chain published its own outcome while we timed out; "
                    "not installing the stall placeholder"
                )
                return
            if outcome == _STALL_SETTLED:
                # 超时与完成撞在同一刻，且不是经由 publish（例如 flight 被外部取消）：
                # 真因已由 `_load_chain` 公布过，这里只补一次落态，**不覆盖** last_error。
                if self._state is EngineState.UNPACKED:
                    self._set_state(EngineState.FAILED)
                return
            logger.warning(
                "load chain still running after %.1fs; not marking FAILED — the daemon "
                "thread keeps going and publishes LOADED/FAILED itself (load_inflight=True)",
                self._load_timeout,
            )
        except EngineError as exc:
            self._last_error = exc
            if self._state is not EngineState.FAILED:
                self._set_state(EngineState.FAILED)
        except Exception as exc:  # noqa: BLE001 - 边界：装载期的非 EngineError 一律归因到装载
            self._last_error = EngineLoadFailed(
                library_path=self.layout.library_path,
                symbol=None,
                reason="unexpected error while loading",
                oserror=f"{type(exc).__name__}: {exc}",
            )
            self._set_state(EngineState.FAILED)

    def _claim_stall_placeholder(
        self, flight: Future[None], placeholder: EngineError
    ) -> str:
        """装载等超时的占位能不能写下去：判据与写入在**同一把** ``_load_lock`` 里（⑩ N2）。

        为什么需要一把锁而不是"写完占位后再复核一次状态"：复核只能把窗口**缩小**，
        它不是原子性的 —— 线程依旧可以在"复核"和"再次写入"之间公布成功。锁是唯一能
        把"判"和"写"合并成一个不可分割步骤的东西，而这里恰好只需要临界区内的两次赋值
        （没有 ``await``、没有 I/O、没有 C 调用），代价接近零。

        Returns:
          * :data:`_STALL_INSTALLED` —— 线程还没给出结论，占位已写入（并在
            ``_load_stall_error`` 里留下**身份**，供 ``_publish_load_success`` 事后按身份清）；
          * :data:`_STALL_PUBLISHED` —— 这份 flight 已经公布过结论（成功或失败）。
            公布发生在 flight 被置 done **之前**，所以这个判据**必须**用 flight 身份，
            不能用 ``flight.done()``：那就是 N2 那条微秒级窗口的形状；
          * :data:`_STALL_SETTLED` —— flight 已 done 但没经由 publish（例如被外部取消），
            真因由 ``_load_chain`` 公布，调用方只需补一次落态。

        **锁序**：本方法只持 ``_load_lock``，临界区内不调用任何会取别的锁的东西
        （不 ``_set_state``、不 ``_emit``、不碰 provision 的文件锁 ``_exclusive_lock``）；
        反方向也没有 —— ``_ensure_load_flight`` / ``_on_load_flight_done`` 同样只取这把锁。
        因此不会与下载侧的 ``_exclusive_lock`` 形成嵌套死锁。
        """
        with self._load_lock:
            if self._load_published_flight is flight:
                return _STALL_PUBLISHED
            if flight.done():
                return _STALL_SETTLED
            self._last_error = placeholder
            # 把这条 error 的**身份**记下来（⑩ 的接手面）：线程随后成功时，只有它允许
            # 被 `_publish_load_success` 清掉 —— 换成 bool 会连带清掉别处的错误。
            self._load_stall_error = placeholder
            return _STALL_INSTALLED

    def _clear_stale_provision_error(self) -> None:
        """进 ``LOADED`` 时清掉**上一轮准备阶段**留下的错误（按错误码家族判，不按状态判）。

        为什么需要第二个清空点（第一个是 ``_start_download`` 的无条件清）：进 ``LOADED``
        的路不只"下载链走完"这一条 —— 用户手动把解压结果放进 ``data_path("maa")``、
        ``bootstrap`` 发现三件套齐全就直接装载，**根本没经过** ``_start_download``。
        上一轮失败的痕迹（``download_failed`` / ``hash_mismatch`` / ``unpack_failed`` /
        ``layout_invalid`` / ``load_failed``）会原封不动留下，于是快照变成
        "``state=loaded`` + 一条下载故障"，``handle_status`` 播"最近一次故障码是…"，
        用户跑去修一个早就被新引擎取代掉的问题。

        为什么按**家族**判（``exc.code in PROVISION_CODES``）而不是"进 LOADED 就清"：
        复审要求里有反面守卫 —— ``_sink_to_loaded()`` 会带着一条 **``AdbDisconnected``**
        落到 ``LOADED``（掉线就是 READY→LOADED）。那是**运行期**的真实故障，抹掉它等于
        "拿一个 bug 换另一个"（用户看到"已连接可用"的引擎，却查不到为什么截不了图）。
        ``PROVISION_CODES`` 恰好就是"准备/引导"这一族（errors.py 已经按**处置**给它分好
        了类），运行期码（adb / capture / guard）不在里面，家族判据天然把它们保住。

        为什么不按 ``phase`` 标记判：进度阶段（``download``/``verify``/…）在 ``LOADED``
        之前就被 ``_reset_progress()`` 清空了，用它判等于"永远判不出上一轮是什么错"；
        而错误码是**随异常一起活着**的，只有它能在事后回答"这条 error 属于哪一段"。
        少一个字段（phase 标记）就少一处"两处写入必须同步"的维护点。
        """
        error = self._last_error
        if error is None:
            return
        code = error.code
        if code is not None and code in PROVISION_CODES:
            self._last_error = None

    def _publish_load_failure(self, exc: EngineError) -> None:
        """把**线程里**发生的装载失败公布到状态机上（幂等）。

        **只在 ``state is UNPACKED`` 时落 FAILED**：``LOADED→FAILED`` 在迁移表里是合法的，
        正因为合法才更危险 —— 一条迟到的旧装载失败会把"已经能用的引擎"判死。``UNPACKED``
        则是这条链的出发状态，从它落 ``FAILED`` 是唯一诚实的下落。

        占位 error 在这里**作废**：真因已经来了，就不再允许"成功后清掉"那条路径去动它
        （时序上不该发生，但身份标记一旦留错就会在下一次成功时误清一条真实故障）。

        **"我这份 flight 公布过了"必须和现场的写入同一把锁**（⑩ N2）：`_load_engine` 的
        超时分支靠它判断"该不该再写占位"，两步之间若没有共同的临界区，就存在"线程公布
        成功 → 占位后写 → 永不清理"的顺序。
        """
        with self._load_lock:
            self._load_published_flight = self._load_flight
            self._load_stall_error = None
            self._last_error = exc
        # `_set_state` 放在锁外：它可能抛 `EngineNotReady`，而临界区里只做赋值 ——
        # 既不给锁引入"短暂持有 + 异常"的复杂度，也保证锁从不跨状态迁移。
        if self._state is EngineState.UNPACKED:
            self._set_state(EngineState.FAILED)

    def _publish_load_success(self) -> None:
        """装载**真的**成功了：把"我等到超时了"那条**占位** error 清掉（⑩ 的另一半）。

        复审原话："超时后 `last_error` 还留着 'load still running'"。不清的后果是
        ``state=loaded`` 的快照里长期挂着 ``engine.load_failed reason='load still running
        after 60s'`` —— 用户看到"引擎装好了"的同时看到一条故障码，会去点修复/重下，
        而引擎此刻**是可用的**（`ensure_ready()` 会按 loaded 报"要连接"，不会拦他）。

        为什么按**身份**清而不是按状态清：`LOADED` 这个状态还有别的入口（例如
        `_sink_to_loaded()` 会带着一条 `AdbDisconnected` 落到这里），而
        `_clear_stale_provision_error()` 只清**准备阶段家族**的码；一条运行期连接故障
        在家族之外，靠家族判据就保住了。身份判据仍必须留着：幂等快路走完时状态**已经**
        是 `LOADED`，`_set_state` 会提前返回、不走家族的清 —— 那条占位只能靠这里收掉。

        清完之后占位就不再指任何东西：下一次超时会写一条**新的**，不会误清别人的。
        """
        with self._load_lock:
            self._load_published_flight = self._load_flight
            placeholder, self._load_stall_error = self._load_stall_error, None
            if placeholder is not None and self._last_error is placeholder:
                self._last_error = None

    def _load_chain(self) -> None:
        """**跑在 ``maa-load`` 线程上**：装载三步 + 失败自我公布（⑩ M4）。

        为什么不能只靠 ``_load_engine`` 的 ``except``：超时之后没人再 await 这条 Future
        （``wait_for`` 已经放弃等待），异常会安静地躺在一个没人读的 Future 里 —— 症状是
        "状态永远停在 unpacked、last_error 还是那条超时"，真因（dlopen 缺依赖之类）永久
        丢失。所以公布点放在线程内，并且 ``raise`` 照旧往上抛（``_load_engine`` 仍在等
        的情况下两条路都会走，结果相同且幂等）。
        """
        try:
            self._load_chain_inner()
        except EngineError as exc:
            self._publish_load_failure(exc)
            raise
        except Exception as exc:  # noqa: BLE001 - 线程里不许有未捕获异常
            self._publish_load_failure(
                EngineLoadFailed(
                    library_path=self.layout.library_path,
                    symbol=None,
                    reason="unexpected error while loading",
                    oserror=f"{type(exc).__name__}: {exc}",
                )
            )
            raise
        else:
            # 成功出口（⑩）：状态已由 `_load_chain_inner`（`create_instance()` 或它的
            # 幂等快路）推到 `LOADED`，这里只负责把"我等到超时了"那条占位 error 收掉。
            # 放在**线程内**而不是 `_load_engine` 的返回路径：超时那一趟早已没人等，
            # 唯一的公布者就是这条线程（与 `_publish_load_failure` 对称）。
            self._publish_load_success()

    def _load_chain_inner(self) -> None:
        if self._wrapper is not None and self._handle:
            self._set_state(EngineState.LOADED)
            return
        self.load_library()
        layout = self.layout
        parent = layout.resource_parent
        if parent is None:
            raise ResourceMissing(
                expected_dir=self._engine_root / "resource", searched=layout.searched
            )
        if not self._resource_loaded:
            self.load_resource(parent_dir=parent)
        if not self._handle:
            self.create_instance()

    # ------------------------------------------------------------------
    # 阶段 5：连接
    # ------------------------------------------------------------------
    async def connect(
        self,
        *,
        address: str,
        adb_path: str = "",
        config: str = "General",
        extras: Mapping[str, str] | None = None,
        force: bool = False,
    ) -> DeviceProfile:
        """连接设备。成功 ``LOADED/READY → READY``；失败**留在 LOADED**（可重试）。

        Args:
            address: ``host:port``。空串直接 ``AdbAddressMissing``（adapter 判）。
            adb_path: adb 可执行文件路径；空串表示"用 MAA 自带的推断"。
            config: **连接配置名**，原样传给 ``AsstAsyncConnect`` 的第 4 个参数。
                官方的取值是 ``General`` / ``MuMuEmulator12`` / ``LDPlayer`` /
                ``BlueStacks`` / ``Nox`` / ``MEmu`` / ``Waydroid`` 等 ——
                不同模拟器要走的连接参数完全不同，写死 ``General`` 会让
                MuMu12 这类必须走 extras 的模拟器"能连但截图慢/不稳"。
            extras: 某个 config 需要的额外参数（如 ``{"path": "...\\MuMuPlayer-12.0"}``）。
                非空时先 ``AsstSetConnectionExtras(config, json)`` 再连 ——
                **顺序不能反**：C 侧是在 ``connect`` 里读这张表的，连完再设等于没设。
            force: **只影响"是否复用已有会话"，不影响任何校验**（见下）。``True`` 时
                跳过幂等短路、无条件真重连（仍走互斥锁、仍由 adapter 重置会话）。
                用于"用户显式点了重连"这种场景：设备可能"假活"（``READY`` 但截图一直
                超时、没有 ``Disconnect`` 事件），这时短路会让按钮看起来没反应。

        ``config`` / ``extras`` 必须是**调用方传进来的**，不能在这里根据
        address 猜模拟器：端口 16384 既可能是 MuMu 也可能是别人转发的，
        猜错比不猜更糟（会静默走错连接路径，表现成"偶发截图失败"）。

        **幂等**：已经在 ``READY``、且这次请求的四个参数与上次成功连接**完全一致**时，
        直接返回缓存下来的 :class:`DeviceProfile`，不发任何 C 调用、不重置会话
        （细节与理由见 :meth:`_connect_serialized`）。参数变了 = 用户要换设备，正常重连。
        ``force=True`` 是唯一"明知参数没变也要重连"的入口 —— 它**不放松**任何前置校验：
        状态不对照样 ``EngineNotReady``、地址为空照样 ``AdbAddressMissing``、并发照样排队。

        Raises:
            AdbAddressMissing, AdbConnectTimeout, AdbDisconnected, EngineNotReady
        """
        # 互斥：并发 Connect 会让后一个的 ``_reset_session()`` 把前一个正在等的
        # 分辨率/uuid 清空（状态被冲掉，然后两个一起超时）。
        async with self._connect_lock:
            return await self._connect_serialized(
                address=address,
                adb_path=adb_path,
                config=config,
                extras=extras,
                force=force,
            )

    async def connect_forced(
        self,
        *,
        address: str,
        adb_path: str = "",
        config: str = "General",
        extras: Mapping[str, str] | None = None,
    ) -> DeviceProfile:
        """``connect(..., force=True)`` 的**可选**入口，供上层"显式重连"用。

        为什么要多一个方法而不是把 ``force`` 塞进 ``RuntimePort.connect``：
        业务层的窄接口（``companion/service.py::RuntimePort``）故意只有
        ``address`` / ``adb_path``（+ 两个可选连接参数），给它加形参会让每一个只实现
        窄接口的端口实现（含用例替身）收到不认识的 keyword，把"用户没配"变成
        ``TypeError``。所以可选能力走**能力探测**（``getattr(port, "connect_forced", None)``，
        与 ``handle_engine_repair`` 探测 ``purge`` 同一套写法）：有就强制重连，没有就退回
        普通 ``connect()``（老实现/替身的行为不变）。
        """
        return await self.connect(
            address=address, adb_path=adb_path, config=config, extras=extras, force=True
        )

    async def _connect_serialized(
        self,
        *,
        address: str,
        adb_path: str,
        config: str,
        extras: Mapping[str, str] | None,
        force: bool,
    ) -> DeviceProfile:
        # 状态检查在锁**内部**：排队期间状态可能已经变了（比如被另一个 Connect
        # 推到了 READY），此时应当按最新状态判，而不是拿进锁前的旧快照。
        if self._state not in (EngineState.LOADED, EngineState.READY):
            raise EngineNotReady(
                state=self._state.value,
                required=("connection",),
                progress=self.download_progress,
            )
        adapter = self._adapter
        if adapter is None:
            raise EngineNotReady(state=self._state.value, required=("adapter",))

        request = _connect_request(
            address=address, adb_path=adb_path, config=config, extras=extras
        )
        if force:
            # 用户显式要求重连：不做任何启发式判断，直接重建会话。
            logger.debug("forced connect: skipping session reuse (address=%s)", address)
        else:
            reused = self._reuse_session(request, adapter)
            if reused is not None:
                return reused

        self._address = address
        self._adb_path = adb_path
        self._connect_config = config

        # 每次**真连**都重置 extras 可观测状态：换了 address/config 之后不能还留着
        # 上一次的 dispatched=True（那等于告诉用户"这次也发出去了"，而这次根本没有）。
        # 短路路径（上面 _reuse_session 命中）不重置 —— 会话没变，上一次的事实仍然成立。
        self._extras_status = None
        if extras:
            self._dispatch_connection_extras(config, extras)

        try:
            profile = await adapter.connect(address=address, adb_path=adb_path, config=config)
        except (AdbDisconnected, CaptureTimeout) as exc:
            self._last_error = exc
            self._drop_session()
            if self._state is EngineState.READY:
                self._set_state(EngineState.LOADED)
            raise
        except EngineError as exc:
            self._last_error = exc
            self._drop_session()
            raise
        self._device = profile
        self._connected_params = request
        # **连上就要清掉上一次的故障**：`_last_error` 在全仓只有赋值、没有清空路径，
        # 于是"任何一次失败之后成功重连"都会留下 `state=ready + error_code=adb.connect_timeout`
        # 这种自相矛盾的快照（status_snapshot()['error'] 直接取它）。语义上 `last_error`
        # 是"**最近一次**失败"，恢复之后它就该是空的 —— 这也是"最近一次"的字面意思。
        # 清在这里（成功路径的唯一出口）而不是各处调用方，一条线收口。
        self._last_error = None
        self._set_state(EngineState.READY)
        return profile

    def _dispatch_connection_extras(self, config: str, extras: Mapping[str, str]) -> None:
        """下发 ``AsstSetConnectionExtras``，并把**发没发出去**记进 ``_extras_status``。

        为什么非记不可：``[FACT]`` C 侧 ``AsstSetConnectionExtras`` 返回 ``void``，
        JSON 解析失败也只是**静默 return** —— 也就是说"配了 extras 却没生效"这件事，
        C 永远不会告诉我们。上一版用 ``contextlib.suppress(Exception)`` 把 Python 侧
        的失败也一起吞了，结果用户配了 MuMu12 的安装目录而 extras 根本没发出去时，
        状态页一片正常，只能靠"截图有点慢"去猜。现在三态可分：

        * ``None``（字段不写）= 这次连接**没配** extras；
        * ``dispatched=True`` = 调用**发出去了**；
        * ``dispatched=False`` + ``error`` = Python 侧就失败了（符号缺失/库未加载/编码失败）。

        **``dispatched=True`` 只证明"调用发出去了"，不证明 C 侧解析成功** —— 这条必须
        写在字段旁边，否则下一个人会把它读成"extras 已生效"，而 C 侧没有任何回执。

        **只记键名，绝不记值**：值通常是 ``D:/Program Files/...`` 这种绝对路径，
        S08 的纪律对诊断字段同样适用（服务层出口还会再过一遍消毒）。
        """
        status: dict[str, Any] = {
            "keys": tuple(sorted(str(key) for key in extras)),
            "dispatched": False,
            "error": None,
        }
        self._extras_status = status
        try:
            self._require_wrapper().set_connection_extras(
                config, json.dumps(dict(extras), ensure_ascii=False)
            )
        except Exception as exc:  # noqa: BLE001 - 体验项：失败只降级 + 记录，不阻断连接
            # 截断是防呆：MaaCallError 的 detail 可能带 library_path（绝对路径），
            # 全量原文只进日志，进 snapshot 的这 160 字由服务层再消毒一遍。
            status["error"] = f"{type(exc).__name__}: {exc}"[:160]
            logger.warning(
                "connection extras NOT dispatched (config=%s, keys=%s): %s: %s",
                config,
                ",".join(status["keys"]),
                type(exc).__name__,
                exc,
            )
            return
        status["dispatched"] = True
        logger.debug(
            "connection extras dispatched (config=%s, keys=%s)", config, status["keys"]
        )

    def _extras_snapshot(self) -> dict[str, Any] | None:
        """``_extras_status`` 的只读快照（``None`` = 这次连接没配 extras）。"""
        status = self._extras_status
        if status is None:
            return None
        return {
            "keys": list(status["keys"]),
            "dispatched": bool(status["dispatched"]),
            "error": status["error"],
        }

    def _reuse_session(
        self,
        request: tuple[str, str, str, tuple[tuple[str, str], ...]],
        adapter: MaaAdapter,
    ) -> DeviceProfile | None:
        """``READY`` + 参数完全一致 → 返回已缓存的 profile（**幂等短路**），否则 ``None``。

        不改会怎样：``adapter.connect()`` 的第一件事是 ``_reset_session()``，它会把
        分辨率 / uuid / 链路状态全部清空。也就是说"再点一次重连"（或任何重试逻辑）
        都会把一个**已经建好、已经拿到分辨率**的会话拆掉重建；网络慢一点就表现为
        "本来好的，点了重连反而没分辨率了"。

        三条边界（每条都对应一个真实需求）：

        * **参数变了必须真重连**：address / adb_path / config / extras 任一项不同，
          都是用户显式要求换设备或换连接路径，短路等于无视他的修改；
        * **非 ``READY`` 不短路**：``LOADED`` 的意思是"还没连上"，此刻手里没有会话可复用；
        * **``DISCONNECTED`` 不许短路**：链路已经断了，缓存里的 profile 是**过期事实**，
          返回它等于把"掉线"报成"已连接"。这种情况必须真重连（``note_link_down()``
          会先把状态沉到 ``LOADED``，所以正常路径上根本走不到这里）。

        ``RECONNECTING`` 仍然短路：adapter 的 ``LinkState`` 文档明确写了"此时不要重发
        Connect" —— MAA 正在自己重连，我们再发一个只会和它打架。链路恢复后
        ``link_state`` 回到 ``CONNECTED``，runtime 的 ``READY`` 不需要任何动作。

        **"假活"场景由 ``force=True`` 兜底，不靠启发式**：设备可能 ``READY`` 但截图一直
        超时、且没有 ``Disconnect`` 事件（于是 ``link_state`` 仍是 ``CONNECTED``）。
        想在这里凭"上次失败过"或"最近一次截图很慢"之类的信号猜"该不该重连"，就要引入
        一堆阈值和时序假设，猜错的代价是**把好好的会话拆掉**。所以本方法只按**可验证的
        事实**短路（状态 + 四参数 + 链路四态）；"用户显式点了重连"这种意图由调用方用
        ``force`` 表达（见 :meth:`connect_forced`）。
        """
        if self._state is not EngineState.READY or self._device is None:
            return None
        if self._connected_params != request:
            return None
        if adapter.link_state is LinkState.DISCONNECTED:
            return None
        logger.debug(
            "connect reused existing session: address=%s config=%s link=%s",
            request[0],
            request[2],
            adapter.link_state.value,
        )
        return self._device

    def _drop_session(self) -> None:
        """会话不再可信：清掉"上次成功参数"与缓存的 profile。

        没有这一步，"连了一次失败"之后 ``status`` 里的 ``device`` 仍然是上一次的
        ``connected=True`` —— 状态机说 ``loaded``、设备区说"已连接"，用户只能猜。
        """
        self._connected_params = None
        self._device = None

    def mark_degraded(self, exc: EngineError) -> None:
        """``READY/LOADED → LOADED``，记录 ``last_error``。由 adapter 异常冒泡处调用。"""
        self._sink_to_loaded(exc)

    def note_link_down(self, reason: str = "") -> AdbDisconnected | None:
        """链路已断：``READY → LOADED`` 并记 ``AdbDisconnected``。不抛错、幂等。

        Args:
            reason: 链路事件带来的原因原文（``adapter.link_reason``）。空串时用一句
                中性描述 —— **不编造**具体原因（"adb refused" 这种话只能来自上游）。

        Returns:
            本次构造的异常（**没有下沉**时返回 ``None``，调用方据此判断"该不该失败"）。

        为什么由 runtime 自己收敛（而不是 adapter 断线时回调）：adapter 是「C 线程 →
        事件循环」的桥，让它反向持有 runtime 会把依赖变成环（adapter → runtime →
        adapter），销毁路径上尤其危险 —— C 线程仍可能在回调里打到已拆掉的 Python 对象。

        所以收敛只发生在 runtime **主动读快照**的地方（:meth:`health` /
        :meth:`status_snapshot` / :meth:`ensure_ready`），见 :meth:`_converge_link_state`。
        """
        if self._state is not EngineState.READY:
            return None
        exc = AdbDisconnected(
            address=self._address,
            why=reason or "link lost (MaaCore reported Disconnect without a reason)",
            adb_path=self._adb_path,
        )
        self._sink_to_loaded(exc)
        logger.info(
            "link down (address=%s, config=%s); state -> loaded", self._address, self._connect_config
        )
        return exc

    def _sink_to_loaded(self, exc: EngineError) -> None:
        """``READY``（或 ``LOADED``）→ ``LOADED`` + 记 ``last_error`` + 丢掉会话缓存。"""
        if self._state not in (EngineState.READY, EngineState.LOADED):
            return
        self._last_error = exc
        self._drop_session()
        if self._state is EngineState.READY:
            self._set_state(EngineState.LOADED)

    def _converge_link_state(self) -> AdbDisconnected | None:
        """惰性收敛：读 adapter 的链路快照，``DISCONNECTED`` 就把 ``READY`` 沉到 ``LOADED``。

        不改会怎样：断线之后 ``_state`` 仍然是 ``READY``，``health()`` / ``status`` 继续
        报"一切就绪"，用户看着"就绪"去点截图，然后等满 8 秒 ``capture_timeout``
        才拿到一句"截图卡住了"—— 而真正的原因（掉线）早就躺在 ``adapter.link_state`` 里。

        为什么"读的时候收敛"而不是"断线时回调"：见 :meth:`note_link_down`。这里额外说明
        **惰性**的代价与为什么可接受：断线到下一次读快照之间，``state`` 仍显示 ``READY``。
        这个窗口不会被误用 —— 任何真的要动设备的路径（``capture()``）第一件事就是
        ``ensure_ready()``，它自己也调本方法，所以"用之前一定已经收敛"。

        Returns:
            下沉时构造的 ``AdbDisconnected``；链路正常 / 已收敛 / 没有 adapter 时为 ``None``。
        """
        adapter = self._adapter
        if adapter is None or self._state is not EngineState.READY:
            return None
        if adapter.link_state is not LinkState.DISCONNECTED:
            return None
        return self.note_link_down(adapter.link_reason)

    # ------------------------------------------------------------------
    # 销毁
    # ------------------------------------------------------------------
    async def destroy(self) -> None:
        """``AsstStop`` → ``AsstDestroy`` → （确认销毁后）``close()``。**永不抛错、可重入。**

        三条 C 侧事实（`[FACT]` 已对 pin 住的 v6.22.0 源码逐条核对
        ``src/MaaCore/AsstCaller.cpp`` / ``Assistant.cpp`` / ``Assistant.h``）：

        ① ``AsstStop(h)`` → ``Assistant::stop(block = true)``：置 ``m_thread_idle``、
           取一次 ``m_mutex``、清 ``m_tasks_list``、清 status 缓存。**不 join 任何线程**，
           所以它今天**不会**长时间阻塞（量级是"抢一次未争用的 mutex + 清两个容器"，
           亚毫秒）。真正会长时间阻塞的只有 ``AsstDestroy``。
           → 把它挪进销毁线程的理由不是"它慢"，而是"销毁路径上不留同步 C 调用"：
             一个子线程、一份超时预算，顺手免疫"某天上游给 stop() 加上 join"。
        ② ``AsstDestroy(h)`` → ``delete h``：``~Assistant()`` 依次 join
           ``m_working_thread`` / ``m_call_thread`` / ``m_msg_thread``，**可能无限阻塞**
           （正在跑的 ``call_proc`` 要等 ADB 超时），且在**函数最后一句**才回调
           ``Destroyed`` —— 即"回调可能来自销毁线程自身"。
        ③ Stop 仍有真实价值：它清空待跑队列，让 ``~Assistant`` 的 join 只等**当前**这一
           条任务，而不是"跑完当前再跑下一条"。

        为此本方法有四个不变量（每一条都对应一个"会崩"的具体场景）：

        * **Stop 与 Destroy 在同一个线程里顺序执行**（:meth:`_teardown_blocking`）。
          分两个线程并发调同一个 handle 是**更糟**的 bug：``delete`` 与 ``stop`` 并发
          = 对同一个 C++ 对象 UAF，比"只慢一点"严重得多。
        * **线程是 daemon + 独立线程，不走 ``asyncio.to_thread``**：``to_thread`` 借的是
          宿主事件循环的默认执行器，一个卡死的 ``AsstDestroy`` 会永久占掉宿主一个
          worker（其它插件跟着排队），并且 ``asyncio.run()`` 收尾时的
          ``shutdown_default_executor()`` 会把它 join 回来 —— 实测"超时 0.1s 的调用"
          让 ``asyncio.run()`` 整整等了 3.01s（[FACT] 本机 Python 3.13.14 实测）。
          daemon 线程不参与这两条 join，退出码不会被一次卡死拖住。
        * **放弃等待时既 detach、也绝不 ``close()``**：``detach_callback()`` 让 C 线程
          落回 trampoline 的空分支（逻辑 UAF 挡住）；而 ``close()`` 会解掉 ``_lib`` 与
          ``add_dll_directory`` 句柄，此刻 C 线程可能还在懒加载依赖。放弃的那一份
          wrapper 进 :attr:`_abandoned_wrappers` 保活 —— 这是**唯一**被允许的有界泄漏，
          而且它有名字、能被 :attr:`lifecycle_stats` 数出来。
        * **``_handle`` 取出后在同一段同步代码里立刻置 0**（取到与置 0 之间没有 await）：
          C 侧 ``AsstDestroy`` 是 ``delete``，delete 两次是 UAF 而不是"多删一个空指针"。
          重复 / 并发调用看到 0 即短路；外层还有 ``_teardown_in_progress`` 挡一次。
        """
        if self._teardown_in_progress:
            # 已经有一次销毁在跑：这一层挡住"并发两次 destroy 各发一次 delete"。
            # 不排队等待是有意的 —— 我们只需要"不重复发 C 调用"，而真正需要等待的
            # 调用方（on_shutdown）本身就是触发它的那一方。
            logger.debug("destroy() re-entered while teardown is in progress; skipping")
            return
        self._teardown_in_progress = True
        try:
            if self._download_task is not None and not self._download_task.done():
                await self.cancel_download()
            adapter, self._adapter = self._adapter, None
            if adapter is not None:
                try:
                    await adapter.aclose()
                except Exception:  # noqa: BLE001
                    logger.debug("adapter aclose failed", exc_info=True)

            wrapper, handle = self._wrapper, self._handle
            self._handle = 0
            abandoned = False
            if wrapper is not None and handle:
                abandoned = not await self._teardown_instance(wrapper, handle)
            if wrapper is not None:
                if abandoned:
                    self._abandoned_wrappers.append(wrapper)
                else:
                    try:
                        wrapper.close()
                    except Exception:  # noqa: BLE001
                        logger.debug("wrapper.close failed", exc_info=True)
            self._wrapper = None
            self._device = None
            self._connected_params = None
            self._resource_loaded = False
        finally:
            executor, self._executor = self._executor, None
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            self._reset_progress()
            self._download_task = None
            self._teardown_in_progress = False
            self._set_state(EngineState.ABSENT)

    def destroy_nowait(self) -> None:
        """关停超闸后的兜底：**不等待、不抛错**，把原生销毁丢给 daemon 线程。

        为什么需要它：``on_shutdown`` 的 0.9s 总闸一旦触发，:meth:`destroy` 会被取消在
        半路 —— ``AsstStop``/``AsstDestroy`` 可能根本没跑，而进程随后就会被宿主
        ``terminate()``。那时 MAA 的 C 线程可能还在跑并回调已拆掉的 Python 对象。

        这里只做四件**同步**事（没有 ``await``，所以能在"已被取消的钩子"里安全调用）：

        1. 取 ``handle`` 并**立刻置 0**（``AsstDestroy`` 是 ``delete``，二次调用即 UAF）；
        2. 起一条 daemon 线程跑 ``Stop → Destroy``（与正常路径同一个
           :meth:`_teardown_blocking`，不复制实现）；
        3. 把 wrapper 记进 :attr:`_abandoned_wrappers` 保活 —— 与
           :meth:`_teardown_instance` 超时放弃时的处置一致：宁可留一份**有界泄漏**，
           也不 ``close()`` 一个 C 线程可能还在用的库句柄；
        4. 状态落 ``ABSENT``（超时路径原本什么都不落，状态会停在 ``downloading``）。

        调用方是 :meth:`__init__.on_shutdown` 的超时/异常分支，**只能调一次**语义由
        ``_teardown_in_progress`` 保证。
        """
        if self._teardown_in_progress:
            return
        wrapper, handle = self._wrapper, self._handle
        self._handle = 0
        self._wrapper = None
        if wrapper is not None and handle:
            self._teardown_in_progress = True
            self._stop_calls += 1
            self._destroy_calls += 1
            self._destroy_nowait_calls += 1
            # 保活：C 线程可能还在跑，`close()` 会解库句柄 —— 与正常路径放弃等待时的
            # 处置一致。**不计入 `destroy_abandoned`**：那个计数器的语义是"确认存活
            # 但放弃了等待"，这里线程可能几百毫秒就正常结束，计进去等于撒谎。
            self._abandoned_wrappers.append(wrapper)
            _spawn_daemon_future(lambda: self._teardown_blocking(wrapper, handle))
        elif wrapper is not None:
            # 从未 Create 过实例（handle == 0）：**没有 C 线程**，所以这里必须反过来
            # `close()` —— 否则 `_lib` / `add_dll_directory` 句柄要等到进程退出才放，
            # 与正常路径 `destroy()` 的处置也不一致（它无实例时就是 close）。
            with contextlib.suppress(Exception):
                wrapper.close()
        # 正常 `destroy()` 的 finally 会顺手关掉下载执行器；超时路径跳过了那一段，
        # 这里补上：非 daemon 的执行器线程会被解释器 atexit join，一次卡住的 socket
        # 就足以拖住进程退出。`wait=False` 只让池子不再接新活，不等在跑的线程。
        executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        self._reset_progress()
        self._download_task = None
        self._set_state(EngineState.ABSENT)

    async def _teardown_instance(self, wrapper: MaaCoreWrapper, handle: AsstHandle) -> bool:
        """一个线程、一份预算地跑 ``Stop → Destroy``。**返回"是否确认已销毁"。**

        返回值语义是给 :meth:`destroy` 决定"能不能 ``close()``"用的：
        ``False`` 表示"实例可能还活着、C 线程可能还在跑"，此时解引用库句柄是危险的。

        超时**不取消那个线程**（Python 无法杀线程）：它会在自己返回时安静结束。
        这正是为什么这里用 daemon 线程而不是宿主执行器 —— 见 :meth:`destroy`。
        """
        self._stop_calls += 1
        self._destroy_calls += 1
        future = _spawn_daemon_future(lambda: self._teardown_blocking(wrapper, handle))
        try:
            await asyncio.wait_for(
                asyncio.wrap_future(future), timeout=self._destroy_timeout
            )
        except (asyncio.TimeoutError, TimeoutError):
            # 放弃等待 = 把实例丢给 C 侧自身析构，而我们这边的 Python 状态已经拆光。
            # 此时 C 线程**仍可能**回调进来（Destroyed 是析构的最后一句），那会打到
            # 已销毁的 adapter/loop 上 —— 逻辑层面的 UAF。
            # 这条必须是 error：它是"已知会崩的窗口"，不是普通告警。
            self._destroy_abandoned += 1
            logger.error(
                "AsstStop/AsstDestroy exceeded %.2fs; abandoning instance. "
                "C threads may still invoke callbacks -> detaching python target "
                "and keeping the library handle alive to avoid use-after-free "
                "(bounded leak by design)",
                self._destroy_timeout,
            )
            self._detach_for_abandon(wrapper)
            return False
        except Exception:  # noqa: BLE001 - shutdown 钩子必须能返回
            # 走到这里的只有"销毁线程抛错"：``destroy_instance`` 唯一的抛错点是
            # ``_require_lib()``（库已被 close），也就是 **AsstDestroy 根本没发出去**。
            # 那就和超时同性质：实例还活着、回调可能还会来。旧实现只记 debug，
            # 等于把"实例没被销毁"这件事静默吞掉（真机上表现成关不掉的后台线程）。
            self._destroy_abandoned += 1
            logger.error(
                "AsstStop/AsstDestroy raised; instance state unknown, treating as abandoned "
                "(detaching python callback target)",
                exc_info=True,
            )
            self._detach_for_abandon(wrapper)
            return False
        return True

    @staticmethod
    def _teardown_blocking(wrapper: MaaCoreWrapper, handle: AsstHandle) -> None:
        """**运行在销毁线程上**：先 Stop，再 Destroy，顺序不可换、不可拆到两个线程。

        ``AsstStop`` 的失败不阻止销毁（销毁优先）；``AsstDestroy`` 的异常向上抛，
        由 :meth:`_teardown_instance` 归入"放弃"分支。
        """
        try:
            wrapper.stop_tasks(handle)
        except Exception:  # noqa: BLE001 - 销毁路径不许因为"停不下来"而中止
            logger.debug("AsstStop before AsstDestroy failed", exc_info=True)
        wrapper.destroy_instance(handle)

    def _detach_for_abandon(self, wrapper: MaaCoreWrapper) -> None:
        """放弃销毁时把 Python 侧回调目标摘成空，**保留 CFUNCTYPE 强引用**（防真 UAF）。

        ``detach_callback`` 在 wrapper 上是可选能力（替身 wrapper 未必实现）：
        探测不到就只留上面那条 error 日志，绝不因为"替身没这个方法"而在关机路径抛错。
        """
        detach = getattr(wrapper, "detach_callback", None)
        if detach is None:
            return
        try:
            detached = detach()
        except Exception:  # noqa: BLE001 - 摘钩子失败也必须继续关机
            logger.debug("detach_callback failed", exc_info=True)
            return
        if detached:
            self._detach_invocations += 1

    async def purge(self) -> None:
        """删除引擎文件（只在 ``arknights_engine_repair --clean`` 时显式调用）。

        "引擎文件"包含**已校验的归档**：它在 ``cache_dir``，与 ``engine_root`` 是两个
        目录，但同样是 295 MB 的占盘。只删解压产物等于 ``--clean`` 名不副实——用户
        disco 满了来清，清完只回收一半。

        **删不干净时不允许静默**：``rmtree(ignore_errors=True)`` 对**本进程已经映射**
        的核心库会失败（Windows 文件锁，`[FACT]` 实测 ``winerror=5``），而它一个字都不说。
        所以本方法把实际结果留在 :attr:`_purge_outcome`（并进 ``status_snapshot()['purge']``），
        残留非空时打一条 warning。**状态仍然落 ``ABSENT``**：引擎确实已经不可用，
        把"磁盘没全清"变成"状态还没清"是拿状态机修磁盘问题。
        """
        # destroy() 会把 `_wrapper` 置 None，所以"本进程装载过引擎"这个事实必须**先取**：
        # 它是残留的唯一成因（没有映射就没有文件锁），也是日志里唯一能自解释的字段。
        loaded_in_process = self._wrapper is not None
        await self.destroy()

        def _purge() -> PurgeOutcome:
            root_removed = True
            if self._engine_root.is_symlink():
                with contextlib.suppress(OSError):
                    self._engine_root.unlink(missing_ok=True)
                root_removed = not (self._engine_root.exists() or self._engine_root.is_symlink())
            elif self._engine_root.exists():
                shutil.rmtree(self._engine_root, ignore_errors=True)
                root_removed = not self._engine_root.exists()

            residue: tuple[str, ...] = ()
            residue_count = 0
            if not root_removed and self._engine_root.is_dir():
                # 只列**顶层**名字：rmtree 是自底向上删的，剩下的恰好是被锁的那几个
                # 文件（这一点由实测确认，不需要另写一次递归 walk）。
                names: list[str] = []
                with contextlib.suppress(OSError):
                    names = sorted(entry.name for entry in self._engine_root.iterdir())
                residue_count = len(names)
                residue = tuple(names[:8])
            elif not root_removed:
                # 极端形态：`engine_root` 已经不是目录（被换成了文件/链接）。
                # 仍然算"没清干净"——`residue_count > 0` 必须与 `root_removed is False` 同真，
                # 否则调用方会从两个字段读到互相矛盾的结论。
                residue_count = 1

            archive = self._archive_path()
            archive_removed = False
            try:
                archive.unlink(missing_ok=True)
                archive_removed = True
            except OSError:
                # 归档本身不该被映射；这条只会出现在"权限/只读"上，如实记 False。
                archive_removed = False
            self._cleanup_partials(archive, None)
            if residue_count:
                logger.warning(
                    "purge left %d entr%s under %s (engine was loaded in this process=%s): "
                    "%s — mapped core libraries cannot be deleted until the process exits "
                    "(Windows file lock); reinstall is unaffected and the leftovers are "
                    "reclaimed by the next cleanup",
                    residue_count,
                    "y" if residue_count == 1 else "ies",
                    self._engine_root,
                    loaded_in_process,
                    ", ".join(residue) or "<not listable>",
                )
            return PurgeOutcome(
                root_removed=root_removed,
                archive_removed=archive_removed,
                residue=residue,
                residue_count=residue_count,
            )

        # ``rmtree`` 295 MB 也是几十秒量级的阻塞：同样走 daemon 线程（理由见
        # ``_spawn_daemon_call``）。取消语义不变 —— 取消只是不等结果，线程跑完即弃。
        outcome = await asyncio.wrap_future(
            _spawn_daemon_call(_purge, thread_name="maa-purge")
        )
        self._purge_outcome = outcome
        self._set_state(EngineState.ABSENT)

    # ------------------------------------------------------------------
    # 下载（线程 + 协作式取消）
    # ------------------------------------------------------------------
    async def _fetch(self, release: ReleaseSpec, archive: Path) -> None:
        loop = asyncio.get_running_loop()
        executor = self._ensure_executor()
        port = self._ports.fetcher
        # 本次 provision 的取消令牌（快照）。用途只有一个：**这一轮被取消之后**，
        # 还卡在 socket 上的 worker 投递上来的迟到进度一律丢掉 —— 否则
        # `bootstrap(force=True)` 起的新一轮下载会被上一轮的回调把进度推来推去
        # （`_progress_max` 在新一轮开始时已清零，挡不住这种跨轮迟到）。
        generation = self._cancel_event

        def on_progress(done: int, total: int | None = None) -> None:
            # ``size`` 是 ``ReleaseSpec`` 的字段；``size_bytes`` 只是兼容别名，不用。
            percent = _percent(done, total, release.size)
            if percent is None:
                return
            if generation is not None and generation.is_set():
                return
            # 下载只推进**前半段**（0–50），见 `_DOWNLOAD_PROGRESS_SHARE`。
            # `_percent` 本身把下载阶段截在 99，所以这里最大落在 49。
            loop.call_soon_threadsafe(
                self._apply_progress, percent * _DOWNLOAD_PROGRESS_SHARE // 100
            )

        if port is not None:
            future = loop.run_in_executor(executor, port, release, archive, on_progress)
        else:
            cancel = self._cancel_event or threading.Event()
            future = loop.run_in_executor(
                executor, self._fetch_default, release, archive, on_progress, cancel
            )

        wrapped = asyncio.wrap_future(future)
        try:
            await asyncio.shield(wrapped)
        except asyncio.CancelledError:
            if self._cancel_event is not None:
                self._cancel_event.set()
            # 默认真实下载器支持协作式取消：等它收尾，避免它在我们清理之后又写回 .part。
            # 注入的 fake 不保证响应 cancel，就不等（有界泄漏），由 finally 清理兜底。
            # 宽限来自 ``self._cancel_grace``（构造参数 / ``cancel_download(grace=...)``）：
            # 关停路径上它是 0.3s，只要 worker 在这之内退出，`.part` 就能被 finally 清掉。
            if port is None:
                try:
                    await asyncio.wait_for(asyncio.wrap_future(future), timeout=self._cancel_grace)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                    logger.debug("download worker did not stop in time", exc_info=True)
            raise

    def _fetch_default(
        self,
        release: ReleaseSpec,
        archive: Path,
        on_progress: Callable[[int, int | None], None],
        cancel: threading.Event,
    ) -> Path:
        """默认真实下载器。URL 与期望哈希**只**来自 ``release``，没有第二个来源。

        ``atomic_download`` 的入参形态是 ``(release, dest, *, on_progress, cancel)``：
        它**不再**接受分开传的 ``url`` / ``sha256`` / ``expected_size``（旧写法会被判成
        ``REJECTED_SCHEME`` 直接拒掉）。这也意味着 ``release.size`` 由它自己读，
        本方法不必再转述一次。
        """
        return atomic_download(
            release,
            archive,
            on_progress=on_progress,
            cancel=cancel,
            # **显式透传**：这里是"产品口径"与"基元默认"的唯一接缝。
            # 漏传会静默退回 `atomic_download` 的 False（固定直连），而那是国内用户
            # 首启失败最常见的成因 —— 所以这一行必须有，且必须有注释守着。
            use_env_proxy=self._use_env_proxy,
        )

    def _ensure_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="maa-download"
            )
        return self._executor

    def _archive_path(self) -> Path:
        release = self._release
        if release is None:
            return self._cache_dir / "maa-archive.zip"
        return self._cache_dir / release.archive_name

    def _apply_progress(self, percent: int, *, phase: str = "download") -> None:
        """推进"引擎就绪度"进度条。**整条链都有意义**：下载 → 校验 → 解压 → 换入。

        两条必须同时成立的性质（R26）：

        * **单调不减**：进度回调是下载 worker 用 ``loop.call_soon_threadsafe`` 投递的，
          可能乱序/迟到。用 ``_progress_max`` 高水位挡回去（它只在**新一轮** provision
          开始时清零），否则"下载报 100、随后那记硬编码 55"就是一次用户可见的回退；
        * **末值必须是 100**：``60 / 90 / 100`` 三记发生在 ``_set_state(VERIFIED/UNPACKED)``
          **之后**，旧实现首行 ``if state is not DOWNLOADING: return`` 把它们全变成
          no-op，进度永久冻结在 55 —— 走完了也看不到"完成"。

        ``phase`` 只决定**文案**与 ``status_snapshot()['progress_phase']``，不参与推进判据
        （判据是状态 + 高水位）：把"在干什么"混进"能不能推进"会让这两个概念互相锁死
        —— 上一个阶段忘了传 phase，进度就卡住，那是把诊断字段变成了开关。

        与 :attr:`download_progress` 的关系（A1898 ⑦）：推进窗口与属性窗口是**同一个**
        集合 :data:`_PROVISIONING_STATES`。旧注释写着"不改 ``download_progress`` 的契约"，
        但它同时承认 60/90/100 只到了 ``progress_sink`` —— 那四个值对用户从不可见，
        等于"推进了但看不见"，与冻结在 55 的观感一样。
        """
        if self._state not in _PROVISIONING_STATES:
            return
        value = max(0, min(100, int(percent)))
        if value < self._progress_max:
            logger.debug(
                "progress regression ignored: %d < %d (state=%s)",
                value,
                self._progress_max,
                self._state.value,
            )
            return
        self._progress_max = value
        self._progress = value
        self._progress_phase = phase
        self._emit(value, _PROVISION_PHASE_TEXT.get(phase, _PROVISION_PHASE_TEXT["download"]))

    # ------------------------------------------------------------------
    # 标记与目录提交
    # ------------------------------------------------------------------
    def _write_marker(
        self,
        root: Path,
        *,
        source: str,
        version: str,
        sha256: str | None,
    ) -> None:
        """原子写 ``engine.json``（临时文件 + ``os.replace``，不要直接 open(...,"w")）。"""
        root.mkdir(parents=True, exist_ok=True)
        payload = {
            "source": source,          # download | manual
            "version": version,        # 手动放置记 "unknown"，不猜
            "sha256": sha256,          # 手动放置为 None
            "written_at": datetime.now(timezone.utc).isoformat(),
        }
        fd, temp_name = tempfile.mkstemp(dir=str(root), prefix=".engine-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(temp_name, root / _MARKER_NAME)
        except BaseException:
            with contextlib.suppress(OSError):
                Path(temp_name).unlink(missing_ok=True)
            raise

    def _commit(self, staging: Path) -> None:
        """把解压好的整棵树原子换入 ``engine_root``。

        绝不对链接做替换：``engine_root`` 是 symlink 时直接判布局非法（否则会把用户
        的链接目标整个换掉）。旧目录先改名再换入，失败时回滚。

        **两次 ``os.replace`` 失败都归 ``EngineUnpackFailed``**（A1898 ④ 的后半条）：
        旧实现只包住第二次，于是"把旧目录挪开"失败（目录被占用/DLL 被映射/无权限）
        会裸着漏出本方法，被 ``_run_provision`` 的兜底写成
        ``EngineDownloadFailed(kind=WRITE_ERROR)`` —— 用户看到的是"下载引擎包失败，
        先看看网络或代理"，而真因是本地那个旧目录动不了（该关掉占用它的程序）。
        两个码的用户文案不同（``engine.unpack_failed`` 那条才指向"目录权限/占用"），
        所以归因必须在这一层就做对。
        """
        root = self._engine_root
        if root.is_symlink():
            raise EngineLayoutInvalid(root=root, missing=(), found=(str(root),))

        backup: Path | None = None
        if root.exists():
            backup = root.with_name(f"{root.name}.old-{os.getpid()}-{id(staging):x}")
            try:
                os.replace(root, backup)
            except OSError as exc:
                raise EngineUnpackFailed(
                    archive=self._archive_path(),
                    target_dir=root,
                    kind=UnpackFailure.WRITE_ERROR,
                    detail=f"无法把旧引擎目录改名为 {backup.name}（被占用/无权限？）: {exc}",
                ) from exc
        try:
            os.replace(staging, root)
        except OSError as exc:
            if backup is not None and not root.exists():
                with contextlib.suppress(OSError):
                    os.replace(backup, root)
            raise EngineUnpackFailed(
                archive=self._archive_path(),
                target_dir=root,
                kind=UnpackFailure.WRITE_ERROR,
                detail=str(exc),
            ) from exc
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)

    def _staging_path(self) -> Path:
        """与 ``engine_root`` **同级**、名字随机、**事先不存在**的暂存目录路径。

        两条约束缺一不可：

        * 必须同级：同一卷上 ``os.replace`` 才是原子的（跨卷会退化成复制+删除）。
        * 必须**不**存在：``safe_extract`` 用 ``mkdir(exist_ok=False)`` 原子占位，
          已存在的目录一律拒绝（这正是"预放 dest 为符号链接"的唯一挡法）。所以
          这里**不能**用 ``tempfile.mkdtemp()`` —— 它会把目录建出来，紧接着就被
          ``safe_extract`` 判成"解压目标已存在"。

        占位由 ``safe_extract`` 完成，本方法只负责给一个够随机的候选名。
        """
        for _ in range(4):
            candidate = self._engine_root.with_name(
                f"{self._engine_root.name}.unpacking-{secrets.token_hex(6)}"
            )
            if not candidate.exists() and not candidate.is_symlink():
                return candidate
        raise FileExistsError(f"无法分配暂存目录: {self._engine_root}.unpacking-*")

    def _cleanup_partials(self, archive: Path | None, staging: Path | None) -> None:
        """单一清理出口：``.part`` / ``.lock`` / ``.unpacking-*``。成功路径也要跑。"""
        if archive is not None:
            for candidate in (archive.with_name(archive.name + ".part"),
                              archive.with_name(archive.name + ".lock")):
                with contextlib.suppress(OSError):
                    candidate.unlink(missing_ok=True)
            if archive.parent.is_dir():
                for candidate in archive.parent.glob(archive.name + ".*"):
                    if candidate.is_file() and (".part" in candidate.name or ".lock" in candidate.name):
                        with contextlib.suppress(OSError):
                            candidate.unlink(missing_ok=True)
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        for parent in (self._engine_root.parent, self._engine_root):
            if not parent.is_dir():
                continue
            for leftover in parent.glob(f"{self._engine_root.name}.unpacking-*"):
                shutil.rmtree(leftover, ignore_errors=True)
            for leftover in parent.glob(f"{self._engine_root.name}.old-*"):
                shutil.rmtree(leftover, ignore_errors=True)

    def _locate_core_library(self, root: Path) -> Path | None:
        """注入式解压器只返回 Path 时的兜底定位（生产路径用 ``ExtractResult.core_lib``）。"""
        names = MaaCoreWrapper.default_library_names()
        found = [
            directory / name
            for directory in (root, root / "bin", root / "lib")
            for name in names
            if (directory / name).is_file()
        ]
        return found[0] if len(found) == 1 else None

    # ------------------------------------------------------------------
    # 状态与工具
    # ------------------------------------------------------------------
    def _set_state(self, new: EngineState) -> None:
        if new is self._state:
            return
        allowed = _TRANSITIONS.get(self._state, frozenset())
        if new not in allowed:
            raise EngineNotReady(state=self._state.value, required=(new.value,))
        self._state = new
        if new is EngineState.LOADED:
            # 放在**唯一的状态写入口**里，而不是 `_load_chain_inner`：进 `LOADED` 的入口
            # 现有五个（`create_instance` / `_load_chain_inner` 幂等快路 / `_sink_to_loaded`
            # / `ensure_ready` 的 READY→LOADED / 未来新增的），漏掉任何一个都会让
            # "装好了却带着上一轮的准备阶段错误"重新出现。清法本身按**错误码家族**判，
            # 不按状态判 —— 理由见 `_clear_stale_provision_error`。
            self._clear_stale_provision_error()

    def _is_connected(self) -> bool:
        if self._adapter is not None:
            return self._adapter.is_healthy()
        if self._wrapper is not None and self._handle:
            try:
                return bool(self._wrapper.is_connected(self._handle))
            except MaaCallError:
                return False
        return False

    def _require_wrapper(self) -> MaaCoreWrapper:
        if self._wrapper is None:
            raise EngineLoadFailed(
                library_path=self.layout.library_path,
                symbol=None,
                reason="library is not loaded yet",
            )
        return self._wrapper

    def _emit(self, percent: int, message: str) -> None:
        sink = self._progress_sink
        if sink is None:
            return
        try:
            sink(int(percent), message)
        except Exception:  # noqa: BLE001 - 宿主回调故障不得中断引导
            logger.debug("progress_sink raised", exc_info=True)

    def _loop_hint(self) -> None:
        # 只在 async 语境里被调用；取一次 running loop 以便让"没在事件循环里调 bootstrap"
        # 提前炸成明确错误，而不是在 create_task 里才炸。
        asyncio.get_running_loop()


def _percent(done: int, total: int | None, fallback_total: int) -> int | None:
    limit = total if total and total > 0 else fallback_total
    if not limit or limit <= 0:
        return None
    return max(0, min(99, int(done * 100 / limit)))


_T = TypeVar("_T")
"""``_spawn_daemon_call`` 的返回类型参数（只服务类型标注，无运行期语义）。"""


def _spawn_daemon_call(
    func: Callable[..., _T],
    /,
    *args: Any,
    thread_name: str = "maa-io",
    **kwargs: Any,
) -> Future[_T]:
    """在一条 **daemon** 线程里跑 ``func(*args, **kwargs)``，返回可 ``asyncio.wrap_future`` 的 Future。

    :func:`_spawn_daemon_future` 的**有返回值**版本（那一条只接受 ``Callable[[], None]``）。
    为什么不直接用 ``asyncio.to_thread``（`[FACT]` 本机实测）：

    * ``to_thread`` 借的是事件循环的**默认执行器**。``wait_for`` 超时只取消等待，线程
      继续跑 —— 一次卡死就永久占掉宿主一个 worker（其它插件跟着排队）。
    * 更致命的是收尾：``asyncio.run()`` 结束时会 ``shutdown_default_executor()``，
      它**会 join 池里的线程**。实测"超时 0.1s 的 ``to_thread``"让 ``asyncio.run()``
      整整等了 3.01s。于是"钩子立刻返回"这句话是假的，关停 1.5s 预算也必穿。
    * ``concurrent.futures`` 的 worker 是非 daemon 且注册了 ``threading._register_atexit``，
      进程退出时会 join 它们。

    daemon 线程不参与上述任何 join。**取消语义与 ``to_thread`` 一致**：取消的是
    ``wrap_future`` 出来的 asyncio future，工作线程照旧跑完（Python 杀不了线程），
    结果被丢弃 —— 调用方看到的仍然是"立刻收到 ``CancelledError``"。

    异常搬进 Future（不是打在日志里丢掉），所以 ``await`` 它依旧会照原类型抛出。

    **已知的日志噪音（不是 bug，别当 bug 查）**：daemon 线程可能在**事件循环已经关闭
    之后**才跑完，那时 ``wrap_future`` 的回填会对已关闭的 loop 调
    ``call_soon_threadsafe`` → 抛 ``RuntimeError: Event loop is closed``，被
    ``Future._invoke_callbacks`` 记成一条 ``exception calling callback for <Future>``。
    ``to_thread`` / ``run_in_executor`` 不会有这条噪音，因为它们在循环关闭前就把线程
    join 掉了 —— 而这正是我们**主动付掉的代价**：宁可多一条 stderr 噪音，也不要让
    ``asyncio.run()`` 收尾被一个卡死的线程拖住。最容易命中的是
    :meth:`MaaRuntime.destroy_nowait`（关停钩子所在的 loop3 是一次性循环）。
    """
    future: Future[_T] = Future()

    def _runner() -> None:
        if not future.set_running_or_notify_cancel():
            return
        try:
            result = func(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - 线程里不许有未捕获异常
            future.set_exception(exc)
        else:
            future.set_result(result)

    threading.Thread(target=_runner, name=thread_name, daemon=True).start()
    return future


def _spawn_daemon_future(func: Callable[[], None]) -> Future[None]:
    """在一条 **daemon** 线程里跑 ``func``，返回可直接 ``asyncio.wrap_future`` 的 Future。

    为什么不用 :func:`asyncio.to_thread`（`[FACT]` 本机 Python 3.13.14 实测）：

    * ``to_thread`` 借的是事件循环的**默认执行器**。``wait_for`` 超时只会取消等待，
      线程继续跑；如果 ``AsstDestroy`` 永不返回，宿主执行器就被永久占掉一个 worker
      （其它插件的 ``to_thread`` 跟着排队）；再叠一次同样的卡死就会继续吃 worker。
    * 更致命的是收尾：``asyncio.run()`` 结束时调 ``loop.shutdown_default_executor()``，
      它**会 join 池里的线程**。实测"超时 0.1s 的 ``to_thread``"让 ``asyncio.run()``
      整整等了 3.01s（= 那次调用的真实耗时）。也就是说 ``wait_for`` 给了我们一个
      "以为已经放弃了"的假象，宿主关停时照样被拖住。
    * ``concurrent.futures`` 的 worker 是**非 daemon** 且注册了 ``threading._register_atexit``，
      进程退出时会 join 它们 —— 一次真卡死可以让进程关不掉。

    daemon 线程不参与上述任何 join：超时之后它就自顾自跑完（或跑不完），
    而关机路径已经返回了。代价是"进程退出时可能有一条线程被强行掐断在 C 里"，
    但那时进程本来就在退出，比"关不掉"好。

    异常会被搬进 Future（而不是打在日志里丢掉），这样"销毁线程抛错"能被
    :meth:`MaaRuntime._teardown_instance` 当成"实例状态未知"来处理。

    实现就一行：委托给有返回值版的 :func:`_spawn_daemon_call`（线程名固定 ``maa-destroy``
    —— 真机复盘时"这条线程是谁"只能从线程名读出来）。
    """
    return _spawn_daemon_call(func, thread_name="maa-destroy")


def _retire_wrapped_future(future: "asyncio.Future[Any]") -> "asyncio.Future[Any]":
    """给"**可能被放弃等待**"的包装 future 挂一条回收路径，并原样返回它。

    为什么必须有（A1898 ⑩ 的日志噪声）：``asyncio.wrap_future(flight)`` 的回填是
    **回调驱动**的 —— 墙钟一到我们只取消 ``shield`` 那一层，内层这个 asyncio future
    仍然挂着；等 ``maa-load`` 线程晚一点**失败**时，它被 ``set_exception`` 之后
    **再没人 await**（等的人早走了，状态由 ``_publish_load_failure`` 公布），于是解释器
    在 GC 时打一条 ``Future exception was never retrieved`` + 创建点 traceback
    （真机上每次"装载超时 + 晚到失败"都刷一条，排障的人会以为又多了一个新故障）。

    为什么这样做**不吞失败**：``exception()`` 只是把"已读取"标记打上，异常本体与
    ``await`` 的抛出行为**一个字节都不变**；``state`` / ``last_error`` 仍由
    ``_publish_load_failure`` 如实落地。这里回收的仅是"因为超时已经返回、没有任何
    等待者"的那条安慰性异常。

    **不要**用它替代 ``shield``：那是另一件事（shield 挡的是"超时反向取消共享的
    concurrent future"，见 :meth:`MaaRuntime._load_engine`），撤掉会重现静默取消。
    """

    def _consume(finished: "asyncio.Future[Any]") -> None:
        if finished.cancelled():
            return
        # 读一次就够；已经读过的话再读也安全（幂等）。
        with contextlib.suppress(BaseException):
            finished.exception()

    future.add_done_callback(_consume)
    return future


def _task_foreign_loop(task: Any) -> bool:
    """``task`` 是否**不属于**当前正在跑的循环（含"那个循环已经关掉"的情形）。

    这是 :meth:`MaaRuntime.cancel_download` 降级判据的唯一实现点。为什么必须判：
    宿主有多个 ``asyncio.run`` 循环（startup / 命令循环 / shutdown）。
    ``await`` 一个属于已关闭循环的 Task → ``ValueError``；对带回调的 Future
    ``cancel()`` → ``RuntimeError: Event loop is closed``（两者都是 `[FACT]` 3.11 实测）。
    降级路径宁可"不 await"，也不能在关停时抛错 —— 宿主会直接 terminate 进程。
    """
    try:
        task_loop = task.get_loop()
        running = asyncio.get_running_loop()
    except (AttributeError, RuntimeError):
        # 没有 running loop（理论上不该发生）或对象不是 Task：当作"不是本循环的"，
        # 走不 await 的安全分支。
        return True
    return task_loop is not running



def _connect_request(
    *,
    address: str,
    adb_path: str,
    config: str,
    extras: Mapping[str, str] | None,
) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """一次连接请求的**可比较指纹**：四个参数，``extras`` 归一成排序后的键值对。

    ``extras`` 必须排序：``dict`` 的迭代顺序取决于插入顺序，而同一个配置解析两次
    得到的键序理论上可以不同（配置来自外部、可能经 JSON/TOML 两次解析）。
    不排序就会把"同一个请求"比成不同 —— 表现为每次重连都真重连，幂等短路形同虚设。
    """
    return (address, adb_path, config, tuple(sorted((extras or {}).items())))


def _symbol_from(exc: BaseException) -> str | None:
    """从 ``AttributeError("MaaCore is missing symbol: AsstX")`` 里取出符号名。"""
    text = str(exc)
    marker = "missing symbol:"
    if marker in text:
        return text.split(marker, 1)[1].strip() or None
    return None


def _platform_key() -> str:
    """``windows-x64`` / ``linux-x86_64`` / ``macos-universal`` —— 与 ``KNOWN_RELEASES`` 同词表。"""
    bits = "x64" if struct.calcsize("P") == 8 else "x86"
    platform = MaaCoreWrapper.platform()
    if platform is MaaPlatform.WINDOWS:
        return f"windows-{bits}"
    if platform is MaaPlatform.DARWIN:
        return "macos-universal"
    return f"linux-{bits}"
