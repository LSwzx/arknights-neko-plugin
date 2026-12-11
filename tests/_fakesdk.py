"""最小假宿主 SDK：**只**替代 ``plugin.sdk.plugin``，不替代任何业务模块。

为什么要这个文件（R5 / 2026-11-14）
----------------------------------
插件根 ``__init__.py`` 的第一行是 ``from plugin.sdk.plugin import (... NekoPluginBase ...)``。
L 组要测的恰恰是**那个文件**（`on_startup` / `_on_command_loop_start` / `on_shutdown` /
`_read_config` / `_ensure_bootstrapped`），所以不能像 S 组那样只造一个"只有 ``__path__``"
的占位包把它绕过去 —— 绕过去就等于不测接线层，而本轮修复的 90% 都在接线层。

边界（越界即错）
----------------
1. 本文件**只**提供宿主 SDK 的形状：装饰器（原样返回原函数，只在函数上挂一个属性）、
   ``NekoPluginBase``（只提供 ``config`` / ``data_path`` / ``cache_path`` /
   ``push_message`` / ``store`` / ``ctx``）、``Ok`` / ``Err`` / ``SdkError`` / ``unwrap_or``。
2. **绝不**伪造 ``maa.*`` / ``companion.*``：那是磁盘上的真文件，L 组的断言必须打到它们
   （``bootstrap`` / ``cancel_download`` / ``_run_provision`` / ``CompanionService``）。
3. 不含任何业务判断、不含任何用户文案：真宿主 SDK 里也没有。
4. 不 import 真 SDK（本机没有那个包）：:func:`install` 直接把三个模块名塞进 ``sys.modules``。

与真 SDK 的已知差异（写清楚，免得被当成契约）
---------------------------------------------
**对齐依据 [FACT]**：宿主仓库里有官方 stub
`D:/neko-sandbox/repo/plugin/plugins/arknights_neko_plugin/tests/stub/plugin/sdk/plugin/__init__.py`
（自述"按 N.E.K.O 真实 SDK v2 契约裁剪"），以及真身的
`plugin/sdk/plugin/base.py::push_message` / `plugin/sdk/shared/core/config.py::dump`
/ `plugin/sdk/shared/core/types.py::PushMessageSubmitted|Rejected`。本文件的形状按它们对齐，
不再凭插件用法猜：

* ``Ok`` / ``Err`` 是 frozen dataclass + ``is_ok()`` / ``is_err()``（照官方 stub）。
  **刻意不提供** ``.ok`` / ``.data`` 这类便利别名：假 SDK 比真 SDK 更宽松，就等于把
  "实现依赖了不存在的成员"这条错误藏起来。
* ``FakeConfig.dump`` 是**纯关键字** ``timeout=5.0``（照 ``shared/core/config.py:177``）：
  如果有人写成位置传参，这里会 ``TypeError``，而那个 TypeError 会被 ``_read_config``
  的 ``except`` 吞成"配置为空"—— L02 的 `config.calls == 1` 就是为这条准备的。
* ``FakeImages.upload`` 也是**纯关键字** ``mime=None, timeout=3.0``（照
  ``sdk/shared/core/images.py``）：位置传参会 ``TypeError``，并被 ``_try_upload`` 吞成
  "上传失败" → 静默落盘。这里是**故意**与真身同形（见 :class:`FakeImages`）。
* ``push_message`` 返回 ``{"submitted": True}``：真身是
  ``PushMessageSubmitted = TypedDict{"submitted": Literal[True]}``（同步返回，不 await）。
* ``data_path`` / ``cache_path`` 返回 ``Path``（照真身 base.py），不是 str。
* **没有** ``report_status``：``__init__._on_progress`` 明确不调它（见那里的注释）。
  真实现若将来要用，L 组会以 ``AttributeError`` 立刻发现，而不是静默通过。
* **没有** ``metadata`` / ``plugin_dir`` / ``collect_entries`` / ``collect_lifecycles``：
  L 组不测入口收集（那是宿主的事，X 组静态断言覆盖）。少给一个成员 = 少一条盲区。
* ``store``：L 组一律给 ``None``（``_StoreBridge`` 会回落默认值）。真 SDK 的 store 是
  ``Result`` 型 KV，本文件不模拟它的异步语义 —— 那属于 S 组的覆盖面。
"""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "Err",
    "FakeConfig",
    "FakeCtx",
    "FakeImages",
    "NekoPluginBase",
    "Ok",
    "SdkError",
    "install",
    "lifecycle",
    "llm_tool",
    "neko_plugin",
    "plugin_entry",
    "ui",
    "unwrap_or",
]

