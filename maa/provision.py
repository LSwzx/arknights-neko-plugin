"""引擎包获取的安全关键路径：**下载 → 校验 → 解压 → 定位核心库**。

本模块是"不可信字节进入插件目录"的唯一闸门，安全约束写死在实现里而不是文档里：

1. **哈希只来自内置常量表**（``KNOWN_RELEASES``）。本模块**不允许**任何运行时
   拉取校验值的代码路径——运行时去同一个通道拉 ``SHA256SUMS``，等于让攻击者
   同时提供"内容"和"判断内容是否可信的依据"（论证见
   ``docs/03-engine-provisioning.md`` §3.2）。因此 URL 与 sha256 同为常量：
   tag 固定，不用 ``latest``，不访问 ``api.github.com``。
2. **先落 ``.part``、再校验、最后 ``os.replace``**：任何时刻 ``dest`` 要么不存在，
   要么是哈希正确的完整文件；不存在"存在但只写了一半"的中间态（§3.4）。
3. **校验失败必删**：``.part`` 与可疑的旧 ``dest`` 都删（§3.5）。留着坏文件等于
   给下次启动埋"存在即复用"的坑，也等于把投毒样本缓存在用户机器上。
4. **解压是白名单 + 路径校验两件事，缺一不可**（§3.6）。只做白名单会被
   ``resource/../../evil.dll`` 绕过；只做路径校验会把 ``externals/`` 几百 MB
   的 .NET 运行时全解出来。顺序固定：**路径校验 → 硬排除 → 放行**，不可换序
   （换序会让 ``externals/../../evil.dll`` 被"排除"静默跳过，攻击样本在测试里
   永远看不见）。
5. **核心库唯一命中**：候选 ``root/`` / ``root/bin/`` / ``root/lib/``，0 个或 >1 个
   都抛 :class:`EngineLayoutInvalid`，**绝不挑第一个**。猜错的代价是用户只看到
   "加载失败"，永远想不到是解压出了两份。

依赖边界
--------
* 只 import 标准库 + :mod:`maa.errors`；**不 import 任何 Neko SDK**，任何第三方。
* **不定义任何异常类**（主理人裁决）：``raise`` 出的类型恒为
  ``{EngineDownloadFailed, EngineHashMismatch, EngineUnpackFailed,
  EngineLayoutInvalid}``。``tests/test_contract.py::R17`` 用 AST 扫本文件的
  ``raise`` 节点做不变量检查，所以**不要**用工厂函数（``raise _make_x()``）把
  类型藏起来，必须 ``raise EngineXxx(...)`` 直写。
* **不产出用户可见文案**：只给 ``kind`` 枚举 + 结构化字段，文案在
  ``companion/service.py`` 按 ``(code, kind)`` 查表生成（ADR-003）。

平台边界（v1）
--------------
只做 ``windows-x64`` 自动安装。其它平台在 ``KNOWN_RELEASES`` 里**没有条目**，
于是自然落到 ``PlatformUnsupported`` + 手动放置。**本文件不出现任何
``if platform == "darwin"`` 这类行为分支**：平台 → 键是一张映射表（数据），
不是代码路径。
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import hmac
import http.client
import logging
import os
import random
import shutil
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .errors import (
    DownloadFailure,
    EngineDownloadFailed,
    EngineHashMismatch,
    EngineLayoutInvalid,
    EngineUnpackFailed,
    UnpackFailure,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_HOSTS",
    "EXCLUDED_GLOBS",
    "EXCLUDED_PREFIXES",
    "ReleaseSpec",
    "ExtractResult",
    "KNOWN_RELEASES",
    "MAX_COMPRESSION_RATIO",
    "MAX_ENTRIES",
    "MAX_SINGLE_FILE",
    "MAX_TOTAL_UNCOMPRESSED",
    "DEFAULT_REL_SUBTREES",
    "atomic_download",
    "platform_key",
    "safe_extract",
    "verify_sha256",
]

# ---------------------------------------------------------------------------
# 常量：下载
# ---------------------------------------------------------------------------
CHUNK: Final = 1 << 20  # 1 MiB：既能让哈希/进度平滑，又不至于把内存顶起来
DOWNLOAD_TIMEOUT: Final = 30.0
"""**单次 ``read()``** 的 socket 超时（不是整包下载的预算）。

295 MB 慢慢下二十分钟也不会因此失败 —— 它只约束"两次收到字节之间的最长沉默"。
所以"下载容易断"**不能**靠加长它解决（那是错的药），只能靠重试 + 续传。
"""
DOWNLOAD_ATTEMPTS: Final = 3
"""一次 ``atomic_download`` 里最多尝试几次（含首次）。只对**可重试**错误重试。"""
DOWNLOAD_BACKOFF: Final[tuple[float, ...]] = (0.5, 1.5, 4.0)
"""第 N 次失败后等多久（秒）。前三次是 0.5 / 1.5 / 4；重试次数变大时沿用最后一项。"""
DOWNLOAD_BACKOFF_JITTER: Final = 0.2
"""退避抖动上限（20%）。多条下载/多个客户端同时重试时要错开，否则会一起顶上去。"""
_RETRYABLE_HTTP_STATUS: Final[frozenset[int]] = frozenset({500, 502, 503, 504})
"""只重试这些 5xx。**403/429 不重试**：那是"被限流/被拒"，重试只会放大，
正确动作是等或换网络（文案层已经按 THROTTLED 提示）。"""
_TRANSIENT_ERRNOS: Final[frozenset[int]] = frozenset({
    errno.ECONNRESET,
    errno.ECONNABORTED,
    errno.ETIMEDOUT,
    errno.EPIPE,
    errno.ECONNREFUSED,
    errno.ENETUNREACH,
    errno.EHOSTUNREACH,
    errno.EAGAIN,
})
_TLS_INTERRUPTED_TYPES: Final[tuple[type[BaseException], ...]] = (
    ssl.SSLEOFError,         # 对端在 TLS 层直接关流（"EOF occurred in violation of protocol"）
    ssl.SSLZeroReturnError,  # 收到 close_notify：连接被静默关掉
    ssl.SSLWantReadError,
    ssl.SSLWantWriteError,
)
"""**传输被中途打断**的 TLS 错误类型：重试有意义（下一趟通常靠 Range 续传补完）。

为什么不把 ``ssl.SSLError`` 整族当可重试：它的子类里有
``SSLCertVerificationError`` —— 证书链/主机名不符是**安全结论**，重试只会再被拒一次，
还会把"有人在中间"拖成"网络有点抖"。所以判据是类型白名单 + 报文标记，不是基类。
"""

_TLS_INTERRUPTED_MARKERS: Final[tuple[str, ...]] = (
    "EOF OCCURRED IN VIOLATION OF PROTOCOL",
    "UNEXPECTED_EOF_WHILE_READING",
    "TLS/SSL CONNECTION HAS BEEN CLOSED",
    "SSL_ERROR_SYSCALL",
)
"""老解释器/自定义 ``SSLContext`` 上会**只**抛裸 ``ssl.SSLError``（没有子类），
这时只能看报文。标记全部大写，比较前统一 ``upper()``。"""

_TLS_CERT_MARKERS: Final[tuple[str, ...]] = (
    "CERTIFICATE_VERIFY_FAILED",
    "CERTIFICATE VERIFY FAILED",
)
"""证书校验失败的报文标记。**只在**"拿不到具体子类"时兜底用（见
:func:`_is_tls_cert_failure`）：判据的第一顺位永远是 ``isinstance``。"""

PROGRESS_INTERVAL: Final = 0.2  # 进度节流（秒）：295 MB 不节流会把 UI 打爆
STALE_LOCK_SECONDS: Final = 300.0
PROVISION_PEAK_BYTES: Final = 1536 * 1024 * 1024
"""引导期的**峰值**磁盘预算（≈1.5 GiB）。

口径见 §3 C9：峰值 = zip（295 MB）+ 解压树 + 老版本共存 + 临时解压层，四者叠加，
所以它**大于**"本次还要写多少字节"。``NO_SPACE`` 的 ``detail`` 报这个数，是因为
用户清盘的目标是峰值，不是剩余字节；它有 ``≈`` 前缀，明确是**预算**不是测量值。
"""
USER_AGENT: Final = "arknights-neko-plugin/1.0 (+https://github.com/MaaAssistantArknights)"

ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({
    "github.com",
    # GitHub Release 资产的两种实际落点（302 之后）。只放这三个是刻意的：
    # 镜像要进来必须改这张表，改表就必须过 review —— 这就是"配置只允许枚举镜像"的落点。
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
"""允许直连的主机（https）。表外的 host 一律 ``REJECTED_SCHEME``，不降级、不重试。"""

LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"127.0.0.1", "localhost", "::1"})
"""**明文 http 只允许回环地址**。

唯一用途是离线测试与"本机镜像"：``tests`` 用 ``http.server`` 起假包走完整链路，
不碰真实 GitHub。回环不存在"传输被中间人改写"这一威胁；即使存在，完整性仍由
``sha256`` 常量兜住。**不要**把这条扩成"允许任意 http"——那会让
``REJECTED_SCHEME`` 这一档形同虚设。
"""

# ---------------------------------------------------------------------------
# 常量：解压上限（§3.6）。四重上限 + 写出期真实字节二次计数
# ---------------------------------------------------------------------------
MAX_ENTRIES: Final = 200_000
MAX_TOTAL_UNCOMPRESSED: Final = 1_200 * 1024 * 1024
MAX_SINGLE_FILE: Final = 600 * 1024 * 1024
MAX_COMPRESSION_RATIO: Final = 60
MAX_SIZE_DRIFT: Final = 0.01  # 声明总和与实际写出总和的允许偏差（1%）
MAX_PATH_PARTS: Final = 32
MAX_PART_LENGTH: Final = 255
MAX_PATH_LENGTH: Final = 1024

EXCLUDED_PREFIXES: Final[tuple[str, ...]] = ("externals",)
"""硬排除的顶层目录。

