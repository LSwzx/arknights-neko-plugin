"""文本消毒、路径折叠与 trace 脱敏折叠（纯标准库，零宿主/引擎依赖）。

从 ``companion/service.py`` 拆出，作为本插件唯一的文本脱敏与 trace 折叠出口：
``__init__.py``、``companion/copy.py``、``companion/service.py`` 统一从这里导入公开符号
（``PATH_PLACEHOLDER`` / ``sanitize_maa_text`` / ``trace_safe`` / ``trace_value_meta``），
不再跨模块导入下划线私有名。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final

__all__ = [
    "PATH_PLACEHOLDER",
    "sanitize_maa_text",
    "trace_safe",
    "trace_value_meta",
]

# ---------------------------------------------------------------------------
# 消毒：上游/玩家可控文本进模型前必须过这里（K8）
# ---------------------------------------------------------------------------
_SANITIZE_KEEP_PUNCT: Final[frozenset[str]] = frozenset(
    "，。、；：！？（）【】「」『』《》〈〉…—～·￥％＋－×÷＝"
)


def _is_kept_char(char: str) -> bool:
    """字符白名单。**白名单进、其余全出**——黑名单永远漏（Unicode 太大）。"""
    code = ord(char)
    if char in "\n\r\t":
        return False                      # 换行是新指令块的起点，必须折叠
    if code < 0x20 or code == 0x7F:
        return False                      # 控制字符 / DEL
    if 0x20 <= code <= 0x7E:
        return True                       # ASCII 可见
    if char in _SANITIZE_KEEP_PUNCT:
        return True
    if 0x4E00 <= code <= 0x9FFF:
        return True                       # CJK 统一表意
    if 0x3040 <= code <= 0x30FF:
        return True                       # 日文假名
    if 0xAC00 <= code <= 0xD7AF:
        return True                       # 韩文音节
    return False


PATH_PLACEHOLDER: Final[str] = "<路径>"
"""路径折叠后的占位符。与 ``maa/errors.py::_display_scalar`` 的 ``<path>`` 同口径
（同一个意思：这里曾经是一个路径；**字面用中文**是因为它会被用户读到）。

``<`` ``>`` 都在 ASCII 可见区（``0x20–0x7E``），所以占位符本身不会被打回空白 ——
但更关键的是：**折叠发生在字符白名单之后**，占位符是后插进去的，压根不经过白名单。
"""
_PATH_PLACEHOLDER: Final[str] = PATH_PLACEHOLDER

_ZERO_WIDTH_DROP: Final[Mapping[int, None]] = dict.fromkeys(
    (
        0x200B, 0x200C, 0x200D, 0x2060,          # 零宽空格 / 非连接 / 连接 / 词连接
        0xFEFF,                                   # BOM / 零宽不换行空格
        *range(0x202A, 0x202F),                   # bidi 嵌入 / 覆盖 / 隔离 202A–202E
        *range(0x2066, 0x206A),                   # bidi 隔离 2066–2069
    )
)
"""**删除**（不是替换成空格）的不可见字符表。