_DECORATOR_ATTR = "__neko_decorators__"
"""装饰器登记的落点。真 SDK 用自己的一套元数据；L 组只需要"装饰过"这个事实可查
（防止有人把装饰器删掉却仍然绿灯）。"""


# --------------------------------------------------------------------------- #
# Result 三件套（对齐 models/result.py 的裁剪版：官方 stub 同形）
# --------------------------------------------------------------------------- #
class SdkError(RuntimeError):
    """宿主 SDK 的业务异常（``Err(SdkError(text))`` 里包着的那个）。

    照官方 stub：继承 ``RuntimeError``，且带 ``code`` / ``details`` 两个可选字段
    （插件目前只用第一个位置参数）。
    """

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        details: object | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.details = details


@dataclass(frozen=True)
class Ok:
    """成功结果。字段名 ``value`` 与真身一致；判据是 ``is_ok()``。"""

    value: Any = None

    def is_ok(self) -> bool:
        return True

    def is_err(self) -> bool:
        return False

    def __repr__(self) -> str:  # pragma: no cover - 只为报错可读
        return f"Ok({self.value!r})"


@dataclass(frozen=True)
class Err:
    """失败结果。字段名 ``error`` 与真身一致；判据是 ``is_err()``。"""

    error: Any = None

    def is_ok(self) -> bool:
        return False

    def is_err(self) -> bool:
        return True

    def __repr__(self) -> str:  # pragma: no cover - 只为报错可读
        return f"Err({self.error!r})"


def unwrap_or(result: Any, default: Any = None) -> Any:
    """``Result`` → 裸值；``Err`` 与非 Result 一律回落 ``default``（照官方 stub）。"""
    if isinstance(result, Ok):
        return result.value
    return default


# --------------------------------------------------------------------------- #
# 装饰器：**原样返回**，只登记
# --------------------------------------------------------------------------- #
def neko_plugin(cls: Any) -> Any:
    """类装饰器：只登记，不改类（不包 init、不注入方法）。"""
    setattr(cls, "__neko_plugin__", True)
    return cls


def _mark(kind: str, options: dict[str, Any]):
    def deco(fn: Any) -> Any:
        marks = dict(getattr(fn, _DECORATOR_ATTR, {}) or {})
        marks[kind] = dict(options)
        try:
            setattr(fn, _DECORATOR_ATTR, marks)
        except (AttributeError, TypeError):  # pragma: no cover - 某些内建对象不可写
            pass
        return fn

    return deco


def lifecycle(**options: Any):
    """``@lifecycle(id="startup")``：返回原函数（宿主才会去调它）。"""
    return _mark("lifecycle", options)


def plugin_entry(**options: Any):
    """``@plugin_entry(id=..., timeout=...)``：返回原函数（L 组直接 await 它）。"""
    return _mark("plugin_entry", options)


def llm_tool(**options: Any):
    """``@llm_tool(...)``：返回原函数。"""
    return _mark("llm_tool", options)


def _ui_context(*, id: str = "main", title: str | None = None):
    """对齐真实 SDK ``plugin/sdk/plugin/ui.py::context``（纯关键字，仅 id / title）。"""

    def deco(fn: Any) -> Any:
        try:
            setattr(fn, "__neko_ui_context__", {"id": str(id or "main"), "title": title})
        except (AttributeError, TypeError):
            pass
        return fn

    return deco