``externals/`` 是 .NET/WPF 运行时，**只有 GUI（``MAA.exe``）需要**，``MaaCore``
作为库被 ctypes 加载时不走它。排除它省掉几百 MB 落盘，但请注意：**排除只缩
小落盘面，不承担安全职责**（安全职责在路径校验）。
"""

EXCLUDED_GLOBS: Final[tuple[str, ...]] = ("MAA.exe", "*.pdb")
"""硬排除的文件名（按 basename 匹配，大小写不敏感）。GUI 可执行与调试符号。"""

_EXCLUDED_PREFIXES_LOWER: Final[frozenset[str]] = frozenset(
    p.lower() for p in EXCLUDED_PREFIXES
)
_EXCLUDED_GLOBS_LOWER: Final[tuple[str, ...]] = tuple(g.lower() for g in EXCLUDED_GLOBS)

INCLUDED_PREFIXES: Final[tuple[str, ...]] = ("resource",)
INCLUDED_FALLBACK_PREFIXES: Final[tuple[str, ...]] = ("bin", "lib")
"""核心库位置未定（U1）时的兜底：``bin/`` / ``lib/`` 整棵子树放行。"""

CORE_BASENAMES: Final[tuple[str, ...]] = (
    "MaaCore.dll",
    "libMaaCore.so",
    "libMaaCore.dylib",
)
"""核心库可能的文件名。**这是数据不是分支**：v1 只有 Windows，但表里留全
三种名字不会让 Windows 上多出任何行为。"""

_WIN_RESERVED: Final[frozenset[str]] = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_BAD_NAME_CHARS: Final[frozenset[str]] = frozenset('<>:"|?*')


# ---------------------------------------------------------------------------
# 发布清单：**唯一**的 URL 与哈希来源
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ReleaseSpec:
    """一个可自动安装的引擎版本（四个安全关键字段都是 pin 住的）。

    Attributes:
        version: 上游 tag（``"v6.22.0"``）。**不是**范围，不做语义比较。
        platform: 平台键（与 :data:`KNOWN_RELEASES` 的键一致）。
        url: **版本化**的资产直链。禁止 ``/releases/latest``（那是可变量）。
        sha256: 小写 hex，64 位。已复核值 → 见 :data:`KNOWN_RELEASES` 注释。
        size: 字节数。与 ``sha256`` 一起构成"内容指纹"，缺一个都能被半包/拼接骗过。
        core_hint: 期望的核心库文件名，**仅用于诊断文案与 0 命中时的 missing**；
            真正的定位靠磁盘事实（:func:`_locate_core`），不靠这个名字猜路径。
        rel_subtrees: 允许出现核心库的相对子树（``""`` = 归档根）。
        archive_name: 资产文件名，仅用于日志与错误的 ``archive`` 字段。
    """

    version: str
    platform: str
    url: str
    sha256: str
    size: int
    core_hint: str
    rel_subtrees: tuple[str, ...]
    archive_name: str = ""
    library_relpath: str = ""
    """核心库相对归档根的**期望**路径。

    **空串 = 未核验（U1），不是"在根目录"**。定位一律走 :func:`_locate_core` 的
    磁盘事实（扫 ``rel_subtrees``）；这个字段只用于诊断与断言，**不要拿它拼路径**。
    U1 揭晓后填真值，也只作为"定位结果的交叉校验"。
    """
    resource_parent_relpath: str = ""
    """``resource/`` 的父目录相对路径（``""`` = 归档根）。

    ``AsstLoadResource`` 接收的是**包含** ``resource`` 的那一层，所以这个字段
    是交给 wrapper 的提示；同样是"未核验时留空"，由 :class:`ExtractResult` 的
    实际落点说话。
    """

    @property
    def size_bytes(self) -> int:
        """``size`` 的只读别名。

        ``runtime`` 早期按 ``size_bytes`` 命名写过调用点。保留一个别名比让两处
        字段名长期并存便宜，但**真相只有一个**：``size`` 是字段，``size_bytes``
        是视图。**不要**给别名加 setter，也不要再引入第三个名字。
        """
        return self.size


KNOWN_RELEASES: Final[dict[str, ReleaseSpec]] = {
    "windows-x64": ReleaseSpec(
        version="v6.22.0",
        platform="windows-x64",
        url=(
            "https://github.com/MaaAssistantArknights/MaaAssistantArknights"
            "/releases/download/v6.22.0/MAA-v6.22.0-win-x64.zip"
        ),
        # 已复核值 · 来源 release API `assets[].digest`（sha256:197e3b4c…）·
        # 复核日期 2026-11-13 · 与 HTTP `Content-Length` 交叉一致（294969951）。
        # 措辞纪律：**不得**在任何用户文案里称它为"官方公布的校验单"——
        # 它是我们自己复核并 pin 住的值，不是上游提供的信任根。
        sha256="197e3b4c35f56ca75e3fc7cf0a6dfd5467f8aace613bd44626448cf6f8b4756c",
        size=294_969_951,
        core_hint="MaaCore.dll",
        rel_subtrees=("", "bin", "lib"),
        archive_name="MAA-v6.22.0-win-x64.zip",
    ),
}
"""**唯一的**发布物清单。增删条目等于改信任根，必须走 review + 人工复核哈希。