为什么是删除而不是打空格：白名单把零宽字符打成空格，会把一个 token **劈成两半** ——
``C:\\adb\\adb.exe`` 里塞一个零宽字符就变成 ``C: <路径>``，残留裸盘符；
而且"用零宽字符把敏感词拆开"本身是一种注入花招。先删掉，token 才保持完整，
折叠规则也才看得见整条路径。
"""

_PATH_HINT_RE: Final[re.Pattern[str]] = re.compile(
    r"""
      (?<![A-Za-z0-9_])[A-Za-z]:[\\/]      # C:\dir  /  D:/dir（左边界防 localhost:5555）
    | (?<![A-Za-z0-9_])[A-Za-z]:[^\\/\s]   # C:foo（盘符相对，冒号后不是分隔符）
    | \\\\                                 # \\host\share  /  \\?\C:\  /  \\.\Device
    | \\                                   # 任何残留反斜杠（Windows 路径片段，如 a\b.exe）
    | ~[\\/]                               # ~/...  ~\...（家目录）
    | [A-Za-z][A-Za-z0-9+.\-]*://          # file://...  https://...（scheme URI）
    | (?i:(?:\$home|\$\{home\}|%userprofile%|%appdata%)[\\/])   # $HOME 与 %APPDATA%
    | (?i:(?<![A-Za-z0-9_])(?:sig|sv|se|sp|token|key|signature)=)  # 凭据参数（SAS）
    | (?:^|[=:(\["'`,（\[\uFF08])/         # 任意 POSIX 绝对路径（允许 `path=` `(` "--x=" 壳）
    """,
    re.VERBOSE,
)

_DIAG_KEYWORD_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?:timed out|timeout|refused|denied|not found|failed|missing"
    r"|error|symbol|unable|invalid)"
    r"(?![A-Za-z0-9_.])",
    re.IGNORECASE,
)


def _diag_keywords(token: str) -> tuple[str, ...]:
    """token 里的诊断关键词，按出现顺序去重（大小写不同算同一个）。"""
    seen: list[str] = []
    lowered: set[str] = set()
    for match in _DIAG_KEYWORD_RE.findall(token):
        key = match.lower()
        if key not in lowered:
            lowered.add(key)
            seen.append(match)
    return tuple(seen)


def _fold_paths(text: str) -> str:
    """把每个空白分隔的 token 里的路径**整段**换成 :data:`PATH_PLACEHOLDER`。"""
    if not text:
        return ""
    out: list[str] = []
    in_path_run = False               # 上一个 token 是不是刚被折过（续段判据）
    for token in text.split(" "):
        if not token:
            continue
        continued = in_path_run and ("/" in token or "\\" in token)
        if continued or _PATH_HINT_RE.search(token):
            keywords = _diag_keywords(token)
            piece = PATH_PLACEHOLDER + (" " + " ".join(keywords) if keywords else "")
            in_path_run = True
        else:
            piece = token
            in_path_run = False
        if piece == PATH_PLACEHOLDER and out and out[-1] == PATH_PLACEHOLDER:
            continue
        out.append(piece)
    return " ".join(out)


def _truncate(text: str, limit: int) -> str:
    """按 ``limit`` 截断，**不切开占位符**。"""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    cut = text[: limit - 1]
    start = 0
    while True:
        start = text.find(PATH_PLACEHOLDER, start)
        if start < 0:
            break
        end = start + len(PATH_PLACEHOLDER)
        if start < len(cut) < end:            # 切点落在占位符内部
            cut = text[:start]
            break
        start = end
    cut = cut.rstrip()
    return (cut + "…") if cut else "…"


def sanitize_maa_text(text: str, *, limit: int = 120) -> str:
    """把 MAA / adb 的原文洗成"可以给人看、也可以进模型"的一段短文本。"""
    if not text:
        return ""
    raw = text if isinstance(text, str) else str(text)
    if limit <= 0:
        return ""
    raw = raw.translate(_ZERO_WIDTH_DROP)     # 先删不可见字符，再进白名单（否则 token 会被劈开）
    kept = []
    for char in raw:
        kept.append(char if _is_kept_char(char) else " ")
    collapsed = " ".join("".join(kept).split())
    folded = _fold_paths(collapsed)
    return _truncate(folded, limit)


# ---------------------------------------------------------------------------
# Trace 脱敏折叠
# ---------------------------------------------------------------------------
def trace_value_meta(value: Any) -> tuple[bool, str, int | None]:
    """缓存 trace 的唯一形状：命中、类型、长度；绝不返回值本身。"""
    length = (
        len(value)
        if isinstance(value, (str, bytes, bytearray, memoryview, list, tuple, dict, set, frozenset))
        else None
    )
    return value is not None, type(value).__name__, length


_TRACE_REDACTED_KEYS: Final[frozenset[str]] = frozenset({
    "boot_error",
    "path",
    "saved_path",
    "engine_root",
    "url",
})


def trace_safe(value: Any, *, _depth: int = 0) -> Any:
    """把任意 trace 字段折叠成安全摘要：图片只记长度、路径脱敏、异常只留类名。"""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    if isinstance(value, BaseException):
        return f"<{type(value).__name__}>"
    if isinstance(value, Path):
        return PATH_PLACEHOLDER
    if isinstance(value, str):
        return sanitize_maa_text(value, limit=160)
    if isinstance(value, Mapping):
        if _depth >= 4:
            return f"<dict len={len(value)}>"
        out: dict[str, Any] = {}
        for idx, (key, item) in enumerate(value.items()):
            if idx >= 32:
                out["..."] = f"+{len(value) - idx} keys"
                break
            safe_key = sanitize_maa_text(str(key), limit=64)
            lowered = safe_key.lower()
            if isinstance(item, (bytes, bytearray, memoryview)):
                out[safe_key] = f"<{len(item)} bytes>"
            elif lowered in _TRACE_REDACTED_KEYS:
                if item is None:
                    out[safe_key] = None
                elif lowered in ("path", "saved_path", "engine_root"):
                    out[safe_key] = PATH_PLACEHOLDER
                elif lowered == "url":
                    out[safe_key] = "<url>"
                else:
                    out[safe_key] = f"<redacted len={len(str(item))}>"
            else:
                out[safe_key] = trace_safe(item, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        if _depth >= 4:
            return f"<{type(value).__name__} len={len(value)}>"
        items = list(value)
        clipped = [trace_safe(item, _depth=_depth + 1) for item in items[:20]]
        if len(items) > 20:
            clipped.append(f"...(+{len(items) - 20})")
        return clipped
    return f"<{type(value).__name__}>"