def _ui_action(
    *,
    id: str | None = None,
    label: object | None = None,
    icon: str | None = None,
    tone: str = "default",
    group: str | None = None,
    order: int = 0,
    confirm: bool | str | dict[str, object] = False,
    refresh_context: bool = True,
):
    """对齐真实 SDK ``plugin/sdk/plugin/ui.py::action``。"""

    def deco(fn: Any) -> Any:
        try:
            setattr(
                fn,
                "__neko_ui_action__",
                {
                    "id": id,
                    "label": label,
                    "icon": icon,
                    "tone": tone,
                    "group": group,
                    "order": int(order),
                    "confirm": confirm,
                    "refresh_context": bool(refresh_context),
                },
            )
        except (AttributeError, TypeError):
            pass
        return fn

    return deco


ui = types.SimpleNamespace(context=_ui_context, action=_ui_action)


# --------------------------------------------------------------------------- #
# ctx：宿主交给插件的那个上下文
# --------------------------------------------------------------------------- #
class FakeConfig:
    """``self.config``：只有 ``dump()`` 是插件的用法（``_read_config`` 唯一依赖）。

    签名照真身 ``shared/core/config.py:177`` → ``async def dump(self, *, timeout: float = 5.0)``，
    **纯关键字**：位置传参在真宿主上是 ``TypeError``，这里也必须一样（否则那条 TypeError
    会被 ``_read_config`` 的 ``except`` 吞掉，表现成"配置全空"，而假 SDK 看着一切正常）。

    ``delay`` / ``error`` 是**用例注入的调度与故障**，不是 SDK 语义：L02 要靠 delay
    证明 startup 真的在等配置、L12 要靠正常返回值证明白名单过滤。
    """

    def __init__(
        self,
        payload: Any = None,
        *,
        delay: float = 0.0,
        error: BaseException | None = None,
    ) -> None:
        self.payload = {} if payload is None else payload
        self.delay = float(delay)
        self.error = error
        self.calls = 0
        self.timeouts: list[float] = []

    async def dump(self, *, timeout: float = 5.0) -> Any:
        self.calls += 1
        self.timeouts.append(timeout)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.payload


class FakeImages:
    """``ctx.images.upload``：**照真宿主签名**收紧，并记录"有没有人位置传参"。

    真宿主（``plugin/sdk/shared/core/images.py``）::

        async def upload(self, data: bytes, *, mime: str | None = None, timeout: float = 3.0)

    ``mime`` / ``timeout`` 都是 **keyword-only**，默认 mime 是 ``None``（不是 "image/png"）。

    为什么要收紧（A1898 复审原话，[FACT]）：``__init__._upload_image`` 若退回
    ``await ctx.images.upload(data, mime)``，真宿主抛 ``TypeError`` → 被
    ``service._try_upload`` 的 ``except Exception`` 吞成"上传失败" → **每次大图都静默
    落盘**，文案永远"我先存到缓存目录了喵"。而只要假实现接受位置传参，**经 FakeCtx 的
    用例一条都不会红** —— 比真实现宽松的假实现，等于把 bug 藏起来。

    ``positional_extra`` 记下"谁试图多传位置参数"这件事：不记录而让 Python 直接抛
    ``TypeError`` 也能红，但红的时候没人知道**传了几个**、传的是什么。记录 + 抛错 =
    既有诊断，又与真宿主同一种失败形态（TypeError 仍会被 `_try_upload` 吞成降级）。
    """

    def __init__(self) -> None:
        self.calls: list[tuple[int, str | None]] = []
        self.timeouts: list[float] = []
        self.positional_extra: list[tuple[Any, ...]] = []

    async def upload(
        self,
        data: bytes,
        *extra: Any,
        mime: str | None = None,
        timeout: float = 3.0,
    ) -> dict[str, Any]:
        if extra:
            self.positional_extra.append(extra)
            raise TypeError(
                "images.upload() 只接受 data 一个位置参数："
                "`mime` / `timeout` 是 keyword-only（真宿主签名 "
                "`upload(data, *, mime=None, timeout=3.0)`）。"
                f"本次多传了 {len(extra)} 个位置参数 {extra!r} —— 真宿主在这里同样是 TypeError"
            )
        payload = bytes(data)
        self.calls.append((len(payload), mime))
        self.timeouts.append(timeout)
        return {"type": "image", "mime": mime or "image/png", "bytes": len(payload)}