为什么只有 ``windows-x64``：v1 只做 Windows x64 自动安装。Linux 无官方 zip 资产、
macOS 的 runtime 包内容未核验（U3）。**不提供跑不通的路径**——没有条目，
运行时自然拿到 ``PlatformUnsupported``，然后引导用户手动放置。
"""

# 平台 → 键的映射。**数据表，不是行为分支**：加平台 = 加一行，不改代码。
_PLATFORM_KEYS: Final[dict[tuple[str, str], str]] = {
    ("win32", "amd64"): "windows-x64",
    ("win32", "x86_64"): "windows-x64",
    # macOS/Linux 在 v1 里**故意没有映射**（不是"忘了写"）：没有映射就没有键，
    # 没有键就落 PlatformUnsupported。禁止在这里加 `if system == "darwin"` 分支。
}


def platform_key(system: str | None = None, machine: str | None = None) -> str:
    """把 ``(sys.platform, platform.machine())`` 折成清单键；未知平台返回空串。

    返回空串而不是抛异常：调用方（runtime）要拿"空键"去查表，然后抛
    ``PlatformUnsupported(system=..., supported=KNOWN_RELEASES.keys())`` ——
    这样"支持哪些平台"永远只有一份真相（表），不会在异常与代码里各写一份。
    """
    sysname = (system if system is not None else sys.platform).lower()
    mach = (machine if machine is not None else _machine()).lower()
    return _PLATFORM_KEYS.get((sysname, mach), "")


def _machine() -> str:
    # 延迟 import：`platform` 只在需要时用，减少导入期开销与副作用。
    import platform as _platform

    return _platform.machine()


# ---------------------------------------------------------------------------
# 解压结果
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ExtractResult:
    """解压产物。``dest`` / ``core_lib`` / ``resource_dir`` 均为**已 resolve** 的绝对路径。

    ``core_lib`` 直接交给 wrapper；其类型标了 ``Path | None`` 是为了与架构文档的签名一致；实际
    **成功路径恒非 None** —— 0 命中/多命中都会抛 :class:`EngineLayoutInvalid`。
    """

    dest: Path
    """解压根目录（``ExtractResult.core_lib`` / ``resource_dir`` 都以它为基准）。"""
    core_lib: Path | None
    resource_dir: Path
    selected: int
    """真正落盘的文件数（不含目录条目）。"""
    skipped: int
    """合法但不在白名单内的条目数（**只记"正常跳过"，绝不混入安全拒绝**）。"""
    excluded: int
    """命中硬排除的条目数。"""
    skipped_sample: tuple[str, ...] = ()
    excluded_sample: tuple[str, ...] = ()
    written_bytes: int = 0
    """实际写出的字节数（用于与声明值比对，也是"落盘量"的唯一真相）。"""


# ---------------------------------------------------------------------------
# 1) 校验
# ---------------------------------------------------------------------------
def verify_sha256(
    path: str | os.PathLike[str],
    expected: str,
    *,
    version: str = "",
) -> str:
    """流式计算 ``sha256`` 并与 ``expected`` 比对，**返回实际值**（小写 hex）。

    返回实际值是刻意的：调用方要么用它记审计日志，要么拿它构造
    :class:`EngineHashMismatch`。返回 ``bool`` 会逼每个调用点各写一遍
    "不符时怎么办"，那是四份不一致的处置。

    Args:
        path: 待校验文件。
        expected: 期望值。允许带 ``"sha256:"`` 前缀（GitHub API 的 ``digest``
            就是这种形态），大小写不敏感。
        version: 仅用于异常上下文，便于把"哪个版本的包坏了"写进日志。

    Returns:
        实际 sha256（小写 hex）。

    Raises:
        EngineHashMismatch: 期望值非法 / 文件不可读 / 摘要不符。**三种都归这一档**：
            对调用方而言"这个文件没能被确认是我们要的那份"是同一件事；区别写进
            ``actual``（非法期望与不可读时为空串，日志里能看出来）。
    """
    want = _normalize_digest(expected)
    archive = Path(path)

    if not want:
        # 期望值本身不合法 = 常量表写坏了。这类错误必须在开发期炸，
        # 但**不能**用 ValueError 逃出去（会穿透成 500），所以仍归 HashMismatch。
        logger.error("verify_sha256: 非法期望值（不是 64 位 hex）: %r", expected)
        raise EngineHashMismatch(
            archive=archive, expected=str(expected), actual="", version=version
        )

    digest = hashlib.sha256()
    try:
        with open(archive, "rb") as fp:
            for chunk in iter(lambda: fp.read(CHUNK), b""):
                digest.update(chunk)
    except OSError as exc:
        logger.warning("verify_sha256: 无法读取 %s: %s", archive, exc)
        raise EngineHashMismatch(
            archive=archive, expected=want, actual="", version=version
        ) from exc

    actual = digest.hexdigest()
    if not hmac.compare_digest(actual, want):
        # 常数时间比较：此处无时序侧信道意义，但代价为零，且避免将来被复用进
        # token 比较时出错。
        raise EngineHashMismatch(
            archive=archive, expected=want, actual=actual, version=version
        )
    return actual


def _normalize_digest(value: str) -> str:
    """``"sha256:ABC…"`` → ``"abc…"``；不合法返回空串（由调用方决定怎么报）。"""
    text = (value or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:") :].strip()
    if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
        return ""
    return text


def _is_intact(path: Path, release: ReleaseSpec) -> bool:
    """``path`` 是否就是清单里那一份（存在 + 哈希一致）。不抛异常。"""
    if not path.is_file():
        return False
    try:
        verify_sha256(path, release.sha256, version=release.version)
    except EngineHashMismatch:
        return False
    return True


# ---------------------------------------------------------------------------
# 2) 下载
# ---------------------------------------------------------------------------
class _StrictRedirectHandler(urllib.request.HTTPRedirectHandler):
    """每次重定向都重新校验目标 URL。

    默认 ``HTTPRedirectHandler`` 会一路跟下去：从 ``github.com`` 跳到
    ``http://evil.example.com`` 也算"合法重定向"。这里在**发起新请求之前**
    复用 :func:`_validate_url`，于是"降级到 http"和"跳到表外 host"都在网络层
    被拒，而不是等字节下完再靠哈希兜。
    """

    def __init__(self, target: Path) -> None:
        self._target = target

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_url(newurl, self._target)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _validate_url(url: str, target: Path) -> None:
    """只放行 ``https + ALLOWED_HOSTS``，以及 ``http + 回环``（见 ``LOOPBACK_HOSTS``）。"""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        parts = None
        port = None

    def _reject(reason: str) -> None:
        raise EngineDownloadFailed(
            url=url,
            target=target,
            kind=DownloadFailure.REJECTED_SCHEME,
            detail=reason,
        )

    if parts is None:
        _reject("URL 无法解析")
        return  # for type checkers
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not host:
        _reject("URL 缺少主机名")
    if parts.username or parts.password:
        _reject("URL 含 userinfo（形如 user@host，用于伪装真实主机）")
    if port is not None and not (1 <= port <= 65535):
        _reject(f"端口越界: {port}")
    if scheme == "https":
        if host not in ALLOWED_HOSTS:
            _reject(f"主机不在白名单: {host}")
        return
    if scheme == "http":
        if host not in LOOPBACK_HOSTS:
            _reject("拒绝明文 http（只允许回环地址用于离线测试/本机镜像）")
        return
    _reject(f"拒绝的协议: {scheme or '(空)'}")


def _build_opener(use_env_proxy: bool, target: Path) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_StrictRedirectHandler(target)]
    if not use_env_proxy:
        # False → 挂空 ProxyHandler 强行直连（T11：本基元的默认姿势）。
        # True → 用 urllib 默认，即 ``getproxies()``：先看 ``HTTP(S)_PROXY`` / ``ALL_PROXY``，
        # Windows 上再回落到注册表里的系统代理设置。
        #
        # 代理只影响**连接建立**，不影响任何校验：白名单校验的是 URL 而不是对端，
        # 完整性由 pin 住的 sha256 兜住 —— 一个恶意代理最多交给我们一堆哈希对不上的
        # 字节（当场报 HashMismatch 并删包），改不了落点、也改不了清单。
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


@contextmanager
def _exclusive_lock(
    lock_path: Path,
    *,
    url: str,
    target: Path,
    stale_after: float = STALE_LOCK_SECONDS,
) -> Iterator[None]:
    """``O_CREAT|O_EXCL`` 独占锁 + 陈旧锁回收。

    回收是**故意**的：进程被 kill 后必须能自愈，否则用户会永久卡在"另一个实例
    正在下载"上，而这个"另一个实例"早就不存在了。

    ``kind`` 的选择要说清楚（这是我唯一觉得枚举不够用的一处）：8 档里没有
    "本地并发冲突"这一档。落 ``WRITE_ERROR`` 是因为它至少不是"内容不可信"、
    也不是"网络问题"，而 service 侧对 ``(download, write_error)`` 的文案应当写成
    **"本地写入/占用问题，稍后重试"** —— 这样"磁盘满之外的写失败"和"另一实例正在
    下载"两种原因都能读通。若以后新增 ``BUSY`` 档，这里应改判；**不要**为了
    "看起来更准"改落 ``NETWORK``（会把用户推去查网络）。
    """
    attempts = 0
    while True:
        attempts += 1
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            age = -1.0
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > stale_after and attempts <= 2:
                logger.warning("回收陈旧下载锁（%.0fs 未更新）: %s", age, lock_path)
                lock_path.unlink(missing_ok=True)
                continue
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=DownloadFailure.WRITE_ERROR,
                detail="下载锁被占用（另一实例正在下载同一目标）",
            ) from None
        else:
            try:
                os.write(fd, f"{os.getpid()}\n".encode())
            finally:
                os.close(fd)
            break
    try:
        yield
    finally:
        lock_path.unlink(missing_ok=True)


def _dl_context(
    *,
    use_env_proxy: bool,
    attempt: int,
    attempts: int,
    resumed_from: int,
) -> str:
    """下载失败的**诊断尾部**：代理口径 / 第几次尝试 / 从多少字节续起的。

    为什么拼在 ``detail`` 而不是新增异常字段：``EngineDownloadFailed`` 的字段集是
    ``service`` 文案表的输入（按 ``(code, kind)`` 查表），加字段要动 ``errors.py`` 与
    文案层；而用户报障真正需要回答的就这三个问题 —— "走了代理吗 / 试了几次 / 是不是
    续传出来的包"。拼字符串够了，且不会泄漏 URL（URL 本来就在 ``url`` 字段里）。
    """
    proxy = "env" if use_env_proxy else "off"
    return f"proxy={proxy}, attempt={attempt}/{attempts}, resumed_from={resumed_from}"


def _is_tls_cert_failure(exc: BaseException) -> bool:
    """``exc`` 是否"证书链/主机名不符"这一类**安全结论**（永不重试）。

    第一顺位判 ``isinstance``（3.7+ 有 ``SSLCertVerificationError``）；只有拿不到
    具体子类（老代码把证书失败包成一个裸 ``ssl.SSLError``）时才看报文标记。
    **绝不**因为有 ``ssl.SSLError`` 就当成"传输抖动"—— 那条路会让一次可能的中间人
    攻击被重试三次然后报成"网络错误"。
    """
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    if not isinstance(exc, ssl.SSLError):
        return False
    text = f"{getattr(exc, 'verify_message', '') or ''} {exc}".upper()
    return any(marker in text for marker in _TLS_CERT_MARKERS)


def _is_tls_interruption(exc: BaseException) -> bool:
    """``exc`` 是否 TLS **传输被中途打断**（对端关流 / 握手中断）—— 这一类可以重试。

    与 :func:`_is_tls_cert_failure` 的关系是"先排除安全结论，再看是不是抖动"：
    两个判据合起来才能把 ``ssl.SSLError`` 这两族拆开，缺一个就会出现
    "证书失败被重试 3 次"或"对端关流被报成写盘失败"。
    """
    if isinstance(exc, _TLS_INTERRUPTED_TYPES):
        return True
    if not isinstance(exc, ssl.SSLError) or _is_tls_cert_failure(exc):
        return False
    text = f"{getattr(exc, 'reason', '') or ''} {exc}".upper()
    return any(marker in text for marker in _TLS_INTERRUPTED_MARKERS)


def _is_retryable(exc: BaseException) -> bool:
    """**只**对"再试一次可能就好了"的错误返回真。

    刻意排除的几类，理由都是"重试无意义或有害"：
      * ``4xx``（含 403/429）：被拒/被限流，重试只会放大；
      * 证书/域名/白名单类：是策略结论（"有人在中间"/"地址不对"），不是抖动；
      * ``ENOSPC``／权限：本地问题，重试三次只会让用户多等 6 秒。

    **TLS 必须在通用分支之前判（A1898 ④）**：``ssl.SSLError`` 是 ``OSError`` 的子类，
    漏判时它会被当成"本地写盘失败"或干脆不重试，两种都是错的归因。判据拆成
    "安全结论（不重试）"与"传输被打断（可重试）"两条，见上面两个函数。
    """
    if _is_tls_cert_failure(exc):
        return False
    if _is_tls_interruption(exc):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_HTTP_STATUS
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException):
            # 握手期的 TLS 失败会被 urllib 包成 URLError(reason=<ssl 异常>)：
            # 只有拆到 reason 这一层才分得清"证书不行"与"对端关流"。
            if _is_tls_cert_failure(reason):
                return False
            if _is_tls_interruption(reason):
                return True
        if isinstance(reason, (TimeoutError, ConnectionError, http.client.IncompleteRead)):
            return True
        return isinstance(reason, OSError) and reason.errno in _TRANSIENT_ERRNOS
    return isinstance(exc, (TimeoutError, ConnectionError, http.client.IncompleteRead))


def _backoff_sleep(delay: float, cancel: threading.Event | None) -> bool:
    """睡 ``delay`` 秒，**期间可被取消打断**。返回 ``False`` = 被取消。

    为什么分片睡：一次退避 4 秒，用户点"取消"却要等满 4 秒才发现，体感是"点了没反应"。
    分片粒度 0.1s 足够，代价只有几个循环。
    """
    deadline = time.monotonic() + max(0.0, float(delay))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        slice_s = min(remaining, 0.1)
        if cancel is None:
            time.sleep(slice_s)
        elif cancel.wait(slice_s):
            return False


def _resumable_prefix(part: Path, release: ReleaseSpec) -> int:
    """``.part`` 里能当续传前缀用的字节数；不合法就**删掉**并返回 ``0``。

    可续的三个条件：普通文件（不是链接）、大小严格介于 0 与期望大小之间。
    0 字节没有意义；≥ 期望大小说明被写脏了（或换了包），不能当前缀。
    内容是否正确**不在这里判断** —— 那是下载完之后 sha256 的事（续传不放松校验）。
    """
    try:
        if part.is_symlink():
            logger.warning("删除链接形态的 .part（不可续传）: %s", part)
            _unlink_quietly(part)
            return 0
        size = part.stat().st_size
    except OSError:
        return 0
    if 0 < size < release.size:
        return size
    logger.warning("删除不可续传的 .part（%d 字节，期望 %d）: %s", size, release.size, part)
    _unlink_quietly(part)
    return 0


def _parse_content_range(value: Any) -> tuple[int, int] | None:
    """解析 ``bytes <start>-<end>/<total>``，返回 ``(start, total)``；形态不对返回 ``None``。

    只认这一种形态（含 ``end`` 与 ``total`` 的自洽性检查）：续传时"服务端给的区间
    与我们以为的前缀不一致"必须**丢弃重下**，不能拼接 —— 两段内容可能来自不同的
    版本（中间换了 tag / 被中间设备改写），拼起来的文件长度对、哈希必错。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.lower().startswith("bytes "):
        return None
    span = text[len("bytes "):].strip()
    rng, _, total_text = span.partition("/")
    start_text, _, end_text = rng.partition("-")
    try:
        start = int(start_text)
        end = int(end_text)
        total = int(total_text)
    except (TypeError, ValueError):
        return None
    if start < 0 or end < start or total <= 0 or end >= total:
        return None
    return start, total


