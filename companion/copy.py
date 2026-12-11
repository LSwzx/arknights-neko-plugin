"""错误文案表、状态词表与异常渲染（纯函数，无 I/O、无 push）。

从 ``companion/service.py`` 拆出：只依赖 ``maa.errors`` 与 ``companion.sanitize``，
保持 ``companion/service.py`` 的对外导出不变。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final, TypedDict

from ..maa.errors import (
    RESOURCE_CODES,
    DownloadFailure,
    EngineError,
    EngineLayoutInvalid,
    EngineLoadFailed,
    ErrorCode,
    UnpackFailure,
)
from .sanitize import fold_paths, sanitize_maa_text

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_LOAD_TIMEOUT",
    "TextPart",
    "ImagePart",
    "MessagePart",
    "ErrorCopy",
    "STATE_TEXT",
    "STATE_LABEL",
    "PROGRESS_PHASES",
    "push_meta",
    "render_error",
]

DEFAULT_LOAD_TIMEOUT: Final[float] = 60.0


class TextPart(TypedDict):
    type: str        # "text"
    text: str


class ImagePart(TypedDict, total=False):
    type: str        # "image"
    data: bytes
    mime: str


MessagePart = TextPart | ImagePart


def _text(value: str) -> TextPart:
    return {"type": "text", "text": value}


@dataclass(frozen=True, slots=True)
class ErrorCopy:
    """一条文案模板。``variants`` 用于同一码按 ``kind`` 分档（下载/解压需要）。"""

    text: str
    hint: str = ""
    visibility: tuple[str, ...] = ("chat",)
    ai_behavior: str = "read"
    priority: int = 3
    variants: Mapping[str, "ErrorCopy"] = field(default_factory=dict)


def _variant(text: str, hint: str, *, priority: int = 3, ai: str = "read") -> ErrorCopy:
    """变体条目：不重复声明 visibility（恒 ``("chat",)``，变体只改语气/优先级/动作提示）。"""
    return ErrorCopy(text=text, hint=hint, ai_behavior=ai, priority=priority)


_COPY: Final[Mapping[ErrorCode, ErrorCopy]] = {
    # --- 引擎获取 ---
    ErrorCode.ENGINE_DOWNLOAD_FAILED: ErrorCopy(
        text="下载引擎包失败了喵…（这个包约 295 MB，断在中途就会重来）",
        hint="先看看网络或代理，再点一次 arknights_engine_repair 重试。",
        variants={
            DownloadFailure.NETWORK.value: _variant(
                "下载引擎包失败了喵…（这个包约 295 MB，断在中途就会重来）",
                "先看看网络或代理，再点一次 arknights_engine_repair 重试。",
            ),
            DownloadFailure.THROTTLED.value: _variant(
                "下载源把我们限速了喵",
                "等几分钟再试，我不会自己狂重试（越试越容易被限）。",
            ),
            DownloadFailure.ASSET_GONE.value: _variant(
                "官方那个版本的文件已经找不到了喵",
                "这条只能靠升级插件解决：我不接受任意下载地址，换源必须改常量表并发版。",
            ),
            DownloadFailure.SIZE_MISMATCH.value: _variant(
                "下下来的大小和清单对不上喵",
                "重试一次；还不行换个网络环境再试。",
            ),
            DownloadFailure.NO_SPACE.value: _variant(
                "磁盘放不下喵（要差不多 1.5 GB）",
                "清一点空间，再点 arknights_engine_repair。",
            ),
            DownloadFailure.REJECTED_SCHEME.value: _variant(
                "下载地址不是 https 或不在白名单里喵，我没敢下",
                "这是安全边界，改不了；如果一直这样请把这条报告给维护者。",
            ),
            DownloadFailure.WRITE_ERROR.value: _variant(
                "本地写入失败喵（文件被占用或没有权限），稍后重试",
                "关掉可能占用那个引擎文件的程序，或者换个时间再点一次。",
            ),
            DownloadFailure.CANCELLED.value: _variant(
                "已暂停喵，随时可以接着下",
                "想继续就点 arknights_engine_repair，我接着下。",
                priority=2,
            ),
        },
    ),
    ErrorCode.ENGINE_HASH_MISMATCH: ErrorCopy(
        text="下载下来的包不对劲（校验值对不上），我已经扔了喵",
        hint="我只能从官方 Release 重下喵——换镜像源这个功能我这边没有；还不行就是包被改过，报给维护者。",
        priority=4,
    ),
    ErrorCode.ENGINE_UNPACK_FAILED: ErrorCopy(
        text="包装不上喵（里面有东西被我拦下了）",
        hint="换官方 Release 包重新下一次。",
        variants={
            UnpackFailure.BAD_ARCHIVE.value: _variant(
                "包装不上喵（这个 zip 本身是坏的）",
                "换官方 Release 包重新下一次。",
            ),
            UnpackFailure.UNSAFE_MEMBER.value: _variant(
                "包装不上喵（里面有东西被我拦下了）",
                "这是安全事件：包里有越界路径/链接/加密条目，别用它。",
                priority=5,
            ),
            UnpackFailure.LIMIT_EXCEEDED.value: _variant(
                "包装不上喵（超出我允许的体积或条目上限）",
                "这个包不正常，换官方 Release 包重下。",
                priority=5,
            ),
            UnpackFailure.SIZE_DRIFT.value: _variant(
                "解开的大小和声明对不上喵",
                "换官方 Release 包重下。",
                priority=5,
            ),
            UnpackFailure.NO_SPACE.value: _variant(
                "磁盘空间不够喵",
                "清一点空间，再点一次 arknights_engine_repair 就行；目标位置是 {engine_root}。",
            ),
            UnpackFailure.WRITE_ERROR.value: _variant(
                "写不进去喵（目录可能没有写权限）",
                "看看 {engine_root} 的权限，或者换一个可写的位置。",
            ),
        },
    ),
    ErrorCode.ENGINE_LAYOUT_INVALID: ErrorCopy(
        text="解开了，但里面结构不对喵",
        hint="换官方 Release 包重下。",
        priority=4,
    ),
    # --- 引擎装载 ---
    ErrorCode.PLATFORM_UNSUPPORTED: ErrorCopy(
        text="自动安装这个引擎，目前只有 Windows x64 能一条龙搞定喵",
        hint="把 MAA Release 解压后整个放进 {engine_root}，再点 arknights_engine_repair。",
        priority=5,
    ),
    ErrorCode.ENGINE_LOAD_FAILED: ErrorCopy(
        text="引擎加载不起来，多半是缺了同目录的依赖库喵",
        hint="把 MAA Release 整包（含依赖）一起放进 {engine_root}，再重启宿主。",
        priority=5,
    ),
    # --- 资源 / 实例：统一走"重新下一次引擎"，细节各自补 ---
    ErrorCode.RESOURCE_MISSING: ErrorCopy(
        text="引擎资源不对喵，我建议重新下一次引擎",
        hint="点 arknights_engine_repair（会强制重下引擎）。东西该放在：{engine_root}",
        priority=4,
    ),
    ErrorCode.RESOURCE_LOAD_REJECTED: ErrorCopy(
        text="引擎资源不对喵，我建议重新下一次引擎",
        hint="点 arknights_engine_repair（会强制重下引擎）；资源与引擎必须同版本。",
        priority=4,
    ),
    ErrorCode.INSTANCE_CREATE_FAILED: ErrorCopy(
        text="引擎资源不对喵，我建议重新下一次引擎",
        hint="点 arknights_engine_repair（会强制重下引擎）；还不行就重启宿主再试。",
        priority=4,
    ),
    # --- 设备连接 ---
    ErrorCode.ADB_ADDRESS_MISSING: ErrorCopy(
        text="还没告诉我模拟器地址喵，所以我根本没去连",
        hint="在模拟器的 ADB/连接设置里找到 host:port 那一行，原样填进 adb_address。",
        ai_behavior="respond",
    ),
    ErrorCode.ADB_CONNECT_TIMEOUT: ErrorCopy(
        text="连了 {timeout_s} 秒没反应喵",
        hint="先自己跑一次 adb connect {address}，看看通不通。",
        ai_behavior="respond",
        priority=4,
    ),
    ErrorCode.ADB_DISCONNECTED: ErrorCopy(
        text="ADB 掉线了喵（{address}）",
        hint="确认模拟器还开着、端口没变，再点 arknights_reconnect。",
        visibility=("chat", "hud"),
        ai_behavior="respond",
        priority=5,
    ),
    # --- 画面捕获 ---
    ErrorCode.CAPTURE_TIMEOUT: ErrorCopy(
        text="截图卡住了喵，这次没拿到画面",
        hint="先重连一次；还不行把 arknights_status 的 state 发我。",
        priority=4,
    ),
    ErrorCode.CAPTURE_FAILED: ErrorCopy(
        text="这次没截到喵，可以再试一次",
        hint="直接重试就行，不用去查模拟器（链路是通的）。",
    ),
    ErrorCode.CAPTURE_EMPTY: ErrorCopy(
        text="这次没拿到画面喵（引擎说手里是空的）",
        hint="先重连；还不行把 arknights_status 的 state 发我。",
        priority=4,
    ),
    ErrorCode.CAPTURE_FORMAT_UNEXPECTED: ErrorCopy(
        text="拿到的图不是正常 PNG，可能是引擎版本不对喵",
        hint="原始字节我存好了：{saved_path}；把这个路径发给开发者。",
        priority=5,
    ),
    # --- 门禁（安全边界，不是故障） ---
    ErrorCode.TASK_NOT_ALLOWED: ErrorCopy(
        text="这个我不能做喵（只帮看，不代打）",
        hint="",
        ai_behavior="respond",
        priority=6,
    ),
    ErrorCode.ENGINE_NOT_READY: ErrorCopy(
        text="引擎现在是「{state}」阶段，这一步做不了喵",
        hint="等它自己走完；或者点 arknights_engine_repair 推它一把。",
    ),
}

STATE_TEXT: Final[Mapping[str, str]] = {
    "absent": "本地还没有可用引擎",
    "downloading": "正在搬引擎",
    "verified": "引擎包下好了、校验通过",
    "unpacked": "引擎解开了、正在装载（或等着装载）",
    "loaded": "引擎装好了、还没连上设备",
    "ready": "一切就绪",
    "failed": "引擎卡在故障态",
}

STATE_LABEL: Final[Mapping[str, str]] = {
    "absent": "没有引擎",
    "downloading": "正在下载",
    "verified": "已校验、待解包",
    "unpacked": "已解包、正在装载",
    "loaded": "已装载、待连接",
    "ready": "就绪",
    "failed": "故障",
}

PROGRESS_PHASES: Final[frozenset[str]] = frozenset(
    {"download", "verify", "unpack", "commit", "finalize"}
)

_PROGRESS_PHASE_TEXT: Final[Mapping[str, str]] = {
    "download": "正在下载引擎",
    "verify": "引擎包下好了，正在校验",
    "unpack": "正在解压引擎",
    "commit": "正在落定引擎文件",
    "finalize": "引擎包就绪，正在装载",
}

_KIND_DOMAINS: Final[Mapping[ErrorCode, Any]] = {
    ErrorCode.ENGINE_DOWNLOAD_FAILED: DownloadFailure,
    ErrorCode.ENGINE_UNPACK_FAILED: UnpackFailure,
}

_CLIENT_SCOPE_NOTE: Final[str] = (
    "顺便说清楚喵：我只支持国服官服（鹰角官方客户端、中国大陆区服），"
    "外服和渠道服的客户端资源跟官服不是同一套 —— 资源这一关过不去，换成官服客户端就行。"
)


def _validate_kind_domains(
    table: Mapping[ErrorCode, ErrorCopy],
    domains: Mapping[ErrorCode, Any] = _KIND_DOMAINS,
) -> None:
    """校验"带 kind 的码必须覆盖该 kind 枚举的全部取值"。"""
    for code, kind_enum in domains.items():
        variants = table[code].variants
        expected = {member.value for member in kind_enum}
        assert set(variants) == expected, (
            f"{code} 的 variants 必须覆盖 {kind_enum.__name__} 全部取值，"
            f"缺 {sorted(expected - set(variants))}，多 {sorted(set(variants) - expected)}"
        )


# 覆盖全集的不变量放在**生产代码**里，而不是只靠测试：导入期就炸更可靠。
assert set(_COPY) == set(ErrorCode), (
    f"文案表缺 {sorted(code.value for code in set(ErrorCode) - set(_COPY))}；"
    f"多出 {sorted(code.value for code in set(_COPY) - set(ErrorCode))}"
)
_validate_kind_domains(_COPY)


class _SafeDict(dict):
    """``str.format_map`` 的兜底：字段缺了就写 ``…``，绝不 KeyError。"""

    def __missing__(self, key: str) -> str:  # noqa: D105
        return "…"


def _copy_for(exc: EngineError) -> ErrorCopy:
    """按 ``code``（+ ``kind``）取文案。缺档时静默回落主条——不抛错。"""
    base = _COPY.get(exc.code) if exc.code is not None else None
    if base is None:
        return ErrorCopy(
            text="引擎那边出了点状况喵，我先记下来了",
            hint="再试一次；还不行把 arknights_status 的 state 发我。",
        )
    kind = getattr(exc, "kind", None)
    key = getattr(kind, "value", None)
    if isinstance(key, str) and key in base.variants:
        return base.variants[key]
    return base


def push_meta(exc: EngineError) -> tuple[tuple[str, ...], str, int]:
    """``(visibility, ai_behavior, priority)`` —— 与 :func:`render_error` 同源，不分叉。"""
    copy = _copy_for(exc)
    return copy.visibility, copy.ai_behavior, int(copy.priority)


def _resource_detail(exc: EngineError) -> str:
    """资源家族的补充细节。**只用结构化字段**，不拼自由文本。"""
    code = exc.code
    if code is ErrorCode.RESOURCE_MISSING:
        searched = tuple(getattr(exc, "searched", ()) or ())
        if not searched:
            return "资源目录不存在（那条路径不是目录）。"
        shown = "、".join(str(path) for path in searched[:3])
        more = f"，等 {len(searched)} 处" if len(searched) > 3 else ""
        return f"我找过这些位置：{shown}{more}。"
    if code is ErrorCode.RESOURCE_LOAD_REJECTED:
        load_ok = getattr(exc, "load_ok", None)
        user_dir_ok = getattr(exc, "user_dir_ok", None)
        return f"引擎读资源时返回 load_ok={load_ok} / user_dir_ok={user_dir_ok}。"
    if code is ErrorCode.INSTANCE_CREATE_FAILED:
        loaded = getattr(exc, "resource_loaded", None)
        return f"建实例时引擎说资源已加载={loaded}。"
    return ""


def render_error(
    exc: EngineError,
    *,
    engine_root: str = "",
    saved_path: str = "",
    load_timeout: float = DEFAULT_LOAD_TIMEOUT,
) -> list[MessagePart]:
    """把异常渲染成 ``parts``。**纯函数**：同样入参永远同样出参，无 I/O、无 push。"""
    if not isinstance(exc, EngineError):
        logger.warning("render_error got non-EngineError: %s", type(exc).__name__)
        return [_text("引擎那边出了点状况喵，我先记下来了；再试一次看看。")]

    timeout_value = (
        float(load_timeout)
        if isinstance(load_timeout, (int, float))
        and not isinstance(load_timeout, bool)
        and math.isfinite(float(load_timeout))
        and float(load_timeout) > 0
        else DEFAULT_LOAD_TIMEOUT
    )

    fields = _SafeDict(
        engine_root=engine_root or "（插件数据目录下的 maa 目录）",
        saved_path=saved_path or "（保存失败，拿不到路径）",
        address=str(getattr(exc, "address", "") or "（未配置）"),
        timeout_s=str(getattr(exc, "timeout_s", "") or "…"),
        load_timeout=f"{timeout_value:g}",
        state=STATE_LABEL.get(str(getattr(exc, "state", "") or ""), "未知"),
    )

    parts: list[MessagePart] = []

    if isinstance(exc, EngineLayoutInvalid):
        if exc.shape == "ambiguous":
            parts.append(_text(
                "解开了，但里面有好几份同名的引擎库喵（我不知道该信哪一份，所以一份都没用）。"
            ))
            parts.append(_text(
                "把 {root_hint} 里多余的那一份删掉，只留一份，再点 arknights_engine_repair。"
                .format(root_hint=fields["engine_root"])
            ))
        else:
            missing = ", ".join(
                fold_paths(str(item)) or str(item) for item in getattr(exc, "missing", ())
            ) or "关键文件"
            parts.append(_text(f"解开了，但里面缺东西喵（缺：{missing}）。"))
            parts.append(_text(
                "换官方 Release 包重新下一次；要放的位置是 {root_hint}。".format(
                    root_hint=fields["engine_root"]
                )
            ))
        return parts

    if isinstance(exc, EngineLoadFailed):
        if "still running" in str(getattr(exc, "reason", "") or ""):
            parts.append(_text(
                "引擎还在装喵（{load_timeout} 秒没装完，杀软首扫或慢盘上很常见）。".format_map(fields)
            ))
            parts.append(_text("再等一会儿；等不下去就点 arknights_engine_repair 推它一把。"))
            return parts
        if getattr(exc, "symbol", None):
            parts.append(_text("引擎版本太老了喵，接口对不上。"))
            parts.append(_text(
                "换成受支持的 MaaCore 版本，然后**重启宿主**（同进程里已加载的库不会重新映射）。"
            ))
        else:
            parts.append(_text("引擎加载不起来喵，多半是缺了同目录的依赖库。"))
            parts.append(_text(
                "把 MAA Release 整包（连依赖一起）放进 {root_hint}，再重启宿主。".format(
                    root_hint=fields["engine_root"]
                )
            ))
        return parts

    copy = _copy_for(exc)
    main = copy.text.format_map(fields)

    if exc.code is ErrorCode.ENGINE_NOT_READY:
        progress = getattr(exc, "progress", None)
        if isinstance(progress, int) and not isinstance(progress, bool):
            main = f"{main}（引擎搬了 {progress}%）"
        elif str(getattr(exc, "state", "") or "") == "downloading":
            main = f"{main}（进度还没报上来喵，先别急着以为卡住了）"

    parts.append(_text(main))
    if copy.hint:
        parts.append(_text(copy.hint.format_map(fields)))

    if exc.code in RESOURCE_CODES:
        detail = _resource_detail(exc)
        if detail:
            parts.append(_text(detail))
        parts.append(_text(_CLIENT_SCOPE_NOTE))

    upstream = str(getattr(exc, "why", "") or "")
    if upstream:
        quoted = sanitize_maa_text(upstream)
        if quoted:
            parts.append(_text(f"「引擎原话（已消毒，仅作参考）」{quoted}"))

    return parts