class FakeCtx:
    """宿主上下文的最小替身：三个目录 + config + images。

    ``data_dir`` / ``cache_dir`` 由用例给（都在 tmp 之下），这样 L 组的产物不会跑到
    插件目录，也不会跨用例互相污染。
    """

    def __init__(
        self,
        root: Path | str,
        *,
        config: Any = None,
        dump_delay: float = 0.0,
        dump_error: BaseException | None = None,
        store: Any = None,
    ) -> None:
        self.root = Path(root)
        self.data_dir = self.root / "data"
        self.cache_dir = self.root / "cache"
        self.config = (
            config
            if isinstance(config, FakeConfig)
            else FakeConfig(config, delay=dump_delay, error=dump_error)
        )
        self.store = store
        self.images = FakeImages()


def _ctx_dir(ctx: Any, attr: str, fallback: str) -> Path:
    """取 ``ctx.data_dir`` / ``ctx.cache_dir``；ctx 缺字段时回落 ``root/<fallback>``。"""
    value = getattr(ctx, attr, None)
    if value is not None:
        return Path(value)
    root = getattr(ctx, "root", None)
    return Path(root if root is not None else ".") / fallback


# --------------------------------------------------------------------------- #
# 插件基类
# --------------------------------------------------------------------------- #
class NekoPluginBase:
    """``NekoPluginBase`` 的最小实现：**只有插件根真正用到的四类成员**。

    逐个对应 ``__init__.py`` 里的用法：

    * ``super().__init__(ctx)`` → 保存 ``ctx`` / ``config`` / ``store``；
    * ``self.data_path()`` / ``self.data_path("maa")`` / ``self.cache_path("maa")``；
    * ``self.push_message``（作为同步可调用对象传给 service，**不 await**）；
    * ``self.ctx.images.upload``（只在 entry 路径上被调）。

    刻意**不**提供 ``report_status`` / ``store.set`` 之外的任何东西：多给一个成员，
    就多一个"插件依赖了不存在的 SDK 能力"却测不出来的机会。
    """

    def __init__(self, ctx: Any = None) -> None:
        self.ctx = ctx
        self.config = getattr(ctx, "config", None)
        # 真 SDK 的 store 是 Result 型 KV；这里默认 None，`_StoreBridge` 会回落默认值。
        self.store = getattr(ctx, "store", None)
        self.pushed: list[dict[str, Any]] = []

    # -- 路径：真 SDK 返回 Path（照 base.py） --
    def data_path(self, *parts: str) -> Path:
        base = _ctx_dir(self.ctx, "data_dir", "data")
        return base.joinpath(*parts) if parts else base

    def cache_path(self, *parts: str) -> Path:
        base = _ctx_dir(self.ctx, "cache_dir", "cache")
        return base.joinpath(*parts) if parts else base

    # -- 推送：**同步**，返回带 ``submitted`` 的映射 --
    def push_message(self, **kwargs: Any) -> dict[str, Any]:
        self.pushed.append(dict(kwargs))
        return {"submitted": True}


# --------------------------------------------------------------------------- #
# 装进 sys.modules
# --------------------------------------------------------------------------- #
def install() -> Any:
    """把 ``plugin`` / ``plugin.sdk`` / ``plugin.sdk.plugin`` 装进 ``sys.modules``。

    只替代宿主 SDK 这三个名字；重复调用返回同一个模块对象（用例之间不会互相打架）。
    """
    existing = sys.modules.get("plugin.sdk.plugin")
    if existing is not None:
        return existing

    package = types.ModuleType("plugin")
    package.__path__ = []  # type: ignore[attr-defined]  # 空 path：不真的去磁盘找子模块
    sdk = types.ModuleType("plugin.sdk")
    sdk.__path__ = []  # type: ignore[attr-defined]
    core = types.ModuleType("plugin.sdk.plugin")
    for name in __all__:
        setattr(core, name, globals()[name])

    package.sdk = sdk  # type: ignore[attr-defined]
    sdk.plugin = core  # type: ignore[attr-defined]
    sys.modules["plugin"] = package
    sys.modules["plugin.sdk"] = sdk
    sys.modules["plugin.sdk.plugin"] = core
    return core