def _hash_prefix(path: Path, size: int) -> Any:
    """把 ``path`` 前 ``size`` 字节喂进 sha256，返回 digest 对象（``size == 0`` 时是空的）。

    **每次尝试都从盘上重算**，不跨 attempt 累加。理由不是"Python 的写缓冲会截断"
    （实测 ``with open()`` 异常退出会 flush，进程内两者一致），而是：
      * ``.part`` 的大多数来源是**上一个进程**（被 kill / 断电 / 宿主 terminate），
        那里根本没有内存中的 digest 可继承；
      * 唯一的进程内不一致来源是**写失败**（``ENOSPC`` 时 raw write 可能只落一部分），
        而那一档本来就不重试；
      * 重算让"文件是唯一真相"成立：不会出现"哈希算的是内存字节、盘上是另一份"。
    代价是每次重试多读一遍本地 ≤295 MB（SSD 秒级），远小于重新下 295 MB。
    """
    digest = hashlib.sha256()
    remaining = max(0, int(size))
    if remaining == 0:
        return digest
    with open(path, "rb") as fh:
        while remaining > 0:
            chunk = fh.read(min(CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest


def _stream_to_part(
    *,
    url: str,
    part: Path,
    open_fn: Callable[..., Any],
    release: ReleaseSpec,
    timeout: float,
    cancel: threading.Event | None,
    on_progress: Callable[[int, int | None], None] | None,
    resumed_from: int,
    context: str,
) -> tuple[int, Any]:
    """发**一次**请求，把响应体追加进 ``part``，返回 ``(received, digest)``。

    职责边界：只做一次尝试。网络类异常**原样抛出**（重试策略在调用方），语义类错误
    （大小不符 / 取消）直接抛 ``EngineDownloadFailed``（非重试档）。

    续传判定（三条，全部要满足，否则丢弃前缀重下）：
      1. 服务端回 ``206``（我们对 ``.part`` 长度发了 ``Range: bytes=<n>-``）；
      2. ``Content-Range`` 的起点 == 我们以为的前缀长度，且总长 == ``release.size``；
      3. ``Content-Length == release.size - n``（服务端给了就必须对）。

    ``sha256`` 与 ``size`` 的最终校验**不在这里**：这里只管"把字节拿到盘上"，
    校验仍然只有一处（:func:`atomic_download` 尾部），否则续传会悄悄绕过它。
    """
    expected_size = release.size
    existing = max(0, min(int(resumed_from), expected_size))

    def _open(range_from: int) -> Any:
        headers = {
            "User-Agent": USER_AGENT,
            # 禁掉压缩传输：否则 Content-Length 与文件字节数对不上，
            # 而我们校验的是**文件**的指纹。
            "Accept-Encoding": "identity",
        }
        if range_from > 0:
            headers["Range"] = f"bytes={range_from}-"
        return open_fn(urllib.request.Request(url, headers=headers), timeout=timeout)

    def _restart(reason: str, resp: Any) -> tuple[Any, int]:
        """丢弃前缀、重发不带 Range 的请求。"""
        _close_quietly(resp)
        logger.warning("%s；丢弃 .part 从头下载: %s", reason, part)
        _unlink_quietly(part)
        return _open(0), 0

    resp = _open(existing)
    try:
        if existing > 0:
            status = getattr(resp, "status", None)
            if status != 206:
                # 200 = 服务端不支持 Range（或代理改写了请求）；其它状态更不该拼接。
                resp, existing = _restart(f"服务端未回 206（status={status}）", resp)
            else:
                span = _parse_content_range(resp.headers.get("Content-Range"))
                if span is None or span[0] != existing or span[1] != expected_size:
                    resp, existing = _restart(f"Content-Range 不符（{span}）", resp)

        remaining = expected_size - existing
        declared = _content_length(getattr(resp, "headers", None))
        if declared is not None and declared != remaining:
            raise EngineDownloadFailed(
                url=url,
                target=part,
                kind=DownloadFailure.SIZE_MISMATCH,
                detail=(
                    f"Content-Length {declared} != 期望 {remaining}"
                    f"（已续 {existing} 字节；{context}）"
                ),
            )

        received = existing
        digest = _hash_prefix(part, existing)
        last_report = 0.0
        # "ab"：existing > 0 时追加；== 0 时创建（`_resumable_prefix` 已保证它不是链接）。
        with open(part, "ab") as out:
            while True:
                if cancel is not None and cancel.is_set():
                    raise EngineDownloadFailed(
                        url=url,
                        target=part,
                        kind=DownloadFailure.CANCELLED,
                        detail=f"用户取消（不是失败）（{context}）",
                    )
                buf = resp.read(CHUNK)
                if not buf:
                    break
                received += len(buf)
                if received > expected_size:
                    raise EngineDownloadFailed(
                        url=url,
                        target=part,
                        kind=DownloadFailure.SIZE_MISMATCH,
                        detail=(
                            f"响应字节超出期望大小（{expected_size}），已中止"
                            f"（已续 {existing} 字节；{context}）"
                        ),
                    )
                digest.update(buf)
                out.write(buf)
                if on_progress is not None:
                    now = time.monotonic()
                    if now - last_report >= PROGRESS_INTERVAL:
                        last_report = now
                        on_progress(received, expected_size)
            out.flush()
            os.fsync(out.fileno())  # 先落盘再改名：断电不产生"名字对内容空"
    finally:
        _close_quietly(resp)

    # 短读**由调用方判定**（`received != release.size`），这里不抛异常：本模块的运行期
    # raise 类型被 R17 钉死为那四个 `Engine*`，多一枚外来异常（如
    # `http.client.IncompleteRead`）就得写翻译层。而"要不要重试"本来就是控制流，
    # 不该借异常类型表达。
    return received, digest


def atomic_download(
    release: ReleaseSpec,
    dest: str | os.PathLike[str],
    expected_sha256: str | None = None,
    *,
    expected_size: int | None = None,
    on_progress: Callable[[int, int | None], None] | None = None,
    cancel: threading.Event | None = None,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = DOWNLOAD_TIMEOUT,
    use_env_proxy: bool = False,
) -> Path:
    """把 ``release`` 的归档下到 ``dest``，返回 ``dest``（**只在校验通过后存在**）。

    形状固定为 ``.part`` → 校验 → ``os.replace``：

    * 边下边算 sha256：不二次读盘（省 I/O，也避免"读完到算哈希之间被替换"的窗口）。
    * 大小双向卡：``> size`` 立刻早停（防磁盘炸弹），``< size`` 走 ``SIZE_MISMATCH``。
    * **清理只有一个出口**（末尾 ``finally``）：成功时 ``.part`` 已被 ``os.replace``
      吃掉 → ``unlink(missing_ok=True)`` 自动 no-op；取消 / 中断 / 异常走同一条路径。
      不要"``except`` 里删一次、``finally`` 里再删一次"——多处清理点必然有人漏改。
    * **取消不是失败**：抛 ``kind=CANCELLED``，service 层据此渲染"已暂停"
      （不标红、不计失败、状态落 ``ABSENT``）。取消**不动**已校验通过的旧 ``dest``。

    **重试与续传（④）**：

    * 最多 ``DOWNLOAD_ATTEMPTS`` 次；只重试 ``_is_retryable`` 认的那几类（超时 / 连接被断 /
      ``IncompleteRead`` 短读 / 5xx）。``4xx``、大小不符、哈希不符、白名单拒绝**不重试**
      —— 前三类重试无意义，最后一类是安全结论。
    * 退避 0.5 / 1.5 / 4 秒 + ≤20% 抖动；**退避期间可被取消打断**（分片睡）。
    * 每趟尝试都从 ``.part`` 现有长度**续传**（``Range`` + 206 校验），所以第 2/3 趟
      通常只补剩下那一段。服务端回 200 或 ``Content-Range`` 不符 → **丢弃 ``.part``
      从头下**（绝不拼接不同源的内容）。
    * 续传**不放松**校验：整包 sha256 + 大小仍然照做，失败照旧删 ``.part`` 报哈希不符。
    * 跨进程续传只发生在"上次被硬杀、``finally`` 没跑到"的情形；本趟调用最终失败仍会
      删 ``.part``（守住"失败不留垃圾"）。

    Args:
        release: 清单条目。URL / sha256 / size 全部来自它，**没有**单独传 URL 的参数——
            接口上不存在"地址"这个入参，就不存在"校验它"这件事。
        dest: 目标文件路径（通常 ``<engine_root>/<archive_name>``）。
        on_progress: ``(downloaded, total)``；``total`` 为 ``None`` 表示服务端没给长度。
        cancel: 协作式取消事件。检查点在每次 ``read()`` **之前**，所以最坏延迟
            = 一次 socket 读的 ``timeout``。
        opener: 仅用于测试注入（伪造 opener / 本地 ``http.server``）。
        timeout: **单次 ``read()``** 的超时（不是整包预算，见 ``DOWNLOAD_TIMEOUT``）。
        use_env_proxy: 是否尊重 ``HTTP(S)_PROXY``。
            **本基元默认 ``False``**（T11：默认把请求钉在直连上，P24 守这条）。
            产品层由 ``MaaRuntime(use_env_proxy=True)`` 显式传 ``True`` —— 尊重环境代理是
            多数客户端的默认行为，也是报告 ④ 的诉求；基元保守是安全姿势，两者不冲突。
        expected_sha256 / expected_size: **已废弃，只用于把旧写法变成可读的报错**。
            旧写法 ``atomic_download(url, dest, sha256, expected_size=…)`` 把"地址"和
            "期望值"当两个独立入参，等于允许调用方自己拼一组 (url, sha) —— 那正是
            我们要消灭的形态。现在只接受 ``ReleaseSpec``：URL 与 sha256 出自同一
            个常量表项，**结构上不可能不匹配**。

    Returns:
        校验通过的 ``dest``。

    Raises:
        EngineDownloadFailed: 网络 / 限流 / 资产消失 / 大小不符 / 磁盘满 / 写失败 / 取消 /
            入参形态不对（旧写法）。
        EngineHashMismatch: 内容与 pin 住的 sha256 不符（安全事件，``dest`` 与
            ``.part`` 都不留）。
    """
    target = Path(dest)

    if isinstance(release, str) or expected_sha256 is not None or expected_size is not None:
        raise EngineDownloadFailed(
            url=release.url if isinstance(release, ReleaseSpec) else str(release),
            target=target,
            kind=DownloadFailure.REJECTED_SCHEME,
            detail=(
                "atomic_download 的入参必须是 ReleaseSpec；"
                "旧写法 (url, dest, sha256, expected_size=…) 已废弃 —— "
                "URL 与哈希必须来自同一个常量表项，不允许分开传。"
            ),
        )

    url = release.url

    if not _path_usable(target):
        # 路径里有非法字符/保留名，交给 Python 抛 OSError 会变成 500，先自己拦住。
        raise EngineDownloadFailed(
            url=url,
            target=target,
            kind=DownloadFailure.WRITE_ERROR,
            detail=f"目标路径不可用: {target}",
        )

    _validate_url(url, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f"{target.name}.part")
    lock_path = target.with_name(f"{target.name}.lock")

    # 已存在且哈希正确 → 直接复用，不发一个字节（C13：opener 被调用即失败）。
    if _is_intact(target, release):
        logger.info("复用已校验的归档: %s", target)
        if on_progress is not None:
            on_progress(release.size, release.size)
        return target

    with _exclusive_lock(lock_path, url=url, target=target):
        # 双检：等锁期间另一个实例可能已经下完了。
        if _is_intact(target, release):
            return target
        if target.exists() or target.is_symlink():
            # 存在但哈希不对：按"不可信"处理，先删（§3.5）。
            logger.warning("删除哈希不符的旧归档: %s", target)
            _unlink_quietly(target)
        # 上次残留的 .part：**能续就续**。判据只有"短于期望大小、且不是链接"——内容
        # 对不对不在这里猜，由下载完的 sha256 兜底（续传不放松任何校验）。
        resumed_from = _resumable_prefix(part, release)
        if resumed_from:
            logger.info(
                "发现可续传的半包（%d/%d 字节），尝试 Range 续传: %s",
                resumed_from,
                release.size,
                part,
            )
            if on_progress is not None:
                # 不先报一次起点，UI 会以为从 0 开始、然后突然跳到 40%
                on_progress(resumed_from, release.size)

        # opener 只建一次：`_StrictRedirectHandler` 是**逐请求**复验的，复用同一份
        # 不会放松任何一跳的校验，但省掉 3 份 handler 实例。
        open_fn = (
            opener.open
            if opener is not None
            else _build_opener(use_env_proxy, target).open
        )
        attempt = 0
        received = 0
        digest: Any = hashlib.sha256()
        context = _dl_context(
            use_env_proxy=use_env_proxy,
            attempt=1,
            attempts=DOWNLOAD_ATTEMPTS,
            resumed_from=resumed_from,
        )
        try:
            while True:
                attempt += 1
                context = _dl_context(
                    use_env_proxy=use_env_proxy,
                    attempt=attempt,
                    attempts=DOWNLOAD_ATTEMPTS,
                    resumed_from=resumed_from,
                )
                failure = ""
                try:
                    received, digest = _stream_to_part(
                        url=url,
                        part=part,
                        open_fn=open_fn,
                        release=release,
                        timeout=timeout,
                        cancel=cancel,
                        on_progress=on_progress,
                        resumed_from=resumed_from,
                        context=context,
                    )
                    if received == release.size:
                        break
                    # **短读**：EOF 早于声明长度 = 断流，是最典型的中途断一次。
                    # 它走"重试"这条路，但用控制流表达（不抛外来异常，见 _stream_to_part
                    # 结尾的说明）；次数用尽后按老口径落 SIZE_MISMATCH。
                    if attempt >= DOWNLOAD_ATTEMPTS:
                        raise EngineDownloadFailed(
                            url=url,
                            target=target,
                            kind=DownloadFailure.SIZE_MISMATCH,
                            detail=(
                                f"大小不符: 收到 {received}, 期望 {release.size}"
                                f"（{context}）"
                            ),
                        )
                    failure = f"short read {received}/{release.size}"
                except (
                    TimeoutError,
                    ConnectionError,
                    http.client.IncompleteRead,
                    urllib.error.HTTPError,
                    urllib.error.URLError,
                    # ④：**中途**（`resp.read()`）的 TLS 失败此前无人拦，直落 `except OSError`
                    # 被报成 WRITE_ERROR 且不重试。这里只把它接进"重试判据"，能不能重试
                    # 仍由 `_is_retryable` 说（对端关流可重试 / 证书失败不可重试）。
                    ssl.SSLError,
                ) as exc:
                    # 重试判据只有一处（`_is_retryable`）：不可重试的立刻上抛，
                    # 由外层那几档 `except` 按老口径翻译成 kind。
                    if attempt >= DOWNLOAD_ATTEMPTS or not _is_retryable(exc):
                        raise
                    failure = f"{type(exc).__name__}: {exc}"

                delay = DOWNLOAD_BACKOFF[
                    min(attempt - 1, len(DOWNLOAD_BACKOFF) - 1)
                ] * (1.0 + random.uniform(0.0, DOWNLOAD_BACKOFF_JITTER))
                # 断点前移：这一趟已经落进 .part 的字节，下一趟直接续上，
                # 所以"第 2 次失败"往往只是补剩下那一小段。
                resumed_from = _resumable_prefix(part, release)
                logger.warning(
                    "download attempt %d/%d failed (%s); retrying in %.2fs (%s)",
                    attempt,
                    DOWNLOAD_ATTEMPTS,
                    failure,
                    delay,
                    context,
                )
                if not _backoff_sleep(delay, cancel):
                    raise EngineDownloadFailed(
                        url=url,
                        target=target,
                        kind=DownloadFailure.CANCELLED,
                        detail=f"用户取消（退避等待期间，不是失败）（{context}）",
                    ) from None

            actual = digest.hexdigest()
            want = _normalize_digest(release.sha256)
            if not want or not hmac.compare_digest(actual, want):
                # 内容不可信 → 连旧 dest 一起删（不能留一个"看起来能用"的旧版本
                # 让用户以为升级成功了）。
                # 续传可能让"前缀被污染"与"源站给了坏包"长得一样：这里用日志把
                # `resumed_from` 留下来（`EngineHashMismatch` 的字段集不归本模块改），
                # 下一次报障时能区分这两件事。
                logger.error(
                    "下载内容与 pin 住的 sha256 不符（%s）；本地 .part 已丢弃",
                    context,
                )
                _unlink_quietly(target)
                raise EngineHashMismatch(
                    archive=target,
                    expected=want or release.sha256,
                    actual=actual,
                    version=release.version,
                )

            os.replace(part, target)  # ← 成功标志：此后 part 已不存在
            if on_progress is not None:
                on_progress(received, received)
            return target

        except urllib.error.HTTPError as exc:  # 注意：HTTPError 是 URLError 子类，先拦
            if exc.code in (404, 410):
                kind = DownloadFailure.ASSET_GONE
            elif exc.code in (403, 429):
                kind = DownloadFailure.THROTTLED
            else:
                kind = DownloadFailure.NETWORK
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=kind,
                status=exc.code,
                detail=f"{getattr(exc, 'reason', '')}（{context}）",
            ) from exc
        except urllib.error.URLError as exc:  # DNS / 连接失败 / TLS
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=DownloadFailure.NETWORK,
                detail=f"{exc.reason}（{context}）",
            ) from exc
        except (TimeoutError, ConnectionError, http.client.IncompleteRead) as exc:
            # 重试耗尽后的**网络类**失败。必须单独成档：它们是 `OSError` 的子类
            # （`IncompleteRead` 不是），落到下面那档会被报成 `WRITE_ERROR`
            # —— 用户会去查磁盘权限，而真因是断流。
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=DownloadFailure.NETWORK,
                detail=f"{type(exc).__name__}: {exc}（{context}）",
            ) from exc
        except ssl.SSLError as exc:
            # ④：TLS 层失败。必须**在** ``except OSError`` 之前 —— ``ssl.SSLError`` 是
            # ``OSError`` 子类，落进那一档会被写成 `WRITE_ERROR`（用户被推去查磁盘权限），
            # 而它从来不是本地写盘问题。
            #
            # kind 仍落 `NETWORK`（与握手期同一事件的 ``URLError`` 分支保持一致：
            # 同一个证书问题不该因为"发生在握手还是读流中"换一个错误档），但 detail
            # 里带**稳定标记** `tls=cert_verify` / `tls=interrupted`：
            # 前者是安全结论（**没有**重试过），后者是抖动（已重试到上限）。
            if _is_tls_cert_failure(exc):
                tls_marker = "tls=cert_verify（安全结论，不重试）"
            elif _is_tls_interruption(exc):
                tls_marker = "tls=interrupted（已重试到上限）"
            else:
                tls_marker = "tls=error"
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=DownloadFailure.NETWORK,
                detail=f"{tls_marker}: {type(exc).__name__}: {exc}（{context}）",
            ) from exc
        except OSError as exc:
            # 裸 OSError 绝不许逃出本模块：runtime 只 except EngineError，
            # 裸异常会穿透成 500。ENOSPC 单独成档（"清磁盘" ≠ "改权限"）。
            kind = (
                DownloadFailure.NO_SPACE
                if exc.errno == errno.ENOSPC
                else DownloadFailure.WRITE_ERROR
            )
            raise EngineDownloadFailed(
                url=url,
                target=target,
                kind=kind,
                # 只有 NO_SPACE 才带容量数字：EACCES/EROFS 是权限问题，
                # 给它写"还剩多少 MB"会把人引去清磁盘（错误的自救方向）。
                detail=(
                    _io_failure_detail(
                        target.parent,
                        exc,
                        need_bytes=release.size,
                        with_capacity=kind is DownloadFailure.NO_SPACE,
                    )
                    + f"（{context}）"
                ),
            ) from exc
        finally:
            # 唯一清理点。成功时 part 已被 os.replace 吃掉 → no-op；
            # 其余所有路径（含 CancelledError / KeyboardInterrupt）都删干净。
            #
            # 注意这一句的**边界**：`.part` 只在一趟调用的重试之间保留，最终失败会删。
            # 跨进程续传靠的是"上次被硬杀（宿主 terminate / 断电）时 finally 没跑"，
            # 那种残留才会在下次 `_resumable_prefix` 里被认出来。这样做是为了守住
            # "失败不留垃圾"（P17/P25 的口径），同时不放弃"断一次不用从头下"。
            part.unlink(missing_ok=True)


def _content_length(headers: Any) -> int | None:
    if headers is None:
        return None
    try:
        raw = headers.get("Content-Length")
    except AttributeError:
        return None
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _close_quietly(resp: Any) -> None:
    close = getattr(resp, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - 关闭失败不该盖住真正的失败原因
            logger.debug("关闭响应失败", exc_info=True)


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("删除失败（可能是被占用）: %s", path, exc_info=True)


def _to_mb(value: int | float) -> int:
    """字节 → MB（截断，不作四舍五入）。"""
    return int(value // (1024 * 1024))


def _io_failure_detail(
    base: Path,
    exc: OSError,
    *,
    need_bytes: int = 0,
    with_capacity: bool,
) -> str:
    """把 ``OSError`` 变成能指导用户动作的 ``detail``。

    规则（R09 / §4.3）：

    * **``NO_SPACE`` 必须带真实探测到的容量**：``shutil.disk_usage`` 读 ``base`` 所在卷，
      写成 ``free=…MB total=…MB need≈…MB``。用户看到"磁盘满"却不知道要清 200 MB
      还是 2 GB，最后往往被推去重下一个 295 MB 的包 —— 这条就是为此存在的。
    * **探测失败就不写数字**（保留原始 errno 文本）。**绝不填 0，也绝不估算**：
      一个错的数字比没有数字更糟，它会让用户按 0 MB 的缺口去清盘，然后再次失败。
    * **``WRITE_ERROR`` / ``EACCES`` / ``EROFS`` 不加容量数字**：那是权限/只读问题，
      给它看"还剩多少 MB"会把人引向错误的自救动作。这类只回原始错误。

    Args:
        base: 用来探测容量的路径（通常是**已存在**的父目录）。
        exc: 原始 ``OSError``。
        need_bytes: 本次大概需要写多少字节；``0`` 表示"预检没跑到"。
        with_capacity: 是否允许带容量数字（只有 ``NO_SPACE`` 为真）。
    """
    raw = str(exc) or type(exc).__name__
    if not with_capacity:
        return raw

    probe = Path(base)
    # 父目录理论上已存在；万一被并发删掉，向上找第一个存在的祖先再探测，
    # 而不是直接放弃（放弃会让这条 detail 退化成"没有数字"）。
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        logger.warning("disk_usage 探测失败，detail 不带容量数字: %s", probe, exc_info=True)
        return raw

    need = max(PROVISION_PEAK_BYTES, int(need_bytes or 0))
    return (
        f"free={_to_mb(usage.free)}MB total={_to_mb(usage.total)}MB "
        f"need≈{_to_mb(need)}MB (原错误: {raw})"
    )


def _long_path_hint(exc: BaseException, target: Path) -> str:
    """Windows 长路径（>260）的**诊断后缀**（不是修复）。

    为什么不修：要真支持得给每个落盘路径加长路径前缀，那会关掉 Win32 的路径规范化
    （尾点、短名、`..` 全部原样落到 API），正好和 ``_check_part`` 那套判据打架；而且
    失败形态是**响亮的** ``WRITE_ERROR``、不损坏任何已有文件。所以本轮只做"让用户
    知道自己撞的是哪堵墙"，把"要不要真支持"留给有真机数据之后的决定。

    判据刻意收窄成两条"能站得住"的：``winerror == 206``（``ERROR_FILENAME_EXCED_RANGE``，
    语义唯一就是名字太长）或路径长度 ≥230（启发式：260 上限减去 ``.unpacking-<12 hex>``
    这类追加段）。**不把 ``winerror == 3`` 算进来**：``ERROR_PATH_NOT_FOUND`` 在
    "父目录没了"和"路径太长"上都会出现，拿它去提示长路径等于给用户指错自救方向。
    """
    if os.name != "nt":
        return ""
    text = str(target)
    winerror = getattr(exc, "winerror", None)
    if winerror != 206 and len(text) < 230:
        return ""
    tail = "把宿主数据目录移到更浅的位置再试。本插件不改写长路径前缀"
    if len(text) >= 230:
        return f"（疑似路径过长：目标路径 {len(text)} 字符，接近 Windows 260 上限；{tail}）"
    # 路径看起来不长、但系统明确报了"文件名超长"：不编字符数，只报错误码事实。
    return f"（疑似路径过长：系统报了文件名超长（winerror=206）；{tail}）"


def _path_usable(path: Path) -> bool:
    """粗校验目标路径可用（不替代 OS，只拦"一定会炸"的形态）。"""
    try:
        text = str(path)
    except Exception:  # noqa: BLE001
        return False
    return bool(text) and "\x00" not in text


# ---------------------------------------------------------------------------
# 3) 解压
# ---------------------------------------------------------------------------
DEFAULT_REL_SUBTREES: Final[tuple[str, ...]] = ("", "bin", "lib")
"""核心库候选子树。``""`` = 归档根（真实包就是这样：没有 ``MAA/`` 包裹层）。"""

# 这里**故意没有** `_DEFAULT_LAYOUT`（历史见 `safe_extract` 内的注释）：
# 曾经有一个"未收到 release 时的默认布局视图"，它只降级诊断字段、候选子树与真实
# 条目一致，看起来无害。但它让 `safe_extract(archive, dest)` 这种**两参调用**可以
# 正常跑完，于是 `runtime.unpack()` 把版本 / `core_hint` 比对**静默地等于没做**，
# 而且没有任何一条用例会因此变红。现在第三个参数没有默认值：漏传就是调用点
# `TypeError`，问题在开发期就暴露，而不是变成线上"解压成功但引擎加载不上"。


def safe_extract(
    archive: str | os.PathLike[str],
    dest: str | os.PathLike[str],
    release: ReleaseSpec,
) -> ExtractResult:
    """把 ``archive`` 安全解压到 ``dest``（``dest`` 必须不存在）。

    四道闸，顺序不可换：

    1. **穿越档校验**（对**所有**条目，含被排除的）：拒绝空名/NUL、反斜杠、绝对路径、
       盘符、``..``、层级与总长超限、符号链接条目、加密条目。这一步必须跑在"排除"
       之前，否则 ``externals/../../evil.dll`` 会被"排除 externals"静默跳过——
       攻击样本在测试里永远看不见（A15 / P11）。
    2. **硬排除**：``externals/**``、``MAA.exe``、``*.pdb``。
    3. **白名单放行**：``resource/**``、归档根目录文件、``bin/**``、``lib/**``。
       其余计入 ``skipped``（合法、只是不需要）。**``skipped`` 只装"正常跳过"**，
       被拒绝的条目一律抛异常，绝不混进去——否则安全事件会伪装成"跳过了些无关文件"。
    4. **严格档校验**（只对**真正落盘**的条目）：非法字符（含 NTFS ADS 冒号）、
       控制字符、Windows 保留名、尾点/尾空格、单段超长。这些规则唯一的用途是防
       "Windows 把 ``a.`` 规范化成 ``a``，两个名字绕成同一落点"——对从不写出的
       ``externals/**`` 没有意义，却能把一个真实上游包判成"安全事件"（⑫）。

    Args:
        archive: 已通过 sha256 校验的 zip。
        dest: 目标目录，**必须不存在**（`exist_ok=False`）。绝不与已有目录合并：
            "预放 dest 为链接"是唯一能被这条挡住的攻击。
        release: 清单条目，提供 ``rel_subtrees`` / ``core_hint`` / 版本比对依据。
            **必填（没有默认值）**：漏传在调用点就是 ``TypeError``。曾经它可以省略，
            代价是"没有版本比对"这种退化**不会让任何用例变红**——只会让线上多一类
            "解压成功但加载不上"的谜案。

    Returns:
        :class:`ExtractResult`。``dest`` / ``core_lib`` / ``resource_dir`` 都是已 resolve
        的绝对路径，即使调用方经 Windows 短名或父目录软链指定 ``dest`` 也不例外。

    Raises:
        EngineUnpackFailed: 包损坏 / 条目不安全 / 超上限 / 实际字节与声明不符 /
            磁盘满 / 写失败。
        EngineLayoutInvalid: 布局不符（缺 ``resource/``、核心库 0 命中或多命中）。
    """
    zp = Path(archive)
    destp = Path(dest)

    # 关于 `release`：它是**必填参数**，这里**没有** `if release is None: raise ...`
    # 这样的分支，理由有两条，都是被实测逼出来的：
    #
    # 1. 历史：本函数曾允许 `release=None` 并退化成 `_DEFAULT_LAYOUT`，于是
    #    `runtime.unpack()` 把 extractor 按两参调用时"谁也没发现 release 丢了"——
    #    校验那道比对（版本 / core_hint）静默地等于没做。失败的表现是"解压成功但
    #    引擎加载不上"，排查方向会被完全带偏。
    # 2. R17 把"运行期 raise 的类型"钉死为那四个 `Engine*`，豁免面只有两个导入期
    #    自检函数。而"调用方漏传清单条目"是**我们自己的契约违例**，不是用户可遭遇的
    #    运行期故障：给它挑任何一个 `UnpackFailure` 档位都是在撒谎（说"包损坏"或
    #    "写失败"会把排查方向指错），所以正确的做法不是"换一种异常"，而是**让这条
    #    路径不存在**——参数必填，漏传在调用点就是 `TypeError`，开发期立刻暴露。
    #
    # 也**不用** `assert`：`python -O` 会把整条剥掉，安全相关的不变量不接受
    # "被一个优化开关关掉"。必填参数是解释器层面的约束，`-O` 拿不掉。

    if destp.exists() or destp.is_symlink() or _is_junction(destp):
        raise EngineUnpackFailed(
            archive=zp,
            target_dir=destp,
            kind=UnpackFailure.WRITE_ERROR,
            detail="解压目标已存在（拒绝与已有目录合并）",
        )

    # 必须先按原始路径拒绝预置链接，再 resolve：反过来的话，指向不存在目标的
    # 断链会被解析成普通路径，绕过上面的安全检查。这里归一化的是父目录里的
    # 短名/软链，让 dest、core_lib、resource_dir 对外保持同一种路径形态。
    destp = destp.resolve()
    destp.parent.mkdir(parents=True, exist_ok=True)
    created_root = False
    # 供 `except` 分支算"还需要多少空间"：预检没跑完就 ENOSPC 时它是 0，
    # 于是 detail 里的 need 退回峰值口径（不是编一个数，见 `_io_failure_detail`）。
    declared_selected = 0
    try:
        destp.mkdir(parents=False, exist_ok=False)  # 原子占位：已存在则 FileExistsError
        created_root = True
        if os.name != "nt":
            # T8 的一半：解压目录只给当前用户（Windows 上无对应语义，由宿主 ACL 负责）。
            os.chmod(destp, 0o700)
        dest_real = os.path.realpath(destp)

        with zipfile.ZipFile(zp) as zf:
            infos = zf.infolist()
            zip_size = max(1, zp.stat().st_size)

            # ---- 静态预检：体积/条目上限 + 名称校验（早失败，不落盘） ----
            if len(infos) > MAX_ENTRIES:
                raise EngineUnpackFailed(
                    archive=zp,
                    target_dir=destp,
                    kind=UnpackFailure.LIMIT_EXCEEDED,
                    detail=f"条目数 {len(infos)} > {MAX_ENTRIES}",
                )

            declared_total = 0
            declared_selected = 0
            for info in infos:
                if info.flag_bits & 0x1:
                    raise EngineUnpackFailed(
                        archive=zp,
                        target_dir=destp,
                        kind=UnpackFailure.UNSAFE_MEMBER,
                        member=info.filename,
                        detail="拒绝加密条目",
                    )
                if _is_unsafe_mode(info):
                    raise EngineUnpackFailed(
                        archive=zp,
                        target_dir=destp,
                        kind=UnpackFailure.UNSAFE_MEMBER,
                        member=info.filename,
                        detail="拒绝符号链接/特殊文件条目",
                    )
                parts = _normalize_member(info.filename, zp, destp)
                declared_total += info.file_size
                if _is_excluded(parts):
                    continue
                if not _is_included(parts):
                    continue
                # 严格档**只对真正落盘的条目**：保留名/尾点/非法字符这些规则存在的
                # 唯一理由是"落盘时会被 NTFS 规范化成另一个名字"，对一个从不写出的
                # `externals/**` 条目没有任何安全收益，却能让整包被判成安全事件。
                _check_member_name(info.filename, zp, destp)
                if info.is_dir():
                    continue
                if info.file_size > MAX_SINGLE_FILE:
                    raise EngineUnpackFailed(
                        archive=zp,
                        target_dir=destp,
                        kind=UnpackFailure.LIMIT_EXCEEDED,
                        member=info.filename,
                        detail=f"单文件 {info.file_size} > {MAX_SINGLE_FILE}",
                    )
                declared_selected += info.file_size

            # 上限按**要落盘的字节**算，而不是全包声明量：`externals/` 被排除，
            # 把它算进来会让真实包（295 MB zip）在预检阶段被误判成 zip bomb。
            if declared_selected > MAX_TOTAL_UNCOMPRESSED:
                raise EngineUnpackFailed(
                    archive=zp,
                    target_dir=destp,
                    kind=UnpackFailure.LIMIT_EXCEEDED,
                    detail=f"待解压总量 {declared_selected} > {MAX_TOTAL_UNCOMPRESSED}",
                )
            if declared_selected / zip_size > MAX_COMPRESSION_RATIO:
                raise EngineUnpackFailed(
                    archive=zp,
                    target_dir=destp,
                    kind=UnpackFailure.LIMIT_EXCEEDED,
                    detail=(
                        f"压缩比 {declared_selected / zip_size:.1f}x > "
                        f"{MAX_COMPRESSION_RATIO}x（疑似 zip bomb）"
                    ),
                )

            # ---- 逐条目写出：真实字节二次计数 ----
            selected = skipped = excluded = 0
            skipped_sample: list[str] = []
            excluded_sample: list[str] = []
            written_total = 0

            for info in infos:
                # 二次校验：防 TOCTOU。穿越档对**所有**条目照旧跑一遍（顺序与预检一致：
                # 穿越校验先于排除），严格档只对真正落盘的条目跑（见预检处的说明）。
                parts = _normalize_member(info.filename, zp, destp)
                if _is_excluded(parts):
                    if not info.is_dir():
                        excluded += 1
                        if len(excluded_sample) < 8:
                            excluded_sample.append(info.filename)
                    continue
                if not _is_included(parts):
                    if not info.is_dir():
                        skipped += 1
                        if len(skipped_sample) < 8:
                            skipped_sample.append(info.filename)
                    continue

                _check_member_name(info.filename, zp, destp)

                if info.is_dir():
                    _ensure_dir_no_symlink(
                        destp, parts, dest_real, zp, destp
                    )
                    continue

                parent = _ensure_dir_no_symlink(
                    destp, parts[:-1], dest_real, zp, destp
                )
                target = parent / parts[-1]
                if target.is_symlink() or _is_junction(target):
                    raise EngineUnpackFailed(
                        archive=zp,
                        target_dir=destp,
                        kind=UnpackFailure.UNSAFE_MEMBER,
                        member=info.filename,
                        detail="落点已是链接（疑似 TOCTOU 换向）",
                    )

                written_here = 0
                try:
                    with zf.open(info) as src, open(target, "xb") as out:
                        while True:
                            buf = src.read(CHUNK)
                            if not buf:
                                break
                            written_here += len(buf)
                            written_total += len(buf)
                            if written_here > MAX_SINGLE_FILE:
                                raise EngineUnpackFailed(
                                    archive=zp,
                                    target_dir=destp,
                                    kind=UnpackFailure.LIMIT_EXCEEDED,
                                    member=info.filename,
                                    detail="写出字节超单文件上限",
                                )
                            if written_here > info.file_size * (
                                1 + MAX_SIZE_DRIFT
                            ) + CHUNK:
                                raise EngineUnpackFailed(
                                    archive=zp,
                                    target_dir=destp,
                                    kind=UnpackFailure.SIZE_DRIFT,
                                    member=info.filename,
                                    detail="写出字节超限（声明值与实际不符）",
                                )
                            out.write(buf)
                except (zipfile.BadZipFile, zlib.error) as exc:
                    raise EngineUnpackFailed(
                        archive=zp,
                        target_dir=destp,
                        kind=UnpackFailure.BAD_ARCHIVE,
                        member=info.filename,
                        detail=f"读取条目失败: {exc}",
                    ) from exc

                selected += 1
                # 仅在 POSIX 上还原可执行位；Windows 忽略。
                if os.name != "nt":
                    mode = (info.external_attr >> 16) & 0o777
                    if mode & 0o111:
                        os.chmod(target, 0o755)

            # ---- 布局断言：不能"什么都没解出来还报成功" ----
            if selected == 0:
                raise EngineLayoutInvalid(
                    root=destp,
                    missing=["<白名单未命中任何条目>"],
                    found=[],
                )
            resource_dir = destp / "resource"
            if _is_link(resource_dir) or not resource_dir.is_dir():
                raise EngineLayoutInvalid(
                    root=destp, missing=["resource/"], found=[]
                )
            if (destp / "externals").exists():
                # 硬排除被改坏的硬信号：宁可失败，也不要"悄悄解出了几百 MB"。
                raise EngineLayoutInvalid(
                    root=destp, missing=["<externals 不应被解出>"], found=[]
                )

            core_lib = _locate_core(destp, release)

            if (
                declared_selected
                and abs(written_total - declared_selected) > declared_selected * MAX_SIZE_DRIFT
            ):
                raise EngineUnpackFailed(
                    archive=zp,
                    target_dir=destp,
                    kind=UnpackFailure.SIZE_DRIFT,
                    detail=(
                        f"解压字节与声明不符: 声明 {declared_selected} "
                        f"实际 {written_total}"
                    ),
                )

        logger.info(
            "解压完成: selected=%d skipped=%d excluded=%d bytes=%d",
            selected,
            skipped,
            excluded,
            written_total,
        )
        return ExtractResult(
            dest=destp,
            core_lib=core_lib,
            resource_dir=resource_dir,
            selected=selected,
            skipped=skipped,
            excluded=excluded,
            skipped_sample=tuple(skipped_sample),
            excluded_sample=tuple(excluded_sample),
            written_bytes=written_total,
        )

    except BaseException as exc:
        # 清理只有这一个出口（成功时已经 return，走不到这里）。
        if created_root:
            shutil.rmtree(destp, ignore_errors=True)
        if isinstance(exc, (zipfile.BadZipFile, zlib.error)):
            raise EngineUnpackFailed(
                archive=zp,
                target_dir=destp,
                kind=UnpackFailure.BAD_ARCHIVE,
                detail=f"不是合法的 zip: {exc}",
            ) from exc
        if isinstance(exc, OSError):
            # 裸 OSError 不许逃出本模块。先判 ENOSPC，再兜 WRITE_ERROR：
            # 混成一档就会出现"磁盘满了让用户去重下 295 MB"。
            kind = (
                UnpackFailure.NO_SPACE
                if exc.errno == errno.ENOSPC
                else UnpackFailure.WRITE_ERROR
            )
            detail = _io_failure_detail(
                destp.parent,
                exc,
                need_bytes=declared_selected,
                with_capacity=kind is UnpackFailure.NO_SPACE,
            )
            # 长路径不修，但必须能认出来：否则用户只看到一句"拒绝访问"，
            # 而真正的动作是"把数据目录挪浅一点"（见 _long_path_hint）。
            detail += _long_path_hint(exc, destp)
            raise EngineUnpackFailed(
                archive=zp,
                target_dir=destp,
                kind=kind,
                # 只有 NO_SPACE 带容量数字（权限错误给容量 = 指错自救方向）。
                detail=detail,
            ) from exc
        raise


def _locate_core(dest: Path, release: ReleaseSpec) -> Path:
    """按磁盘事实定位核心库：**必须唯一命中**。

    候选位置限定为 ``release.rel_subtrees``（``root/``、``root/bin/``、
    ``root/lib/``）。0 个 → missing 带出 ``core_hint``；>1 个 → ``missing=()``
    且 ``found`` 全量带出。**绝不"挑第一个"**：猜错时用户只会看到"加载失败"，
    永远想不到是解压出了两份。``missing`` 是否为空就是"缺东西"与"有歧义"的判据，
    文案层靠它区分两种完全不同的自救动作。
    """
    candidates: set[Path] = set()
    for subtree in release.rel_subtrees:
        base = dest if not subtree else dest / subtree
        if _is_link(base) or not base.is_dir():
            continue
        for name in CORE_BASENAMES:
            hit = base / name
            if hit.is_file() and not _is_link(hit):
                candidates.add(hit.resolve())

    if len(candidates) != 1:
        raise EngineLayoutInvalid(
            root=dest,
            missing=[] if candidates else [release.core_hint],
            found=sorted(str(p) for p in candidates),
        )
    return next(iter(candidates))


# ---------------------------------------------------------------------------
# 路径 / 条目校验（解压的安全核心）
# ---------------------------------------------------------------------------
def _normalize_member(
    name: str, archive: Path, target_dir: Path
) -> tuple[str, ...]:
    """**穿越档**：把条目名规范化成 ``parts``，任何"落点不由包决定"的名字都拒绝。

    这一档对**所有**条目都要跑，包括从不落盘的 ``externals/**`` —— 因为它防的是
    "解压写到 dest 之外"，而 `externals/../../evil.dll` 这种名字一旦被"排除 externals"
    静默跳过，攻击样本在测试里就永远看不见（A15 / P11 就是这条）。

    这里**不做"修正后继续"**：任何需要修正的名字都直接拒绝。因为"修一下还能用"
    意味着实现里存在一条"攻击者能控制落点"的代码路径，而这条路径平时不执行、
    只在被攻击时执行——它永远得不到足够的测试。

    刻意**不抽工厂函数**：``raise EngineUnpackFailed(...)`` 逐处直写，这样
    ``tests`` 的 AST 不变量（R17）能看见每个 raise 的类型。

    与 :func:`_check_member_name` 的分工（⑫）：本档只管"会不会跑到外面去"，
    保留名/尾点/非法字符那些**只在落盘时才有意义**的规则留在严格档 —— 对
    ``externals/`` 的 20 万条目跑严格档，换来的唯一结果是有机会把一个真实上游包
    判成"安全事件"（用户看到"别用它"，且重下无效）。
    """
    if not name or "\x00" in name:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="空名字或含 NUL",
        )
    if "\\" in name:
        # 不把 `\` 规范化成 `/`：Windows API 会把它当分隔符，两边理解不一致就是穿越。
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="含反斜杠（拒绝而非规范化）",
        )
    if name.startswith("/"):
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="绝对路径",
        )
    if len(name) >= 2 and name[1] == ":":
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="含盘符",
        )
    if len(name) > MAX_PATH_LENGTH:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="条目名过长",
        )

    parts = tuple(p for p in name.split("/") if p not in ("", "."))
    if not parts:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail="规范化后为空",
        )
    if len(parts) > MAX_PATH_PARTS:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=name,
            detail=f"层级过深（>{MAX_PATH_PARTS}）",
        )
    for part in parts:
        if part == "..":
            raise EngineUnpackFailed(
                archive=archive,
                target_dir=target_dir,
                kind=UnpackFailure.UNSAFE_MEMBER,
                member=name,
                detail="含 .. 路径段",
            )
    return parts


def _check_member_name(
    name: str, archive: Path, target_dir: Path
) -> tuple[str, ...]:
    """**严格档** = 穿越档 + 逐段名规则；只对**真正落盘**的条目调用。

    逐段规则（``_check_part``）全部服务于同一件事：Windows 会把 ``a.`` / ``a `` /
    ``CON`` / ``a:b`` 规范化成**另一个名字**，于是"先校验名字、再写盘"可以被两个
    不同名字绕成同一落点。所以它们必须在校验之后、写盘之前生效 —— 这也正是它们
    只对落盘条目有意义的原因。

    返回值与 :func:`_normalize_member` 相同（同一份 ``parts``），调用点不必关心
    走的是哪一档，只按"要不要落盘"选择调哪个。
    """
    parts = _normalize_member(name, archive, target_dir)
    for part in parts:
        _check_part(part, name, archive, target_dir)
    return parts


def _check_part(part: str, full: str, archive: Path, target_dir: Path) -> None:
    """单段名校验：非法字符 / 尾点尾空格 / Windows 保留名 / 超长。"""
    if len(part) > MAX_PART_LENGTH:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=full,
            detail=f"路径段过长: {part[:32]}…",
        )
    if any(ch in _BAD_NAME_CHARS for ch in part):
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=full,
            detail=f"非法字符（含 NTFS ADS 冒号）: {part!r}",
        )
    if any(ord(ch) < 0x20 for ch in part):
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=full,
            detail="含控制字符",
        )
    if part.endswith(" ") or part.endswith("."):
        # Windows 会静默去掉尾点/尾空格：`a.` 与 `a` 落到同一个文件，
        # 于是"先校验名字再写盘"可以被两个不同名字绕成同一落点。
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=full,
            detail="路径段以点或空格结尾",
        )
    stem = part.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=full,
            detail=f"Windows 保留名: {part!r}",
        )


def _is_unsafe_mode(info: zipfile.ZipInfo) -> bool:
    """拒绝符号链接 / 设备 / FIFO 条目（``external_attr`` 高 16 位是 unix mode）。"""
    mode = info.external_attr >> 16
    if not mode:
        return False
    if stat.S_ISLNK(mode):
        return True
    return bool(
        stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISSOCK(mode)
    )


def _is_excluded(parts: tuple[str, ...]) -> bool:
    """硬排除：``externals/**`` + ``MAA.exe`` + ``*.pdb``（按 basename，大小写不敏感）。

    **排除不是安全机制**：它只缩落盘面。安全来自 :func:`_normalize_member`
    （穿越档，对**所有**条目先跑）与 :func:`_check_member_name`（严格档，只对
    落盘条目后跑）。所以本函数永远夹在两档之间：**穿越档之后、严格档之前**。
    """
    if parts[0].lower() in _EXCLUDED_PREFIXES_LOWER:
        return True
    base = parts[-1].lower()
    return any(fnmatch.fnmatch(base, pattern) for pattern in _EXCLUDED_GLOBS_LOWER)


def _is_included(parts: tuple[str, ...]) -> bool:
    """白名单：``resource/**`` + 归档根文件 + ``bin/**`` / ``lib/**``。"""
    head = parts[0].lower()
    if head in INCLUDED_PREFIXES or head in INCLUDED_FALLBACK_PREFIXES:
        return True
    return len(parts) == 1  # 归档根目录下的散文件（真实包就是这样：无 MAA/ 包裹层）


def _is_link(path: Path) -> bool:
    """符号链接**或** junction。

    Windows 上 ``Path.is_symlink()`` 对目录 junction 返回 ``False``（3.12 之前），
    而 junction 同样能把落点换到任意目录。``os.path.isjunction`` 在 3.12+ 才有，
    所以用 ``getattr`` 探测，不写版本分支。
    """
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


_is_junction = _is_link  # 别名：语义上"是链接类对象"，避免调用点各写一遍


def _ensure_dir_no_symlink(
    base: Path,
    rel_parts: tuple[str, ...],
    dest_real: str,
    archive: Path,
    target_dir: Path,
) -> Path:
    """逐级创建目录，**每一级都拒绝链接**，并断言最终落点仍在 ``dest`` 内。

    为什么不能用 ``mkdir(parents=True, exist_ok=True)``：它**会穿过**已存在的
    目录链接/junction —— 同机进程只要在解压窗口内把 ``resource/`` 换成指向
    ``C:\\Windows\\System32`` 的链接，后续写入就落到系统目录（T15）。这是本地
    提权/持久化的经典形态，而且不需要任何"恶意 zip"。
    """
    cur = base
    for part in rel_parts:
        cur = cur / part
        if _is_link(cur):
            raise EngineUnpackFailed(
                archive=archive,
                target_dir=target_dir,
                kind=UnpackFailure.UNSAFE_MEMBER,
                member="/".join(rel_parts),
                detail=f"目录组件是链接（疑似 TOCTOU 换向）: {cur}",
            )
        if cur.exists():
            if not cur.is_dir():
                raise EngineUnpackFailed(
                    archive=archive,
                    target_dir=target_dir,
                    kind=UnpackFailure.WRITE_ERROR,
                    member="/".join(rel_parts),
                    detail=f"同名路径不是目录: {cur}",
                )
        else:
            try:
                cur.mkdir()
            except FileExistsError:
                # 竞态：有人抢先建了（可能是链接）。**不允许**"建不上就当作已存在"
                # 直接放行 —— 重新做一遍链接与目录检查。
                if _is_link(cur) or not cur.is_dir():
                    raise EngineUnpackFailed(
                        archive=archive,
                        target_dir=target_dir,
                        kind=UnpackFailure.UNSAFE_MEMBER,
                        member="/".join(rel_parts),
                        detail="目录创建竞态：落点变成链接/非目录",
                    ) from None
    _ensure_contained(cur, dest_real, archive, target_dir, "/".join(rel_parts))
    return cur


def _ensure_contained(
    path: Path,
    dest_real: str,
    archive: Path,
    target_dir: Path,
    member: str,
) -> None:
    """realpath 前缀断言：``path`` 解析后必须仍在 ``dest_real`` 之内。

    ``_check_member_name`` 已经挡掉 ``..`` / 绝对路径，这里是**第三道**：
    万一将来有人加了"规范化"或"修正"逻辑，或某个平台的路径语义和 POSIX 不同，
    这一条还能兜住。用 ``commonpath`` 而不是 ``str.startswith``：后者会被
    ``dest-evil/`` 这类同前缀目录绕过。
    """
    root = os.path.normcase(os.path.realpath(dest_real))
    try:
        real = os.path.normcase(os.path.realpath(path))
        common = os.path.commonpath([root, real])
    except (OSError, ValueError) as exc:  # 跨盘符 / 不可解析 → 一律视为逃逸
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=member,
            detail=f"路径无法解析为同一卷: {path}（{exc}）",
        ) from exc
    if common != root:
        raise EngineUnpackFailed(
            archive=archive,
            target_dir=target_dir,
            kind=UnpackFailure.UNSAFE_MEMBER,
            member=member,
            detail=f"落点逃逸 dest: {path}",
        )


# ---------------------------------------------------------------------------
# 导入期自检：把"注释里的承诺"变成"导入就炸"的约束
# ---------------------------------------------------------------------------
def _assert_release_table() -> None:
    """清单表自检：URL 形态、哈希格式、size、平台键一致。

    放在导入期而不是测试里：常量表是全信任根，写坏一行等于把校验关掉。
    宁可让插件启动失败（开发期立刻发现），也不要带着一个"看起来在跑"的错表上线。
    """
    if not KNOWN_RELEASES:
        raise RuntimeError("KNOWN_RELEASES 为空：v1 至少要有 windows-x64 一项")
    for key, release in KNOWN_RELEASES.items():
        if release.platform != key:
            raise RuntimeError(f"KNOWN_RELEASES[{key!r}].platform 不一致: {release.platform!r}")
        if "/releases/latest" in release.url or "/releases/download/" not in release.url:
            raise RuntimeError(
                f"KNOWN_RELEASES[{key!r}].url 必须是版本化直链（禁止 latest）: {release.url}"
            )
        if _normalize_digest(release.sha256) != release.sha256:
            raise RuntimeError(f"KNOWN_RELEASES[{key!r}].sha256 不是 64 位小写 hex")
        if release.size <= 0:
            raise RuntimeError(f"KNOWN_RELEASES[{key!r}].size 必须为正")
        if "api.github.com" in release.url:
            raise RuntimeError("禁止在运行时访问 api.github.com")
        try:
            _validate_url(release.url, Path(release.archive_name or "<archive>"))
        except EngineDownloadFailed as exc:
            raise RuntimeError(
                f"KNOWN_RELEASES[{key!r}].url 未通过白名单校验: {exc.context.get('detail')}"
            ) from exc
        for subtree in release.rel_subtrees:
            if subtree.startswith(("/", "\\")) or ".." in subtree.split("/"):
                raise RuntimeError(f"KNOWN_RELEASES[{key!r}].rel_subtrees 非法: {subtree!r}")


_DOWNLOAD_KINDS_RAISED: Final[frozenset[DownloadFailure]] = frozenset({
    DownloadFailure.NETWORK,
    DownloadFailure.THROTTLED,
    DownloadFailure.ASSET_GONE,
    DownloadFailure.SIZE_MISMATCH,
    DownloadFailure.NO_SPACE,
    DownloadFailure.REJECTED_SCHEME,
    DownloadFailure.WRITE_ERROR,
    DownloadFailure.CANCELLED,
})
_UNPACK_KINDS_RAISED: Final[frozenset[UnpackFailure]] = frozenset({
    UnpackFailure.BAD_ARCHIVE,
    UnpackFailure.UNSAFE_MEMBER,
    UnpackFailure.LIMIT_EXCEEDED,
    UnpackFailure.SIZE_DRIFT,
    UnpackFailure.NO_SPACE,
    UnpackFailure.WRITE_ERROR,
})
"""本模块**实际会抛**的 kind 全集。

与枚举做**相等**断言（不是子集）：枚举加了一档而 provision 不产它，说明文案表
会多出一条永远走不到的"死文案"；反过来枚举少了一档而这里写了它，是编译期就该
发现的错。两者都该在导入期炸，而不是在某个用户取消下载时才发现少了分支。
"""


def _assert_kind_coverage() -> None:
    missing_download = set(DownloadFailure) - set(_DOWNLOAD_KINDS_RAISED)
    extra_download = set(_DOWNLOAD_KINDS_RAISED) - set(DownloadFailure)
    missing_unpack = set(UnpackFailure) - set(_UNPACK_KINDS_RAISED)
    extra_unpack = set(_UNPACK_KINDS_RAISED) - set(UnpackFailure)
    if missing_download or extra_download:
        raise RuntimeError(
            "provision 的 DownloadFailure 覆盖与枚举不一致："
            f"未产出={sorted(k.value for k in missing_download)} "
            f"越界={sorted(k.value for k in extra_download)}"
        )
    if missing_unpack or extra_unpack:
        raise RuntimeError(
            "provision 的 UnpackFailure 覆盖与枚举不一致："
            f"未产出={sorted(k.value for k in missing_unpack)} "
            f"越界={sorted(k.value for k in extra_unpack)}"
        )


_assert_release_table()
_assert_kind_coverage()
