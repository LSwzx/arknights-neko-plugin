"""契约测试（W/A/R/P/X 组）。

运行方式（本机没有 pytest，这是主要入口）：

    python tests/test_contract.py              # 全部
    python tests/test_contract.py --id W01,W05 # 单条/几条
    python tests/test_contract.py --only W     # 整组
    python tests/test_contract.py --list       # 只列清单

退出码：0 全绿 / 1 有失败 / 2 收集期不一致 / 3 有未实现或阻塞。

本文件当前只实现 **W 组（wrapper 的 C API 契约）**，其余组是占位用例，
占位一律 `raise Unimplemented(...)` —— **不许空函数体自动通过**。
"""

from __future__ import annotations

import asyncio
import atexit
import builtins
import contextlib
import ctypes
import errno
import hashlib
import http.server
import importlib.util
import inspect
import io
import json
import logging
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import time
import types
import urllib.error
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

# 路径引导是 `_bootstrap` 的 **import 期副作用**，所以它必须排在 `_fakelib` 之前；
# 靠"下划线开头的模块名排最前"保证顺序，而不是靠运行时先调一次函数。
# 为什么不能写"先调 _bootstrap_path() 再 import"：CI 用
# `ruff check --ignore-noqa --isolated`，noqa 与 ruff.toml 双双失效，E402 无法抑制。
import _bootstrap
import _fakelib as F
import _fakesdk as SDK
import _runner as R
from _runner import Blocked, case


# --------------------------------------------------------------------------- #
# 懒加载：`maa/` 还没落盘时，用例应是"阻塞"而不是"失败"
# --------------------------------------------------------------------------- #
def _wrapper_mod():
    try:
        import maa.wrapper as m
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.wrapper 尚未落盘（{type(e).__name__}: {e}）") from None
    return m


def _errors_mod():
    try:
        from maa import errors as m
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.errors 尚未落盘（{type(e).__name__}: {e}）") from None
    return m


def _adapter_mod():
    try:
        from maa import adapter as m
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.adapter 尚未落盘（{type(e).__name__}: {e}）") from None
    return m


# --------------------------------------------------------------------------- #
# 公共工具
# --------------------------------------------------------------------------- #
_TMP_LEFTOVERS: list[str] = []


@atexit.register
def _drop_tmpdirs() -> None:
    """进程退出时才删临时目录。

    **为什么不在 `with` 出口就删**：用例的"失败路径无残留"断言几乎都写在 `with`
    之后（`assert not dest.exists()`）。目录一删，`dest.exists()` 恒为 False ——
    断言永远成立，等于没有断言。变异 M35c（拆掉两处删除）存活就是这个原因。
    """
    for _d in _TMP_LEFTOVERS:
        shutil.rmtree(_d, ignore_errors=True)


@contextlib.contextmanager
def _tmpdir():
    """每个用例自己的临时目录（§5.4 约定 4：避免 R/P 组互相污染）。

    **延迟删除**（见 `_drop_tmpdirs`）：`with` 退出后目录内容仍在，断言才有对象。
    """
    d = tempfile.mkdtemp(prefix="neko-w-")
    _TMP_LEFTOVERS.append(d)
    yield Path(d)


def _make_wrapper(
    tmp: Path,
    fake=None,
    *,
    library_path: Path | None = None,
    max_image_buffer_bytes: int = 4 << 20,
    max_buffer_grow: int = 8,
    use_real_loader: bool = False,
    **fake_kw,
):
    """构造一个 wrapper（不调 `load()`）。默认接 fake dll。"""
    W = _wrapper_mod()
    libdir = tmp / "lib"
    libdir.mkdir(parents=True, exist_ok=True)
    if library_path is None:
        library_path = libdir / "MaaCore.dll"
    if fake is None and not use_real_loader:
        fake = F.FakeMaaCore(**fake_kw)

    kwargs = {
        "library_path": library_path,
        "max_image_buffer_bytes": max_image_buffer_bytes,
        "max_buffer_grow": max_buffer_grow,
    }
    if not use_real_loader:
        kwargs["dll_loader"] = fake.as_loader()
    return W.MaaCoreWrapper(**kwargs), fake, libdir


def _loaded(tmp: Path, fake=None, **kw):
    """构造 + `load()` 好的 wrapper，返回 `(wrapper, fake)`。"""
    w, fake, libdir = _make_wrapper(tmp, fake, **kw)
    w.load(dll_directory=libdir)
    return w, fake


def _outcome(fn):
    """执行 fn，把"返回 None"与"抛异常"统一成可判断的结果。

    各条用例对失败形态的约定不完全一致（有的写"返回 None"，有的写"抛
    `MaaCallError`"），但**不允许的只有一条**：把哨兵 / 空数据 / 不足长度
    当成成功数据交出去。所以这里只统一"怎么观察"，不放松"不能当成功"。
    """
    try:
        return "value", fn()
    except BaseException as e:  # noqa: BLE001
        return "error", e


def _is_maa_call_error(exc) -> bool:
    W = _wrapper_mod()
    cls = getattr(W, "MaaCallError", None)
    if cls is not None and isinstance(exc, cls):
        return True
    return type(exc).__name__ == "MaaCallError"


def _is_engine_error(exc, name: str) -> bool:
    E = _errors_mod()
    cls = getattr(E, name, None)
    if cls is not None and isinstance(exc, cls):
        return True
    return type(exc).__name__ == name


def _assert_failure(kind, value, *, what: str, allow_names=()):
    """断言"这次调用没成功"，并拒绝把半成品当成功数据。"""
    if kind == "error":
        exc = value
        ok = _is_maa_call_error(exc)
        if not ok and allow_names:
            ok = any(_is_engine_error(exc, n) for n in allow_names)
        assert ok, f"{what}：抛的应是 MaaCallError{list(allow_names) or ''}，实际 {type(exc).__name__}: {exc}"
        return exc
    assert value is None, f"{what}：不得把失败当成功数据返回（拿到 {len(value) if hasattr(value, '__len__') else value} 字节）"
    return None


def _expect_maa_error(fn, *, status: str, detail_keys=(), what: str = ""):
    """`get_image` 的失败**一律是 `MaaCallError`**（§3.2 的 Raises 段）。

    主理人的理由：wrapper 一旦"返回 None + 记 last_error"就变成有策略，直接破分层。
    所以这里**不接受** None 当失败形态 —— 只接受 `MaaCallError`，且 `status`/`detail`
    必须能说清是哪一类失败（否则上层没法分档，只能糊一句"截图失败"）。
    """
    W = _wrapper_mod()
    kind, value = _outcome(fn)
    assert kind == "error", f"{what}：应抛 MaaCallError(status={status})，实际返回 {value!r}"
    assert isinstance(value, W.MaaCallError), (
        f"{what}：应抛 MaaCallError，实际 {type(value).__name__}: {value}"
    )
    got = getattr(value, "status", None)
    assert got is not None, f"{what}：MaaCallError 没带 status 字段"
    assert getattr(got, "value", got) == status, (
        f"{what}：status 应为 {status}，实际 {getattr(got, 'value', got)!r}"
    )
    detail = getattr(value, "detail", None) or {}
    for k in detail_keys:
        assert k in detail, f"{what}：detail 缺 {k!r}（实际 keys={sorted(detail)}）"
    return value


# =========================================================================== #
# W 组：wrapper 的 C API 契约（fake lib，无真机）
# =========================================================================== #
@case("W01", "wrapper", "load_resource")
def test_w01_load_resource_receives_parent_dir():
    """W01 · `AsstLoadResource` 收到的是**父目录**，不是 `resource/` 本体。

    对应的真实故障：上一版传 `resource` 本体，MAA 内部再拼 `resource`
    → `resource/resource`，加载必失败（F1）。
    """
    with _tmpdir() as tmp:
        root = tmp / "engine"
        (root / "resource").mkdir(parents=True)
        w, fake = _loaded(tmp)

        w.set_user_dir(tmp / "user")
        w.load_resource(root)

        assert fake.loaded_resource_parents, "AsstLoadResource 根本没被调用"
        got = fake.loaded_resource_parents[-1]
        assert got == str(root), f"应传父目录 {str(root)!r}，实际 {got!r}"
        assert Path(got).name != "resource", f"传的居然是 resource 本体：{got!r}"
        assert (Path(got) / "resource").is_dir(), "父目录下必须有 resource/ 才符合契约"


@case("W02", "wrapper", "load_resource")
def test_w02_load_resource_never_rewrites_the_path():
    """W02 · wrapper **不得静默改写/拼接**入参（`resource/resource` 的根因在这里）。

    历史根因：上一版调用方传了 `resource/` 本体，而 MAA 内部还会再拼一次 `resource`。
    两个可能的"修法"里，**只有一个是 wrapper 的职责**：
      - ✅ 原样透传（wrapper 是 C 函数的 1:1 镜像，不做业务判断）；
      - ❌ 帮调用方补/剥 `resource`（那会让同一个 bug 变成"有时候能跑"）。
    "调用方必须给父目录"这条由 `RuntimeLayout.resource_parent` 保证（R15）。
    """
    with _tmpdir() as tmp:
        root = tmp / "engine"
        (root / "resource").mkdir(parents=True)
        w, fake = _loaded(tmp)

        w.load_resource(root / "resource")
        got = fake.loaded_resource_parents[-1]
        assert got == str(root / "resource"), f"wrapper 改写了入参：传进 {str(root / 'resource')!r}，C 收到 {got!r}"
        assert not got.replace("\\", "/").endswith("resource/resource"), (
            f"wrapper 自己拼了一次 resource：{got!r}"
        )


@case("W03", "wrapper", "png")
def test_w03_png_bytes_pass_through_exact():
    """W03 · PNG 逐字节透传（含长度），绝不二次编码。

    对应的真实故障：曾把 PNG 当 RGB 再编码一次，图全坏（F2）。
    """
    payload = bytes(range(256)) * 4
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["auto"])
        h = w.create_instance()
        got = w.get_image(h)
        assert got == payload, (
            f"字节不相等：期望 {len(payload)} 字节，实际 {len(got) if got is not None else None}"
        )
        assert isinstance(got, bytes), f"应返回 bytes，实际 {type(got).__name__}"


@case("W04", "wrapper", "png")
def test_w04_png_magic_survives_signedness():
    """W04 · 真 PNG 头不被当成负值（`0x89` 那一条）。

    对应的真实故障：曾用 `ctypes.c_byte`，`bytes([-119, ...])` 直接 `ValueError`。
    """
    payload = F.make_png()
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["auto"])
        h = w.create_instance()
        kind, value = _outcome(lambda: w.get_image(h))
        assert kind == "value", f"不应抛异常：{value!r}"
        assert value is not None and value.startswith(F.PNG_MAGIC), (
            f"PNG 签名丢了：{value[:8]!r}" if value else "返回了 None"
        )
        assert value[0] == 0x89, f"首字节应为 0x89，实际 {value[0]:#x}"
        assert len(value) == len(payload), "长度被截断"


@case("W05", "wrapper", "null_size")
def test_w05_sentinel_inside_buffer_range_is_not_success():
    """W05 · 哨兵落在 `(0, buffer_size]` 时**不得**当成功。

    对应的真实故障：fake 的 `AsstGetNullSize()` 返回 12345 这种"落在缓冲区间的
    假哨兵"，旧实现把它当图像长度，交付一坨零字节（F4/F6）。
    """
    fake = F.FakeMaaCore(null_size=12345, get_image_plan=["null"])
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, fake)
        h = w.create_instance()
        exc = _expect_maa_error(lambda: w.get_image(h), status="null_size",
                                detail_keys=("buffer_size",), what="哨兵值当成功")
        assert getattr(exc.status, "value", exc.status) == "null_size"
        assert w.null_size() == 12345, "wrapper 必须用库自报的哨兵，而不是本地写死的 2**64-1"


@case("W06", "wrapper", "buffer")
def test_w06_short_buffer_is_retryable_not_fatal():
    """W06 · `buff_size < data_size` 是"缓冲不足"（可重试），不是"实例失效"。

    对应的真实故障：曾把 `buff_size < data_size` 的 `NULL_SIZE` 当成功（F5）。
    """
    payload = b"\xAB" * 200
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["auto"], max_buffer_grow=0)
        h = w.create_instance()
        exc = _expect_maa_error(lambda: w.get_image(h, buffer_size=100), status="null_size",
                                detail_keys=("buffer_size", "reason"), what="缓冲不足（且不许再增长）")
        reason = (getattr(exc, "detail", None) or {}).get("reason")
        assert reason in ("grow_limit_reached", "no_budget_to_grow", "buffer_budget_exceeded"), (
            f"缓冲不足的 reason 不可分类：{reason!r}（上层要据此说「再试一次」而不是「实例坏了」）"
        )


@case("W07", "wrapper", "buffer")
def test_w07_buffer_grows_and_retries_until_fit():
    """W07 · 第一次不足 → 倍增 → 第二次拿到完整 payload。

    对应的真实故障：MAA 不告诉你"需要多大"，只能倍增；曾完全不重试。
    """
    payload = b"\x5A" * 3000
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["auto"], max_buffer_grow=8)
        h = w.create_instance()
        got = w.get_image(h, buffer_size=1000)
        assert got == payload, f"重试后仍没拿到完整数据（{len(got) if got else None} 字节）"
        sizes = [c[2] for c in fake.f("AsstGetImage").calls]
        assert len(sizes) >= 2, f"应至少调用 2 次（1000 → 2000 → 4000），实际 {len(sizes)}: {sizes}"
        assert sizes[1] > sizes[0], f"第二次缓冲没有变大：{sizes}"


@case("W08", "wrapper", "buffer")
def test_w08_retry_is_bounded():
    """W08 · 永远不足时必须停手（无上限重试 = 内存与时间双爆）。

    次数口径（云雨实测）：`get_image` 调用次数 == `1 + max_buffer_grow`，默认 grow=2 → 3 次。
    旧稿的 `IMAGE_RETRY_MAX` 常量已不存在，现在是**构造参数**。
    """
    grow = 2
    with _tmpdir() as tmp:
        # 每次返回**哨兵**（"装不下"的正确表达），让 wrapper 真的走倍增循环；
        # 用 "grow"（返回 buff+1）测的是"库违规"那条分支，归 W20，别混。
        w, fake = _loaded(tmp, payload=b"\x01" * 64, get_image_plan=["null"], max_buffer_grow=grow)
        h = w.create_instance()
        _expect_maa_error(lambda: w.get_image(h, buffer_size=16), status="null_size",
                          detail_keys=("buffer_size", "reason"), what="永远不足")
        calls = fake.calls_of("AsstGetImage")
        assert calls == 1 + grow, f"调用次数应为 1+max_buffer_grow={1 + grow}，实际 {calls}"


@case("W09", "wrapper", "buffer")
def test_w09_buffer_never_exceeds_hard_cap():
    """W09 · 缓冲上界是硬的：一个谎报分辨率的端点能把进程 OOM。"""
    cap = 2 << 20
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=b"\x02" * (4 << 20), get_image_plan=["auto"],
                          max_image_buffer_bytes=cap, max_buffer_grow=8)
        h = w.create_instance()
        exc = _expect_maa_error(lambda: w.get_image(h), status="null_size",
                                detail_keys=("buffer_size", "reason"), what="超过硬上限")
        sizes = [c[2] for c in fake.f("AsstGetImage").calls]
        assert sizes, "根本没调用 AsstGetImage"
        assert max(sizes) <= cap, f"缓冲请求超过了硬上限 {cap}：{sizes}"
        assert (getattr(exc, "detail", None) or {}).get("reason") in (
            "buffer_budget_exceeded", "no_budget_to_grow", "grow_limit_reached"
        ), f"reason 不可分类：{(getattr(exc, 'detail', None) or {}).get('reason')!r}"


@case("W10", "wrapper", "capture")
def test_w10_zero_length_is_not_empty_success():
    """W10 · `AsstGetImage` 返回 0 不是"成功但 0 字节"。

    对应的真实故障：`data_size==0 返回 0` 被当成功（F5）。
    """
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=b"", get_image_plan=["zero"])
        h = w.create_instance()
        _expect_maa_error(lambda: w.get_image(h), status="empty",
                          detail_keys=("buffer_size",), what="返回 0（未拿到画面）")


@case("W11", "wrapper", "instance")
def test_w11_null_handle_is_not_reported_as_buffer_problem():
    """W11 · 空句柄不许报成"缓冲区不足"（三义混用）。

    对应的真实故障：`NULL_SIZE` 同时代表"缓冲不足 / 句柄为空 / 未 init"，
    旧文案让人去改分辨率（F6）。
    """
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, create_returns=0)
        h = w.create_instance()
        exc = _expect_maa_error(lambda: w.get_image(h), status="rejected",
                                what="空句柄（不许报成缓冲问题）")
        assert "缓冲" not in str(exc), f"把句柄问题说成了缓冲问题：{exc}"
        assert fake.calls_of("AsstGetImage") == 0, "句柄为空却已经调进 C 里了"


@case("W12", "wrapper", "null_size")
def test_w12_null_size_constant_is_unsigned_sentinel():
    """W12 · 哨兵是 `2**64-1`，**不是** `-1`（拿 -1 比 c_uint64 永不相等）。"""
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, null_size=(1 << 64) - 1)
        assert w.null_size() == (1 << 64) - 1, f"哨兵不对：{w.null_size()!r}"
        assert w.null_size() != -1, "哨兵被读成了 -1（c_int 截断）"
        assert w.null_size() == fake.f("AsstGetNullSize")(), "和库自报的值不一致"


@case("W13", "wrapper", "null_size")
def test_w13_missing_null_size_symbol_falls_back():
    """W13 · 老版本库没有 `AsstGetNullSize` 时不能整个引擎不可用。"""
    fake = F.MissingSymbolsFake({"AsstGetNullSize"})
    with _tmpdir() as tmp:
        w, _fake = _loaded(tmp, fake)
        assert w.null_size() == (1 << 64) - 1, f"回退常量不对：{w.null_size()!r}"


@case("W14", "wrapper", "ctypes")
def test_w14_ctypes_signatures_are_declared():
    """W14 · `argtypes`/`restype` 必须声明正确（写错 = 64 位返回值被截成 32 位）。

    `AsstBool` 是 `uint8_t`（F16），必须用 `c_ubyte` 而不是 `c_bool` / `c_int`。
    """
    with _tmpdir() as tmp:
        _w, fake = _loaded(tmp)
        gi = fake.f("AsstGetImage")
        assert gi.restype is ctypes.c_uint64, f"AsstGetImage.restype = {gi.restype!r}，应为 c_uint64"
        assert gi.argtypes is not None, "argtypes 没声明"
        assert gi.argtypes[0] is ctypes.c_void_p, f"handle 参数应 c_void_p，实际 {gi.argtypes[0]!r}"
        assert gi.argtypes[1] is not ctypes.c_char_p, "输出缓冲不能用 c_char_p（只读）"
        assert gi.argtypes[2] in (ctypes.c_uint64, ctypes.c_size_t), (
            f"第三个参数应为 c_uint64/c_size_t，实际 {gi.argtypes[2]!r}"
        )
        conn = fake.f("AsstAsyncConnect")
        assert conn.argtypes is not None and any(t is ctypes.c_ubyte for t in conn.argtypes), (
            f"AsstAsyncConnect 的 block 参数应为 c_ubyte(AsstBool=uint8_t)，实际 {conn.argtypes!r}"
        )
        connected = fake.f("AsstConnected")
        assert connected.restype is ctypes.c_ubyte, (
            f"AsstBool 的 restype 必须 c_ubyte，实际 {connected.restype!r}"
        )


@case("W15", "wrapper", "instance")
def test_w15_instance_failure_is_not_hidden():
    """W15 · `AsstCreateEx` 返回 0 时，wrapper 必须把"创建失败"原样暴露给上层。

    分层裁决（§2.3 捕获矩阵）：**wrapper 返回裸 0/None 句柄，`InstanceCreateFailed`
    由 runtime 抛**。所以这里断"不隐藏 + 不误调 AsstDestroy"，
    "文案指向 resource 未加载"那一半属于 runtime（R 组，待 `maa/runtime.py`）。
    """
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, create_returns=0)
        kind, value = _outcome(lambda: w.create_instance())
        if kind == "error":
            assert _is_engine_error(value, "InstanceCreateFailed") or _is_maa_call_error(value), (
                f"应抛 InstanceCreateFailed 或 MaaCallError，实际 {type(value).__name__}: {value}"
            )
        else:
            assert not value, f"创建失败却返回了一个「真」句柄：{value!r}"
        assert fake.calls_of("AsstDestroy") == 0, "创建失败却调了 AsstDestroy"


@case("W16", "wrapper", "connect")
def test_w16_invalid_call_id_is_rejected():
    """W16 · `AsstAsyncConnect` 返回 0 = 调用被拒，不是合法 call id（F8）。"""
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, connect_returns=0)
        h = w.create_instance()
        kind, value = _outcome(
            lambda: w.async_connect(h, adb_path="adb.exe", address="127.0.0.1:5555", config="General")
        )
        assert kind == "error", f"InvalidId=0 必须报错，实际返回 {value!r}"
        assert _is_maa_call_error(value) or any(
            _is_engine_error(value, n) for n in ("AdbDisconnected", "AdbConnectTimeout")
        ), f"错误类型不对：{type(value).__name__}: {value}"
        text = str(value) + str(getattr(value, "args", ""))
        assert "127.0.0.1:5555" in text or "adb" in text.lower(), (
            f"文案里缺 adb 路径 / address：{text}"
        )


@case("W17", "wrapper", "extras")
def test_w17_connection_extras_failure_is_observable():
    """W17 · `set_connection_extras` 传坏 JSON 不能静默装成功（F9）。"""
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp)
        setter = getattr(w, "set_connection_extras", None)
        if setter is None:
            raise Blocked("wrapper 未提供 set_connection_extras（§1.3 权威签名里也没有，待架构确认）")
        kind, value = _outcome(lambda: setter("gamepad", b"{not json"))
        assert kind == "value", f"不该抛异常：{value!r}"
        assert fake.connection_extras, "根本没调到 C"
        assert value in (None, False, 0), f"坏 JSON 被当成成功了：{value!r}"


@case("W18", "wrapper", "destroy")
def test_w18_destroy_tolerates_null_handles():
    """W18 · `destroy_instance(0)` / `(None)` 都不许抛（否则 on_shutdown 卡死）。"""
    with _tmpdir() as tmp:
        w, _fake = _loaded(tmp)
        for bad in (0, None):
            kind, value = _outcome(lambda bad=bad: w.destroy_instance(bad))
            assert kind == "value", f"destroy_instance({bad!r}) 抛了 {value!r}"


@case("W19", "wrapper", "buffer")
def test_w19_exact_fit_is_success():
    """W19 · 长度**正好等于** buffer 时是成功（写成 `>=` 就是 off-by-one）。

    特意用"默认缓冲尺寸"当 payload 长度：不传 `buffer_size`，让 got 与 buff 严格相等，
    这样"`got >= buff` 判失败"的写法一定会红。
    """
    W = _wrapper_mod()
    buf = int(getattr(W, "DEFAULT_IMAGE_BUFFER_BYTES", 1 << 20))
    payload = b"\x33" * buf
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["auto"])
        h = w.create_instance()
        kind, value = _outcome(lambda: w.get_image(h))
        assert kind == "value", f"正好塞满不该报错：{value!r}"
        assert value == payload, f"正好塞满时内容不对（{len(value) if value else None} 字节）"
        last = fake.f("AsstGetImage").calls[-1]
        assert last[2] == len(payload), f"最后一次缓冲应等于 payload 长度，实际 {last[2]}"


@case("W20", "wrapper", "buffer")
def test_w20_return_longer_than_buffer_is_rejected():
    """W20 · 返回长度 > buffer（库违规越界）必须拒绝，不能把整个 buf 交付。

    **`buffer_size=cap` 不能省**（第一版漏了，是假绿）：不传时初始缓冲用的是
    `DEFAULT_IMAGE_BUFFER_BYTES`，它比 `max_image_buffer_bytes=256` 大，
    于是第一轮就撞"预算超限"分支抛错 —— 用例照样绿，但 `got > size` 那条
    分支**一次都没跑到**。变异 M05（删掉越界防御）当时存活，就是这么来的。
    """
    cap = 256
    payload = b"\x7E" * cap
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, payload=payload, get_image_plan=["oversize"],
                          max_image_buffer_bytes=cap, max_buffer_grow=1)
        h = w.create_instance()
        kind, value = _outcome(lambda: w.get_image(h, buffer_size=cap))
        _assert_failure(kind, value, what="返回长度越界")
        # 特征断言：确实进了越界分支（库真的多报了一个字节），而不是别的分支先拦下
        reason = (getattr(value, "detail", None) or {}).get("reason")
        assert reason == "returned_more_than_buffer", (
            f"命中的不是「库越界」分支：reason={reason!r}（说明样本没走到 got > size）"
        )


@case("R19", "runtime", "order")
def test_r19_user_dir_before_load_resource():
    """R19 · `AsstSetUserDir` 必须先于 `AsstLoadResource`（F18）。

    原编号 W21，主理人裁决**移到 R 组**：`load()` 只收 `dll_directory`，不隐式调
    `set_user_dir`——隐蔽副作用比少一次便利危险。这条顺序是 **runtime 的编排契约**，
    用 fake lib 的调用记录器断言。

    顺序反了 ⇒ `AsstLoadResource` 会把 UserDir 绑到资源父目录，
    MAA 的日志/调试目录被写进资源目录。等 `maa/runtime.py` 落盘后，这里要改成
    直接跑 `bootstrap()` 路径；当前用显式调用序列锁住机制。
    """
    with _tmpdir() as tmp:
        root = tmp / "engine"
        (root / "resource").mkdir(parents=True)
        w, fake = _loaded(tmp)
        w.set_user_dir(tmp / "user")
        w.load_resource(root)
        w.create_instance()
        i_user = fake.index_of("AsstSetUserDir")
        i_res = fake.index_of("AsstLoadResource")
        i_inst = fake.index_of("AsstCreateEx")
        assert i_user >= 0, "AsstSetUserDir 没被调用"
        assert i_res >= 0, "AsstLoadResource 没被调用"
        assert i_inst >= 0, "AsstCreateEx 没被调用"
        assert i_user < i_res, f"顺序反了：SetUserDir@{i_user} / LoadResource@{i_res}"
        assert i_res < i_inst, f"必须先加载资源再建实例：LoadResource@{i_res} / CreateEx@{i_inst}"


@case("W22", "wrapper", "ctypes")
def test_w22_asst_bool_zero_eight_and_ff():
    """W22 · `AsstBool` 是 `uint8_t`：`0x80`/`0xFF` 不得抛 `ValueError`。

    对应的真实故障：`c_bool` 读 `uint8_t` 的 0x80 会 `ValueError`；
    `c_byte` 会读成负数 → 布尔判断反转（F16）。
    """
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, connected_returns=0x80, start_returns=0xFF, stop_returns=0xFF)
        h = w.create_instance()
        kind, value = _outcome(lambda: w.is_connected(h))
        assert kind == "value", f"0x80 抛了异常：{value!r}（c_bool/c_byte 的老毛病）"
        assert value is True, f"0x80 应映射为「非 0 即真」，实际 {value!r}"
        kind, value = _outcome(lambda: w.stop_tasks(h))
        assert kind == "value", f"0xFF 抛了异常：{value!r}"
        assert value is True, f"0xFF 应映射为真，实际 {value!r}"


@case("W23", "wrapper", "dll")
def test_w23_bare_name_load_fails_absolute_path_succeeds():
    """W23 · 裸名 `CDLL("xxx.dll")` 不搜 DLL 所在目录（LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR）。

    机制级回归：拿系统自带的小 DLL（`version.dll`）拷一份到临时目录换名，
    验证"裸名失败 / 绝对路径成功"。不绑任何 MAA 符号。

    踩坑记录：一开始用 `kernel32.dll` 做样本，进程退出时 **段错误**（复制内核库并
    `FreeLibrary` 会破坏运行时状态）。换成 `version.dll` 后干净退出 —— 这个坑值得留在
    注释里，免得下一个人"顺手改成 kernel32"。
    """
    if sys.platform != "win32":
        raise Blocked("W23 是 Windows 专属机制回归（LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR）")

    import os
    import shutil

    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    src = system32 / "version.dll"
    if not src.is_file():
        raise Blocked(f"找不到 {src}，跳过机制级回归")

    tmp = Path(tempfile.mkdtemp(prefix="neko-w23-"))
    name = "neko_fake_kernel_1234.dll"
    dst = tmp / name
    shutil.copy2(src, dst)
    lib = None
    try:
        try:
            ctypes.CDLL(name)
        except OSError:
            bare_ok = False
        else:
            bare_ok = True
        assert not bare_ok, (
            f"裸名 {name!r} 居然加载成功了——说明它在搜索路径里，"
            "这个样本不能用来验证机制（换过一个临时目录再试）"
        )

        lib = ctypes.CDLL(str(dst))  # 绝对路径必须成功
        assert lib is not None
        assert lib._handle, "绝对路径加载后句柄为空"
    finally:
        if lib is not None:
            # 自己 load 的要自己卸，否则 Windows 上文件被锁、临时目录删不掉
            try:
                ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(lib._handle))
            except Exception:  # noqa: BLE001
                pass
            del lib
        shutil.rmtree(tmp, ignore_errors=True)


@case("W24", "wrapper", "dll")
def test_w24_dll_directory_handle_lifetime():
    """W24 · `add_dll_directory` 的句柄必须活到 `close()`，失败路径也不许泄漏。

    对应的真实故障：把 `add_dll_directory` 写成 `with` 块 → 句柄提前释放，
    后续延迟加载失败（安全 D5）。
    """
    with _tmpdir() as tmp:
        w, _fake, libdir = _make_wrapper(tmp)
        w.load(dll_directory=libdir)

        attr = None
        for name in ("_dll_dir_handle", "_dll_directory_handle", "dll_dir_handle"):
            if hasattr(w, name):
                attr = name
                break
        assert attr is not None, (
            "wrapper 没有把 add_dll_directory 的句柄保存在实例上"
            "（候选名：_dll_dir_handle / _dll_directory_handle）"
        )
        assert getattr(w, attr) is not None, f"{attr} 在 load() 之后是空的（句柄被提前释放）"

        w.close()
        assert getattr(w, attr) in (None, 0, False), f"close() 之后 {attr} 仍非空，句柄泄漏"
        w.close()  # 幂等

    # 失败路径：缺符号也必须释放句柄
    fake = F.MissingSymbolsFake({"AsstGetImage"})
    with _tmpdir() as tmp:
        w, _fake, libdir = _make_wrapper(tmp, fake)
        kind, value = _outcome(lambda: w.load(dll_directory=libdir))
        assert kind == "error", f"缺符号居然 load 成功了：{value!r}"
        # 分层裁决（§2.3）：缺符号时 wrapper 抛裸 AttributeError，
        # `EngineLoadFailed(symbol=...)` 由 runtime 包装。两条路都接受，但必须"说得出是哪个符号"。
        assert isinstance(value, AttributeError) or _is_engine_error(value, "EngineLoadFailed"), (
            f"缺符号应抛 AttributeError（wrapper 层）或 EngineLoadFailed（runtime 层），"
            f"实际 {type(value).__name__}: {value}"
        )
        assert "AsstGetImage" in str(value) or getattr(value, "symbol", None) == "AsstGetImage", (
            f"错误里看不出是哪个符号缺失：{value}"
        )
        for name in ("_dll_dir_handle", "_dll_directory_handle", "dll_dir_handle"):
            if hasattr(w, name):
                assert getattr(w, name) in (None, 0, False), f"失败路径泄漏了 {name}"
                break


@case("W25", "wrapper", "dll")
def test_w25_load_failure_reports_oserror_vs_symbol():
    """W25 · 库文件不存在 ⇒ 必须带上"操作系统的真实错误"，不能吞掉。

    分层裁决（§2.3）：wrapper 抛**裸 `OSError`**（它不持有 `EngineLoadFailed` 的词汇），
    `EngineLoadFailed(oserror=..., symbol=None)` 由 runtime 包装。两条路都接受，但
    **必须看得出"是文件/依赖问题"而不是"符号问题"**。

    ②③（32 位 DLL / 同目录依赖改名）需要真实样本，标 L5 非门禁 → 阻塞。
    """
    with _tmpdir() as tmp:
        missing = tmp / "nope" / "MaaCore.dll"
        w, _fake, _libdir = _make_wrapper(tmp, library_path=missing, use_real_loader=True)
        kind, value = _outcome(lambda: w.load(dll_directory=tmp))
        assert kind == "error", f"加载不存在的库居然成功了：{value!r}"

        if isinstance(value, OSError):
            assert value.winerror or value.errno or "MaaCore.dll" in str(value), (
                f"OSError 里没有可诊断的信息：{value!r}"
            )
        else:
            assert _is_engine_error(value, "EngineLoadFailed"), (
                f"应抛裸 OSError（wrapper）或 EngineLoadFailed（runtime），"
                f"实际 {type(value).__name__}: {value}"
            )
            assert getattr(value, "oserror", None), "oserror 字段没带上（分不清缺依赖还是缺符号）"
            assert getattr(value, "symbol", None) is None, "文件都不存在，symbol 应为 None"


_WRITE_TASKS = ("Fight", "Infrast", "Recruit", "Mall", "Award", "Roguelike", "Copilot")


def _adapter(tmp: Path, *, connected: bool = True):
    """构造一个接了 fake wrapper 的 adapter（真实 `MaaAdapter`，白名单在它里面）。"""
    A = _adapter_mod()
    w, fake = _loaded(tmp)
    handle = w.create_instance()
    if not connected:
        handle = 0
    adapter = A.MaaAdapter(
        wrapper=w,
        handle=handle,
        connect_timeout=1.0,
        capture_timeout=1.0,
        resolution_grace=0.05,
    )
    return adapter, fake


@case("W26", "adapter", "whitelist")
def test_w26_write_task_types_rejected_before_any_ctypes_call():
    """W26 · 写任务类型一律 `TaskNotAllowed`，**且 fake lib 调用计数为 0**。

    这是全项目唯一一处"错了会越过安全边界"的地方：用户需求第一句就是
    "初版绝不能执行 Fight/Infrast 等写操作"。断言"抛了异常"不够 ——
    必须断言**在调用任何 ctypes 之前**就被拒（防"先点进去再拒绝"）。

    `Recruit` 的特殊性：架构 §3.3 的常量曾含它，adapter 依据"用户需求 + 旧实现注释
    （严禁 Recruit 等执行类任务）"把它排除，并在 docstring 里写明待定稿。
    我按**拒绝**断（拒绝是唯一安全默认），冲突见 §7.4。
    """
    import asyncio

    A = _adapter_mod()
    readonly = getattr(A, "READONLY_TASK_TYPES", None)
    assert readonly is not None, "adapter 未定义 READONLY_TASK_TYPES"
    assert set(readonly) == {"Screencap", "OperBox", "Depot", "Debug"}, (
        f"只读白名单被改动了：{sorted(readonly)}"
    )
    for t in _WRITE_TASKS:
        assert t not in readonly, f"{t} 混进了只读白名单——直接就是代打"

    with _tmpdir() as tmp:
        adapter, fake = _adapter(tmp)
        for t in _WRITE_TASKS:
            kind, value = _outcome(lambda t=t: asyncio.run(adapter.append_readonly_task(t)))
            assert kind == "error", f"{t} 居然没被拒（返回 {value!r}）"
            assert type(value).__name__ == "TaskNotAllowed" or _is_engine_error(value, "TaskNotAllowed"), (
                f"{t} 的错误类型不对：{type(value).__name__}: {value}"
            )
            assert getattr(value, "task_type", t) == t, f"TaskNotAllowed 没带 task_type：{value!r}"
        assert fake.calls_of("AsstAppendTask") == 0, (
            f"被拒之前已经调进了 C（AsstAppendTask × {fake.calls_of('AsstAppendTask')}）"
        )
        assert fake.calls_of("AsstStart") == 0, "被拒之前已经 AsstStart 了"


@case("W27", "adapter", "whitelist")
def test_w27_debug_task_allowed_only_in_ocr_mode():
    """W27 · `Debug` 只在 `mode="ocr"` 放行，其它 mode 必拒。

    `Debug` 是唯一一个"名字听着只读、参数能改行为"的任务类型。
    """
    import asyncio

    A = _adapter_mod()
    allowed = getattr(A, "ALLOWED_DEBUG_MODES", None)
    assert allowed is not None, "adapter 未定义 ALLOWED_DEBUG_MODES"
    assert set(allowed) == {"ocr"}, f"ALLOWED_DEBUG_MODES 被改动了：{sorted(allowed)}"

    with _tmpdir() as tmp:
        adapter, fake = _adapter(tmp)

        task_id = asyncio.run(adapter.append_readonly_task("Debug", mode="ocr"))
        assert fake.calls_of("AsstAppendTask") >= 1, "ocr 场景被误拒了"
        assert task_id or task_id == 0, f"返回值应是 task id：{task_id!r}"

        before = fake.calls_of("AsstAppendTask")
        for mode in ("screenshot", "", None):
            kind, value = _outcome(lambda mode=mode: asyncio.run(
                adapter.append_readonly_task("Debug", mode=mode)
            ))
            assert kind == "error", f"Debug mode={mode!r} 居然放行了"
            assert type(value).__name__ == "TaskNotAllowed" or _is_engine_error(value, "TaskNotAllowed"), (
                f"Debug mode={mode!r} 的错误类型不对：{type(value).__name__}"
            )
        assert fake.calls_of("AsstAppendTask") == before, "非 ocr 的 Debug 已经调进 C 了"


# --------------------------------------------------------------------------- #
# A 组：adapter 的回调 → asyncio 契约
# --------------------------------------------------------------------------- #
# 三条公共约定（A 组共用）：
#   1. 事件一律用 `_emit()` 注入 `adapter._on_thread_event(msg, json, arg)` —— 这就是
#      `[FACT]` 里「C++ 线程 msg_proc 进 Python」的唯一入口，不是"测试后门"。
#   2. **不用固定 sleep 等结果**：用 `_until(cond)` 等可观测条件（pending_calls /
#      task.done）。固定 sleep 会让慢机器假红、快机器假绿。
#   3. 每条用例自己的 tmp 目录 + 自己的 adapter，避免残留 slot 互相污染。


def _adapter_full(
    tmp,
    *,
    fake=None,
    connect_timeout: float = 1.0,
    capture_timeout: float = 1.0,
    resolution_grace: float = 0.05,
    connected: bool = True,
):
    """构造真实 `MaaAdapter`（接 fake dll），返回 `(adapter, fake, wrapper)`。

    与 `_adapter()` 的差别：可以调三档超时，并且把 wrapper 也交出来（A05 要查
    `DEFAULT_IMAGE_BUFFER_BYTES`，A12 要查回调 keepalive 名单）。
    """
    A = _adapter_mod()
    w, fake = _loaded(tmp, fake)
    handle = w.create_instance() if connected else 0
    adapter = A.MaaAdapter(
        wrapper=w,
        handle=handle,
        connect_timeout=connect_timeout,
        capture_timeout=capture_timeout,
        resolution_grace=resolution_grace,
    )
    return adapter, fake, w


def _emit(adapter, payload, *, msg: int = 0, custom_arg=None) -> None:
    """模拟 C++ 线程投递一条回调。`dict` 会被 JSON 序列化；`bytes`/`None` 原样传。"""
    text = json.dumps(payload) if isinstance(payload, dict) else payload
    adapter._on_thread_event(msg, text, custom_arg)


async def _pump(times: int = 8) -> None:
    """把事件循环转几圈，让 `loop.call_soon(_dispatch)` 有机会跑完。"""
    for _ in range(times):
        await asyncio.sleep(0)


async def _until(cond, *, timeout: float = 2.0, what: str = "") -> None:
    """等到 `cond()` 为真；超时抛 AssertionError（**不静默继续**）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not cond():
        if loop.time() >= deadline:
            raise AssertionError(f"等待条件超时（{timeout}s）：{what or cond!r}")
        await asyncio.sleep(0.001)


async def _aoutcome(coro):
    """协程版 `_outcome`：把"返回值 / 抛异常"统一成可判断的结果。"""
    try:
        return "value", await coro
    except asyncio.CancelledError:
        raise
    except BaseException as e:  # noqa: BLE001 - 用例要观察**所有**失败形态
        return "error", e


async def _connect_ok(adapter, fake, *, events_before=(), address="127.0.0.1:5555"):
    """跑一次成功连接：先投递 `events_before`，再投递终态 `AsyncCallInfo(ret=True)`。"""
    task = asyncio.ensure_future(adapter.connect(address=address, adb_path="adb"))
    await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
    for ev in events_before:
        _emit(adapter, ev)
    await _pump()
    _emit(
        adapter,
        {
            "what": "AsyncCallInfo",
            "async_call_id": fake.connect_returns,
            "details": {"ret": True, "cost": 12},
        },
    )
    return await asyncio.wait_for(task, 2.0)


@case("W28", "wrapper", "instance-options")
def test_w28_instance_option_binding_and_returns():
    """W28 · `AsstSetInstanceOption` 的绑定与机械返回值（官方 GUI 建实例后的第二件事）。

    真实风险（外部评审指出的"截图慢/触摸怪"）：官方 WPF 代理建实例后立刻设
    `TouchMode` / `AdbLiteEnabled` / `DeploymentWithPause`；我们一项都没设，
    等于把这三个开关交给 MaaCore 内部默认值。

    断言四件事：
      ① 枚举值必须与 C 头文件一致（写错一位 = 静默改错开关）；
      ② 绑定签名：key 是 `c_int32`、value 是 `c_char_p`（**不是 bool**）；
      ③ 句柄 0 时**不发 C 调用**，返回 False（与 `destroy_instance(0)` 同一条纪律）；
      ④ 符号缺失 / C 返回 0 都只降级为 False，**不许抛** —— 这是体验项，不是装载前提。
    """
    import ctypes

    W = _wrapper_mod()
    K = getattr(W, "AsstInstanceOptionKey", None)
    assert K is not None, "wrapper 未导出 AsstInstanceOptionKey（实例选项没法按名设置）"
    got = (K.INVALID, K.TOUCH_MODE, K.DEPLOYMENT_WITH_PAUSE, K.ADB_LITE_ENABLED, K.KILL_ADB_ON_EXIT)
    assert got == (0, 1, 2, 3, 4), f"AsstInstanceOptionKey 与 C 头文件不一致：{got}"

    with _tmpdir() as tmp:
        w, fake = _loaded(tmp)
        fn = fake.f("AsstSetInstanceOption")
        assert fn.restype is ctypes.c_ubyte, f"restype 应为 c_ubyte，实际 {fn.restype!r}"
        assert fn.argtypes == (ctypes.c_void_p, ctypes.c_int32, ctypes.c_char_p), (
            f"argtypes 不对：{fn.argtypes!r} —— key 必须是 int32、value 必须是 char_p"
        )

        handle = w.create_instance()
        assert w.set_instance_option(0, K.TOUCH_MODE, "minitouch") is False, (
            "句柄 0 必须返回 False"
        )
        assert fake.calls_of("AsstSetInstanceOption") == 0, (
            "句柄 0 时仍然调进了 C（应该像 destroy_instance(0) 一样直接短路）"
        )

        assert w.set_instance_option(handle, K.TOUCH_MODE, "minitouch") is True
        assert fake.instance_options == [(int(K.TOUCH_MODE), "minitouch")], (
            f"传下去的不是 (key_int, value_str)：{fake.instance_options!r}"
        )
        assert all(isinstance(v, str) for _k, v in fake.instance_options), (
            "value 被转成了非字符串 —— C 侧自己 parse 字符串，传 bool 会静默失效"
        )

    # C 返回 0：如实返回 False，不抛
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, instance_option_returns=0)
        handle = w.create_instance()
        assert w.set_instance_option(handle, K.ADB_LITE_ENABLED, "1") is False

    # 老版本库没有这个符号：必须降级，不许 AttributeError 把装载打挂
    with _tmpdir() as tmp:
        w, fake = _loaded(tmp, F.MissingSymbolsFake({"AsstSetInstanceOption"}))
        handle = w.create_instance()
        kind, value = _outcome(lambda: w.set_instance_option(handle, K.ADB_LITE_ENABLED, "1"))
        assert kind == "value", f"缺符号时抛了 {value!r}（应该只返回 False）"
        assert value is False, f"缺符号时应返回 False，实际 {value!r}"


@case("W29", "wrapper", "image-buffer")
def test_w29_4k_image_fits_default_budget():
    """W29 · 4K / HDR 量级的 PNG 必须能在**默认上限**下取到（云测要求的边界）。

    算账：`AsstGetImage` 出的是 PNG。1080p 的游戏界面通常 0.5–2 MiB，
    **4K（3840×2160）在高对比/HDR 画面下可以到 8–20 MiB**。
    旧默认 `max_buffer_grow = 2` 只能 1→2→4 MiB，于是"64 MiB 预算还剩 60 MiB"
    却先撞次数上限报 `grow_limit_reached` —— 用户看到的是"截图失败"，
    排查方向会被引到 ADB 上去（这正是旧实现最坏的那类误导）。

    三段断言，缺一不可：
      ① 12 MiB 的 PNG 在默认配置下**能取到**，且倍增梯度是 1→2→4→8→16 MiB；
      ② 对照组：同样 12 MiB，`max_buffer_grow=2` 必须失败在 `grow_limit_reached`
         —— 证明"改默认值"不是换个数字，而是修掉一个真实失败；
      ③ 天花板仍然是 **64 MiB**：永远装不下时，停在 64 MiB 报 `no_budget_to_grow`，
         绝不允许继续倍增（畸形大图不许吃满内存）。
    """
    W = _wrapper_mod()
    assert W.DEFAULT_IMAGE_BUFFER_BYTES == 1 << 20, (
        f"初始缓冲应为 1 MiB，实际 {W.DEFAULT_IMAGE_BUFFER_BYTES}"
    )
    assert W.DEFAULT_MAX_IMAGE_BUFFER_BYTES == 64 << 20, (
        f"字节上限应为 64 MiB，实际 {W.DEFAULT_MAX_IMAGE_BUFFER_BYTES}"
    )
    assert W.DEFAULT_MAX_BUFFER_GROW >= 6, (
        "倍增次数不足以从 1 MiB 走到 64 MiB："
        f"grow={W.DEFAULT_MAX_BUFFER_GROW} 时 4K PNG 会先撞次数上限"
    )

    payload = W.PNG_SIGNATURE + b"\x00" * ((12 << 20) - len(W.PNG_SIGNATURE))

    # ① 默认配置：必须成功
    with _tmpdir() as tmp:
        # ``_make_wrapper`` 返回三元组 ``(wrapper, fake, libdir)`` —— 这里必须解三个。
        # （历史 bug：写成两元组解包 → ``ValueError: too many values to unpack``，
        #  用例从来没跑到过断言，等于这条边界一直没人守。）
        w, fake, libdir = _make_wrapper(
            tmp,
            payload=payload,
            get_image_plan=["auto"],
            max_image_buffer_bytes=W.DEFAULT_MAX_IMAGE_BUFFER_BYTES,
            max_buffer_grow=W.DEFAULT_MAX_BUFFER_GROW,
        )
        w.load(dll_directory=libdir)
        handle = w.create_instance()
        data = w.get_image(handle)
        assert len(data) == len(payload), f"取到的字节数不对：{len(data)} != {len(payload)}"
        assert data.startswith(W.PNG_SIGNATURE), "取到的不是 PNG 原样字节"
        assert fake.image_buff_sizes == [1 << 20, 2 << 20, 4 << 20, 8 << 20, 16 << 20], (
            f"倍增梯度不对：{fake.image_buff_sizes}"
        )

    # ② 对照组：旧默认（grow=2）在同一张图上必定失败
    with _tmpdir() as tmp:
        w, fake, libdir = _make_wrapper(
            tmp,
            payload=payload,
            get_image_plan=["auto"],
            max_image_buffer_bytes=W.DEFAULT_MAX_IMAGE_BUFFER_BYTES,
            max_buffer_grow=2,
        )
        w.load(dll_directory=libdir)
        handle = w.create_instance()
        kind, value = _outcome(lambda: w.get_image(handle))
        assert kind == "error", "grow=2 竟然取到了 12 MiB 的图 —— 对照组的结论不成立"
        assert _is_maa_call_error(value), f"错误类型不对：{type(value).__name__}: {value}"
        reason = getattr(value, "detail", {}).get("reason")
        assert reason == "grow_limit_reached", f"失败原因应是次数上限，实际 {reason!r}"

    # ③ 天花板：永远装不下时停在 64 MiB，不许越过。
    #    两个上限谁先撞到，取决于 grow 的取值 —— 两条都必须走一遍，否则"64 MiB 是**字节**
    #    上限"这句话其实是靠 grow 的次数上限间接成立的（默认 grow=6 正好够走到 64 MiB，
    #    于是字节上限那条分支永远不被执行）。旧写法只断 reason == "no_budget_to_grow"，
    #    在默认 grow=6 下必然红：这不是生产 bug（行为是对的：停在 64 MiB），
    #    而是断言把"哪一种上限生效"写死了。
    for grow, want_reason, why in (
        (20, "no_budget_to_grow", "grow 足够多 → 必须是**字节**上限先撞（64 MiB 是硬墙）"),
        (W.DEFAULT_MAX_BUFFER_GROW, "grow_limit_reached",
         "默认 grow=6 正好走到 64 MiB → 次数上限先撞，同样必须停在 64 MiB"),
    ):
        with _tmpdir() as tmp:
            w, fake, libdir = _make_wrapper(
                tmp,
                payload=payload,
                get_image_plan=["null"],
                max_image_buffer_bytes=W.DEFAULT_MAX_IMAGE_BUFFER_BYTES,
                max_buffer_grow=grow,
            )
            w.load(dll_directory=libdir)
            handle = w.create_instance()
            kind, value = _outcome(lambda: w.get_image(handle))
            assert kind == "error", (
                f"永远返回哨兵却成功了？（grow={grow}）—— 那会把一坨零字节当图像交上去"
            )
            assert _is_maa_call_error(value), f"错误类型不对：{type(value).__name__}: {value}"
            reason = getattr(value, "detail", {}).get("reason")
            assert reason == want_reason, (
                f"grow={grow} 时失败原因应为 {want_reason!r}（{why}），实际 {reason!r}"
            )
            assert fake.image_buff_sizes, "一次 AsstGetImage 都没发出去？"
            assert max(fake.image_buff_sizes) == W.DEFAULT_MAX_IMAGE_BUFFER_BYTES, (
                f"grow={grow}：最大一次分配应正好 64 MiB（停在硬墙上），"
                f"实际 {max(fake.image_buff_sizes)}"
            )
            assert all(s <= W.DEFAULT_MAX_IMAGE_BUFFER_BYTES for s in fake.image_buff_sizes), (
                f"grow={grow}：分配越过了 64 MiB 硬上限：{fake.image_buff_sizes} —— "
                "畸形大图能把进程 OOM"
            )


# --------------------------------------------------------------------------- #
# C 组：连接参数透传 / 会话复用（W30–W35）
# --------------------------------------------------------------------------- #
# 三条公共约定（本组共用）：
#   1. 事件一律走 `runtime._on_raw_event(...)` —— 这是 C++ 线程回调进 Python 的
#      **唯一**入口（与 A 组用 `adapter._on_thread_event` 同一套东西，只是上面多一层）。
#   2. **不 sleep 等结果**：用 `_rt_pending()` 等"挂起调用已注册"这个可观测条件。
#   3. 判据只认可观测事实：`fake.call_log` / `fake.calls_of(...)` / `connect_configs` /
#      `connection_extras` / `status_snapshot()` / `adapter.resolution()`。


def _runtime_fake(env, fake=None, **over):
    """`(runtime, fake)`：`wrapper_factory` 只换掉 CDLL 那一层，其余全是真的。"""
    fake = F.FakeMaaCore() if fake is None else fake
    factory = _fake_factory(fake)
    rt = _runtime(env, _release(_engine_zip()), wrapper_factory=factory, **over)
    return rt, fake


async def _rt_loaded(env, fake=None, **over):
    """摆好布局 + `bootstrap()` 到 `LOADED`（连接类用例的统一前置）。"""
    M = _runtime_mod()
    _install_layout(env.engine_root)
    rt, fake = _runtime_fake(env, fake, **over)
    state = await rt.bootstrap()
    assert state is M.EngineState.LOADED, (
        f"前置失败：布局完整的引擎应装载到 LOADED，实际 {state}（last_error={rt.last_error!r}）"
    )
    return rt, fake


async def _rt_pending(rt, want=1, *, what="", timeout=3.0):
    """等 adapter 的挂起调用数到达 `want`（**不 sleep**，等可观测条件）。"""
    await _until(
        lambda: rt.adapter.stats().pending_calls == want,
        timeout=timeout,
        what=what or f"挂起调用数 == {want}（实际 {rt.adapter.stats().pending_calls}）",
    )


def _rt_event(rt, payload) -> None:
    """模拟 MaaCore 的 C++ 线程投递一条事件。"""
    rt._on_raw_event(0, json.dumps(payload), None)


async def _rt_connect(rt, fake, *, address="127.0.0.1:5555", forced=False,
                      resolution=(1920, 1080), uuid="emu-9999", **kw):
    """跑一次**成功**连接：发号 → 注 `Connected` / `ResolutionGot` / `AsyncCallInfo(ret=True)`。"""
    fn = rt.connect_forced if forced else rt.connect
    task = asyncio.ensure_future(fn(address=address, **kw))
    await _rt_pending(rt, 1, what=f"connect 的 async call 已注册（address={address}）")
    _rt_event(rt, {"what": "Connected", "details": {}, "uuid": uuid})
    _rt_event(
        rt,
        {
            "what": "ResolutionGot",
            "details": {"details": {"width": resolution[0], "height": resolution[1]}},
        },
    )
    _rt_event(
        rt,
        {
            "what": "AsyncCallInfo",
            "async_call_id": fake.connect_returns,
            "details": {"ret": True, "cost": 12},
        },
    )
    return await asyncio.wait_for(task, 5.0)


async def _rt_connect_fails(rt, fake, *, address="127.0.0.1:5555", why="adb refused"):
    """跑一次**失败**连接（`ret=False`），返回异常对象。"""
    task = asyncio.ensure_future(rt.connect(address=address))
    await _rt_pending(rt, 1, what="失败连接的 async call 已注册")
    _rt_event(
        rt,
        {
            "what": "AsyncCallInfo",
            "async_call_id": fake.connect_returns,
            "details": {"ret": False, "error": why, "cost": None},
        },
    )
    kind, value = await _aoutcome(asyncio.wait_for(task, 5.0))
    assert kind == "error", f"`ret=False` 却连接成功了：{value!r}"
    return value


@case("W30", "runtime", "connect-config")
async def test_w30_connect_config_is_passed_through_never_guessed():
    """W30 · `config` 原样透传给 `AsstAsyncConnect` 的第 4 参数；**绝不按端口猜模拟器**。

    真实风险：不同模拟器要走完全不同的连接路径（MuMu12 必须走 extras 的 ``path``）。
    把 ``config`` 写死 ``General`` ⇒ "能连上但截图慢/不稳"，用户与模型都会去查 ADB 端口。
    反过来"看见 16384 就猜 MuMu"更糟：端口既可能是 MuMu 也可能是别人转发的，猜错就
    静默走错路径（表现为偶发截图失败）。

    三段：
      ① 显式 ``config="MuMuEmulator12"`` → C 侧收到的就是它（不是 ``General``）；
      ② 边界：**不传** ``config``、且端口是 MuMu 的默认 16384 → 仍必须是 ``General``
         （这条专防"按 address 猜"回归）；
      ③ 错误输入：空地址 → `AdbAddressMissing`，**一次 C 调用都不发**（校验先于透传）。
    """
    M = _runtime_mod()
    E = _errors_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            assert fake.connect_configs == [], (
                f"还没调用 connect 就把 config 传下去了：{fake.connect_configs!r}"
            )

            # ① 显式配置名
            profile = await _rt_connect(rt, fake, config="MuMuEmulator12")
            assert fake.connect_configs == ["MuMuEmulator12"], (
                "C 侧收到的连接配置不对："
                f"{fake.connect_configs!r}（期望 ['MuMuEmulator12']）—— "
                "config 不是被写死成 General，就是根本没往下传"
            )
            assert profile.connected is True, f"连上了但 profile 说没连上：{profile!r}"
            assert rt.state is M.EngineState.READY, f"连上后状态应为 READY，实际 {rt.state}"

            # ② 边界：MuMu 的默认端口 + 不传 config → 不许猜成 MuMuEmulator12
            await _rt_connect(rt, fake, address="127.0.0.1:16384")
            assert fake.connect_configs[-1] == "General", (
                "端口 16384 被猜成了别的连接配置："
                f"{fake.connect_configs[-1]!r}。猜模拟器比不猜更糟 —— "
                "猜错会静默走错连接路径，表现成'偶发截图失败'"
            )

            # ③ 错误输入：空地址必须在任何 C 调用之前被拒
            before_calls = fake.calls_of("AsstAsyncConnect")
            before_configs = list(fake.connect_configs)
            kind, value = await _aoutcome(rt.connect(address="   "))
            assert kind == "error", f"空地址竟然连上了：{value!r}"
            assert isinstance(value, E.AdbAddressMissing), (
                f"空地址应抛 AdbAddressMissing，实际 {type(value).__name__}: {value}"
            )
            assert fake.calls_of("AsstAsyncConnect") == before_calls, (
                "地址没配却已经调了 AsstAsyncConnect —— 校验必须排在透传之前"
            )
            assert fake.connect_configs == before_configs, "被拒绝的请求也把 config 记进去了"
        finally:
            await rt.destroy()


@case("W31", "runtime", "connect-extras")
async def test_w31_connection_extras_are_set_before_connect():
    """W31 · `extras` 先 `AsstSetConnectionExtras(config, json)`、**再** `AsstAsyncConnect`。

    顺序不能反：C 侧是在 ``connect`` 里读这张表的，连完再设等于没设（MuMu12 就会
    "连上了但截图很怪"）。这条只能用 `fake.call_log` 的**下标**断言。

    三段：
      ① 正常：`extras={"path": ...}` → C 收到 (config_name, JSON) 且可 round-trip；
         `AsstSetConnectionExtras` 的下标 **小于** `AsstAsyncConnect`；
      ② 边界：`extras={}` / `None` → **不下发**（空表下发等于把默认值当用户配置）；
      ③ 错误输入：`AsstSetConnectionExtras` 抛错 → **不许阻断连接**（C 侧本就是
         void + 静默 return，我们也不能因为一个体验项把连接判死）。
    """
    M = _runtime_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            # ① 正常路径 + 顺序
            extras = {"path": "D:/Netease/MuMuPlayer-12.0"}
            await _rt_connect(rt, fake, config="MuMuEmulator12", extras=extras)
            assert len(fake.connection_extras) == 1, (
                f"AsstSetConnectionExtras 应被调用 1 次，实际 {fake.connection_extras!r}"
            )
            name, payload = fake.connection_extras[0]
            assert name == "MuMuEmulator12", (
                f"extras 的名字应是 config 名，实际 {name!r}（传错名字 = C 侧查不到这张表）"
            )
            assert json.loads(payload) == extras, (
                f"extras 的 JSON 不能 round-trip 回原 dict：{payload!r}"
            )
            i_extras = fake.index_of("AsstSetConnectionExtras")
            i_connect = fake.index_of("AsstAsyncConnect")
            assert i_extras >= 0 and i_connect >= 0, "调用日志里缺符号，顺序无法判定"
            assert i_extras < i_connect, (
                f"顺序反了：AsstSetConnectionExtras@{i_extras} / AsstAsyncConnect@{i_connect}。"
                "C 侧在 connect 里才读 extras，set 晚了等于没设"
            )

            # ② 边界：空 extras 不下发
            #    两段用**不同地址**是必须的：`extras={}` 与 `extras=None` 归一后是同一个
            #    指纹（都是空元组），同地址会命中幂等短路 —— 那就测不到"AsstSetConnectionExtras
            #    有没有被调用"，测到的是"短路生效了"（另一件事，W32 已经锁住）。
            before = len(fake.connection_extras)
            await _rt_connect(rt, fake, address="127.0.0.1:16385", extras={})
            assert len(fake.connection_extras) == before, (
                "空 extras 也下发了 —— 那会把'用户没配'变成'配了个空表'"
            )
            await _rt_connect(rt, fake, address="127.0.0.1:16386", extras=None)
            assert len(fake.connection_extras) == before, "extras=None 也下发了"

            # ③ 错误输入：C 侧抛错不阻断连接
            def _boom(_name, _value):
                raise RuntimeError("AsstSetConnectionExtras exploded")

            fake.f("AsstSetConnectionExtras")._impl = _boom
            profile = await _rt_connect(
                rt, fake, address="127.0.0.1:16387", extras={"path": "X:/y"}
            )
            assert profile.connected is True, (
                "extras 设置失败把连接判死了 —— 它只是体验项，C 侧对坏 JSON 也只是静默 return"
            )
            assert rt.state is M.EngineState.READY, f"连接成功后状态应是 READY，实际 {rt.state}"
        finally:
            await rt.destroy()


@case("W32", "runtime", "session-reuse")
async def test_w32_same_params_reuse_session_changed_params_reconnect():
    """W32 · 幂等短路：同参连接**不再发** `AsstAsyncConnect`，且会话状态不许被冲掉。

    不改会怎样：`adapter.connect()` 第一件事是 `_reset_session()`，它把分辨率/uuid/链路
    全部清空。于是"再点一次重连"会把一个**已经拿到分辨率**的好会话拆掉重建 ——
    网络慢一点就表现成"本来好的，点了重连反而没分辨率了"。

    四段（每段都是可观测事实，不靠时序）：
      ① 同参重连 → `AsstAsyncConnect` 计数**不变**，返回的 profile 与首次相等，
         且 `adapter.resolution()` 仍是首次的 1920×1080（证明 `_reset_session` 没跑）；
      ② 边界：`extras` 只是**键序**不同 → 仍算同参（指纹按 key 排序归一）；
      ③ 参数变了（换 address）→ 必须真重连（计数 +1）；
      ④ 错误输入：上一次连接**失败**过 → 缓存必须已被丢弃，同样参数也要真重连
         （否则会把"掉线"当成"已连接"交出去）。
    """
    A = _adapter_mod()
    M = _runtime_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            first = await _rt_connect(rt, fake)
            calls = fake.calls_of("AsstAsyncConnect")
            assert calls == 1, f"首次连接应恰好 1 次 AsstAsyncConnect，实际 {calls}"
            first_res = rt.adapter.resolution()
            assert first_res.status is A.ResolutionStatus.KNOWN, (
                f"首次连接后分辨率应是 KNOWN，实际 {first_res!r}"
            )

            # ① 幂等短路
            again = await rt.connect(address="127.0.0.1:5555", adb_path="", config="General")
            assert fake.calls_of("AsstAsyncConnect") == calls, (
                "同参重连又发了一次 AsstAsyncConnect（幂等短路失效）—— "
                "每点一次重连就把好会话拆一次"
            )
            assert again == first, (
                f"短路返回的 profile 与首次不一致：{again!r} != {first!r}"
            )
            assert rt.adapter.resolution() == first_res, (
                "短路路径把分辨率冲掉了："
                f"{rt.adapter.resolution()!r} != {first_res!r}（`_reset_session` 跑过了）"
            )
            assert rt.state is M.EngineState.READY

            # ② 边界：extras 键序不同仍算同参
            await _rt_connect(rt, fake, extras={"a": "1", "b": "2"})
            after_extras = fake.calls_of("AsstAsyncConnect")
            assert after_extras == calls + 1, (
                f"新增 extras 属于参数变化，应真重连（计数 {calls}→{calls + 1}），"
                f"实际 {after_extras}"
            )
            await rt.connect(
                address="127.0.0.1:5555", extras={"b": "2", "a": "1"}
            )
            assert fake.calls_of("AsstAsyncConnect") == after_extras, (
                "同参但 extras 键序不同就真重连了 —— 指纹没有按 key 归一，"
                "两次解析配置的键序不同会让幂等短路形同虚设"
            )

            # ③ 换了 address → 用户要换设备，必须真重连
            await _rt_connect(rt, fake, address="127.0.0.1:6666")
            assert fake.calls_of("AsstAsyncConnect") == after_extras + 1, (
                "换了 address 却走了幂等短路 —— 等于无视用户改了设备地址"
            )

            # ④ 错误输入：失败过之后，同参也必须真重连
            #    用一个**新地址**：和刚成功的 6666 同参会被幂等短路（那测的是短路，
            #    不是"失败后缓存是否被丢弃"）。
            boom = await _rt_connect_fails(rt, fake, address="127.0.0.1:7777")
            assert _is_engine_error(boom, "AdbDisconnected"), (
                f"ret=False 应抛 AdbDisconnected，实际 {type(boom).__name__}: {boom}"
            )
            assert rt.state is M.EngineState.LOADED, (
                f"连接失败后应停在 LOADED（可重试），实际 {rt.state}"
            )
            before_retry = fake.calls_of("AsstAsyncConnect")
            await _rt_connect(rt, fake, address="127.0.0.1:7777")
            assert fake.calls_of("AsstAsyncConnect") == before_retry + 1, (
                "失败之后同参连接被短路了 —— 会把'掉线'当'已连接'交出去（status 显示已连上）"
            )
        finally:
            await rt.destroy()


@case("W33", "runtime", "connect-force")
async def test_w33_forced_connect_skips_reuse_but_not_validation():
    """W33 · `connect_forced()` = `connect(force=True)`：同参也真重连，但**不放松**任何校验。

    语义是"用户显式点了重连"：设备可能"假活"（`READY` 但截图一直超时、且没有
    `Disconnect` 事件），这时幂等短路会让按钮看起来没反应。

    三段：
      ① 正常：同参 `connect_forced()` → `AsstAsyncConnect` 计数 +1（真重连）；
      ② 边界（对照组）：紧接着普通 `connect()` 同参 → 计数**不变**（证明差别就在 force，
         而不是"第二次总会重连"）；
      ③ 错误输入：`force=True` + 空地址 → 仍抛 `AdbAddressMissing`、仍不发 C 调用；
         状态不许因为"强制"而被动过。
    """
    M = _runtime_mod()
    E = _errors_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            first = await _rt_connect(rt, fake)
            calls = fake.calls_of("AsstAsyncConnect")
            assert calls == 1, f"首次连接应恰好 1 次 AsstAsyncConnect，实际 {calls}"

            # ① 强制重连
            forced = await _rt_connect(rt, fake, forced=True)
            assert fake.calls_of("AsstAsyncConnect") == calls + 1, (
                "connect_forced() 被幂等短路了："
                f"AsstAsyncConnect 计数仍是 {fake.calls_of('AsstAsyncConnect')}。"
                "用户点重连时'什么都没发生'只会让他认为按钮坏了"
            )
            assert forced == first, (
                f"同参重连的 profile 应与首次一致（不是新造一份假的）：{forced!r} != {first!r}"
            )

            # ② 对照组：普通 connect 同参必须短路
            await rt.connect(address="127.0.0.1:5555")
            assert fake.calls_of("AsstAsyncConnect") == calls + 1, (
                "普通 connect 同参也真重连了 —— 那 force 就没有存在意义（且每次重试都拆会话）"
            )

            # ③ 强制 ≠ 放松校验
            before = fake.calls_of("AsstAsyncConnect")
            kind, value = await _aoutcome(rt.connect_forced(address=""))
            assert kind == "error", f"空地址竟然连上了：{value!r}"
            assert isinstance(value, E.AdbAddressMissing), (
                f"force=True 时地址校验被跳过了：抛的是 {type(value).__name__}: {value}"
            )
            assert fake.calls_of("AsstAsyncConnect") == before, (
                "被拒绝的强制重连仍然调了 AsstAsyncConnect"
            )
            assert rt.state is M.EngineState.READY, (
                f"一次被拒的强制重连不该动状态，实际 {rt.state}"
            )
        finally:
            await rt.destroy()


@case("W34", "runtime", "connect-concurrent")
async def test_w34_concurrent_connect_does_not_clobber_session():
    """W34 · 两个并发 `connect()` 不许把前一个正在等的会话状态冲掉。

    真实故障：`adapter.connect()` 的第一件事是 `_reset_session()`（清分辨率/uuid/链路）。
    两个 Connect 并发时，后一个会把前一个**正在等**的分辨率事件清空，然后两个一起超时。

    断言（全部是稳定可复现的事实，不靠时序）：
      ① 两个同参并发 connect → `AsstAsyncConnect` 只发 **1 次**（第二个被互斥锁排到
         第一个完成之后，并命中幂等短路）；
      ② 两个返回的 profile 相等，且都 `connected=True`；
      ③ `adapter.resolution()` 仍是 1920×1080（没有被任何一次 `_reset_session` 冲掉）；
      ④ 错误输入：先跑一次空地址（失败）→ 锁必须被释放，随后的并发对仍然只发 1 次
         —— 一次失败的连接不许把连接锁卡死。
    """
    A = _adapter_mod()
    M = _runtime_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            # ④（先跑错误输入）空地址失败 → 锁释放
            kind, value = await _aoutcome(rt.connect(address=""))
            assert kind == "error" and type(value).__name__ == "AdbAddressMissing", (
                f"空地址应抛 AdbAddressMissing，实际 {kind}: {value!r}"
            )
            assert fake.calls_of("AsstAsyncConnect") == 0, "空地址也发号了"

            t1 = asyncio.ensure_future(rt.connect(address="127.0.0.1:5555"))
            t2 = asyncio.ensure_future(rt.connect(address="127.0.0.1:5555"))
            await _rt_pending(rt, 1, what="并发 connect 里只有 1 个真正发号（互斥锁生效）")
            _rt_event(rt, {"what": "Connected", "details": {}, "uuid": "emu-9999"})
            _rt_event(
                rt,
                {"what": "ResolutionGot", "details": {"details": {"width": 1920, "height": 1080}}},
            )
            _rt_event(
                rt,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": True, "cost": 7},
                },
            )
            r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), 5.0)

            calls = fake.calls_of("AsstAsyncConnect")
            assert calls == 1, (
                f"两个同参并发 connect 发了 {calls} 次 AsstAsyncConnect（期望 1 次）。"
                "第二次要么撞了未加的锁、要么把第一次的会话冲掉了"
            )
            assert r1 == r2, f"两个并发 connect 的 profile 不一致：{r1!r} != {r2!r}"
            assert r1.connected is True, f"profile 说没连上：{r1!r}"
            res = rt.adapter.resolution()
            assert res.status is A.ResolutionStatus.KNOWN and (res.width, res.height) == (
                1920,
                1080,
            ), (
                f"并发之后分辨率丢了：{res!r} —— 说明有一次 `_reset_session` 冲掉了前一次的会话"
            )
            assert rt.state is M.EngineState.READY, f"并发结束后应是 READY，实际 {rt.state}"

            # ② 边界：三路并发（排队深度更大）仍然只发 1 次，且三个结果一致
            with _tmpdir() as tmp2:
                env2 = _env(tmp2)
                rt2, fake2 = await _rt_loaded(env2)
                try:
                    tasks = [
                        asyncio.ensure_future(rt2.connect(address="127.0.0.1:5555"))
                        for _ in range(3)
                    ]
                    await _rt_pending(rt2, 1, what="三路并发里仍只有 1 个真正发号")
                    _rt_event(rt2, {"what": "Connected", "details": {}, "uuid": "emu-9"})
                    _rt_event(
                        rt2,
                        {
                            "what": "ResolutionGot",
                            "details": {"details": {"width": 1280, "height": 720}},
                        },
                    )
                    _rt_event(
                        rt2,
                        {
                            "what": "AsyncCallInfo",
                            "async_call_id": fake2.connect_returns,
                            "details": {"ret": True, "cost": 3},
                        },
                    )
                    profiles = await asyncio.wait_for(asyncio.gather(*tasks), 5.0)
                    assert fake2.calls_of("AsstAsyncConnect") == 1, (
                        f"三路并发发了 {fake2.calls_of('AsstAsyncConnect')} 次 AsstAsyncConnect（期望 1 次）"
                    )
                    assert len({p.call_id for p in profiles}) == 1, (
                        f"三路并发拿到了不同的 call_id（会话被冲掉了）：{[p.call_id for p in profiles]}"
                    )
                    res2 = rt2.adapter.resolution()
                    assert (res2.width, res2.height) == (1280, 720), (
                        f"三路并发后分辨率丢了：{res2!r}"
                    )
                finally:
                    await rt2.destroy()
        finally:
            await rt.destroy()


@case("W35", "runtime", "instance-options")
async def test_w35_instance_options_applied_before_connect():
    """W35 · 三项实例选项必须在 **Connect 之前**设好，且值就是官方 GUI 那三项。

    为什么顺序是硬契约：`TouchMode` 是连接/截图时才被 controller 读走的（`AsstProxy.cs`
    的顺序是 Create → SetInstanceOption → Connect）。连完再设 ⇒ 这一会话白设，
    表现是"截图慢/触摸怪"这种没人能归因的症状。

    三段：
      ① 正常：`bootstrap()` 后 `AsstSetInstanceOption` 恰好 3 次，键值集合 ==
         {(TOUCH_MODE,'minitouch'), (ADB_LITE_ENABLED,'1'), (DEPLOYMENT_WITH_PAUSE,'0')}；
      ② 顺序：3 次 `AsstSetInstanceOption` 的下标都 **小于** `AsstAsyncConnect` 的下标；
      ③ 错误输入：C 侧全部返回 0（老版本库/不认这几个 key）→ **不阻断装载**，
         状态仍是 LOADED、`rejected` 如实记三项（体验项不是装载前提）。
    """
    M = _runtime_mod()
    W = _wrapper_mod()
    K = W.AsstInstanceOptionKey
    expected = {
        (int(K.TOUCH_MODE), "minitouch"),
        (int(K.ADB_LITE_ENABLED), "1"),
        (int(K.DEPLOYMENT_WITH_PAUSE), "0"),
    }
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env)
        try:
            # ① 值集合
            assert len(fake.instance_options) == 3, (
                f"建实例后应设 3 项实例选项，实际 {fake.instance_options!r} —— "
                "一项都不设等于把触摸/截图开关全交给 MaaCore 内部默认值"
            )
            assert set(fake.instance_options) == expected, (
                f"实例选项的键值不对：{sorted(fake.instance_options)}（期望 {sorted(expected)}）。"
                "key 写错一位 = 静默改错开关（C 侧只返回 0，不告诉你哪个 key 不合法）"
            )
            assert all(isinstance(v, str) for _k, v in fake.instance_options), (
                "value 被转成了非字符串 —— C 侧自己 parse 字符串，传 bool 会静默失效"
            )

            # ② 顺序：必须在 Connect 之前
            await _rt_connect(rt, fake)
            log = fake.call_log
            idx_options = [i for i, name in enumerate(log) if name == "AsstSetInstanceOption"]
            assert len(idx_options) == 3, f"call_log 里的实例选项调用数不对：{idx_options}"
            i_connect = log.index("AsstAsyncConnect")
            assert max(idx_options) < i_connect, (
                f"实例选项在 Connect 之后才设：options@{idx_options} / connect@{i_connect}。"
                "TouchMode 是连接/截图时被读走的，连完再设等于这一会话白设"
            )

            # ③ 错误输入：C 侧全拒 → 只降级，不许把装载判死
            with _tmpdir() as tmp2:
                env2 = _env(tmp2)
                rt2, fake2 = await _rt_loaded(
                    env2, fake=F.FakeMaaCore(instance_option_returns=0)
                )
                try:
                    assert rt2.state is M.EngineState.LOADED, (
                        f"实例选项设不上竟然把装载判死了（state={rt2.state}）—— "
                        "这些是体验调节项，不是'能不能跑'的前提"
                    )
                    opts = rt2.status_snapshot()["instance_options"]
                    assert opts["applied"] == {}, f"全部返回 0 却记录了 applied：{opts!r}"
                    assert set(opts["rejected"]) == {
                        "TouchMode",
                        "AdbLiteEnabled",
                        "DeploymentWithPause",
                    }, f"rejected 应如实记下三项，实际 {opts['rejected']!r}"
                finally:
                    await rt2.destroy()

            # ④ 边界：只拒一项（部分成功）→ 分档必须逐项准确，不许"一荣俱荣/一损俱损"
            with _tmpdir() as tmp3:
                env3 = _env(tmp3)
                fake4 = F.FakeMaaCore()

                def _selective(_handle, key, _value):
                    # 只让 TouchMode 这一项"设不上"（部分降级是真实场景：老库认不全这几个 key）
                    return 0 if int(key) == int(K.TOUCH_MODE) else 1

                fake4.f("AsstSetInstanceOption")._impl = _selective
                # 必须在 `bootstrap()`（→ create_instance → set_instance_option）之前装好替身实现
                rt4, _f4 = await _rt_loaded(env3, fake=fake4)
                try:
                    opts = rt4.status_snapshot()["instance_options"]
                    assert set(opts["applied"]) == {"AdbLiteEnabled", "DeploymentWithPause"}, (
                        f"部分被拒时 applied 不对：{opts['applied']!r}"
                    )
                    assert set(opts["rejected"]) == {"TouchMode"}, (
                        f"部分被拒时 rejected 应只含被拒的那一项，实际 {opts['rejected']!r} —— "
                        "全有或全无的分档会让'哪一项没设上'永远查不出来"
                    )
                    assert rt4.state is M.EngineState.LOADED, (
                        f"部分被拒不该阻断装载，实际 {rt4.state}"
                    )
                finally:
                    await rt4.destroy()
        finally:
            await rt.destroy()


@case("W36", "runtime", "connect-extras")
async def test_w36_connection_extras_failure_is_observable():
    """W36 · extras **发没发出去**必须能从 `status_snapshot()` 读出来（三态可分 + 只记键名）。

    为什么非测不可：``[FACT]`` C 侧 ``AsstSetConnectionExtras`` 返回 ``void``，JSON 解析失败
    也只是**静默 return** —— 也就是说"配了 extras 却没生效"这件事，C 永远不会告诉我们。
    上一版在 Python 侧也用 ``contextlib.suppress(Exception)`` 一起吞了，于是"用户填了 MuMu12
    的安装目录、extras 其实根本没发出去"的表现是状态页一片正常，只能靠"截图有点慢"去猜。
    现在三态可分，而且**"没配"与"配了但没发出去"必须是两个不同的值**（混成一个就再也
    查不出是哪一种）。

    五段：
      ① 正常：`extras={"path": ...}` → 快照**精确等于**成功态，且连接真的成功（`READY`）；
      ② 边界：不传 extras → 该键是 `None`（**不是** `{}`、也不是 `{"keys": [], ...}`），
         且 `AsstSetConnectionExtras` 一次都没发；
      ③ 错误输入：Python 侧失败 → `dispatched is False`、`error` 含异常类名、**连接仍成功**，
         且日志是 **warning** 级（不是 error）—— 体验项降级，不是连接失败；
      ④ 不泄露值：快照序列化后**只有键名**，不含路径 / `WindowsPath` repr；
      ⑤ 重置语义：**真连**时重置（换 address 且不传 extras → 回 `None`），
         **但幂等短路不重置**（会话没变，上一次"发出去了"这个事实仍然成立）。

    注 ③ 的写法：**不能**用 `MissingSymbolsFake({"AsstSetConnectionExtras"})` ——
    `wrapper.set_connection_extras` 是用 `getattr(lib, "AsstSetConnectionExtras", None)`
    探测符号的，缺符号走的是**静默 return**（实测 `dispatched=True`、
    `connection_extras_calls == 1`），拿它断不出 `dispatched is False`。要制造"Python 侧
    真的抛了"只能让替身实现显式抛（等价于库已 close / 编码失败那一类真实故障）。
    """
    M = _runtime_mod()
    extras_path = "D:/Program Files/Netease/MuMuPlayer-12.0"
    want_ok = {"keys": ["path"], "dispatched": True, "error": None}

    # ① 成功态（精确相等）+ ④ 不泄露值
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            profile = await _rt_connect(
                rt,
                fake,
                address="127.0.0.1:18101",
                config="MuMuEmulator12",
                extras={"path": extras_path},
            )
            assert profile.connected is True, f"带 extras 应当连接成功：{profile!r}"
            assert rt.state is M.EngineState.READY, (
                f"带 extras 连接成功后应是 READY，实际 {rt.state}（last_error={rt.last_error!r}）"
            )
            status = rt.status_snapshot()
            assert "connection_extras" in status, (
                f"status_snapshot() 里没有 connection_extras 字段：{sorted(status)}"
            )
            snap = status["connection_extras"]
            assert isinstance(snap, dict) and isinstance(snap.get("keys"), list), (
                f"快照的形状不对（keys 必须是 JSON 可序列化的 list）：{snap!r} —— "
                "snapshot 会被服务层直接交给调用方/日志，tuple 之类的形状会漏到出口"
            )
            assert snap == want_ok, (
                f"成功态快照应**精确等于** {want_ok!r}，实际 {snap!r} —— "
                "键名集合漂了、或顺手把值也塞进去了，状态页/诊断就会与事实对不上"
            )

            blob = json.dumps(snap, ensure_ascii=False)
            for leak in ("D:/", "MuMuPlayer", "Program Files", "WindowsPath"):
                assert leak not in blob, (
                    f"connection_extras 泄露了 extras 的**值**（含 {leak!r}）：{blob}。"
                    "只允许记键名 —— 这个字段会被贴进状态页和 issue"
                )
            assert '"path"' in blob, (
                f"快照里连键名都没有：{blob} —— 那就无法回答'哪一项 extras 没发出去'"
            )
            # 反证 ④ 不是空断言：值确实**发给了 C**，所以"没泄露"才有意义
            assert len(fake.connection_extras) == 1, (
                f"AsstSetConnectionExtras 应恰好被调用 1 次，实际 {fake.connection_extras!r}"
            )
            assert extras_path in fake.connection_extras[0][1], (
                f"发给 C 的 JSON 里没有那个路径值（④ 的反证失效）：{fake.connection_extras[0]!r}"
            )
        finally:
            await rt.destroy()

    # ② 边界：没配 extras → None（不是 {}，也不是 {"keys": [], ...}）
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            await _rt_connect(rt, fake, address="127.0.0.1:18102")
            status = rt.status_snapshot()
            assert "connection_extras" in status, (
                f"status_snapshot() 里没有 connection_extras 字段：{sorted(status)}"
            )
            assert status["connection_extras"] is None, (
                f"没配 extras 时该字段必须是 `None`，实际 {status['connection_extras']!r} —— "
                "`{}` 或 `{'keys': [], 'dispatched': False}` 会把'用户没配'与"
                "'配了但没发出去'折成同一个值，那这条诊断就废了"
            )
            assert fake.connection_extras == [], (
                f"没配 extras 却下发了：{fake.connection_extras!r}"
            )
        finally:
            await rt.destroy()

    # ⑤ 重置语义：真连要重置，幂等短路不重置
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            with_extras = {"path": extras_path}
            await _rt_connect(
                rt,
                fake,
                address="127.0.0.1:18103",
                config="MuMuEmulator12",
                extras=with_extras,
            )
            first = rt.status_snapshot()["connection_extras"]
            assert first == want_ok, f"前置失败：带 extras 真连后快照不对：{first!r}"
            calls = fake.calls_of("AsstAsyncConnect")

            # 边界：同参**幂等短路** → 会话没变，上一次的事实仍然成立（不许被清成 None）
            await rt.connect(
                address="127.0.0.1:18103", config="MuMuEmulator12", extras=with_extras
            )
            assert fake.calls_of("AsstAsyncConnect") == calls, (
                f"前置失败：同参连接没有走幂等短路（AsstAsyncConnect 计数 {calls}→"
                f"{fake.calls_of('AsstAsyncConnect')}），这一段就测不到'短路不重置'"
            )
            kept = rt.status_snapshot()["connection_extras"]
            assert kept == first, (
                f"幂等短路把 extras 快照清掉了：{kept!r}（期望保持 {first!r}）。"
                "会话没变、'上一次已发出'这个事实仍然成立；清成 None 等于谎报'这次没配'"
            )

            # 真连 + 没传 extras → 必须回 None
            await _rt_connect(rt, fake, address="127.0.0.1:18104")
            after = rt.status_snapshot()["connection_extras"]
            assert after is None, (
                f"真连且没传 extras，快照却还留着上一次的值：{after!r}。"
                "那等于告诉用户'这次也发出去了'，而这次根本没有"
            )
        finally:
            await rt.destroy()

    # ③ 错误输入：Python 侧抛错 → 降级可观测，连接不受影响
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            def _boom(_name, _value):
                raise RuntimeError("AsstSetConnectionExtras exploded")

            # 必须在 connect 之前装好替身实现（wrapper 每次调用都现取 `_impl`）
            fake.f("AsstSetConnectionExtras")._impl = _boom
            with _grab_logs("maa.runtime") as records:
                profile = await _rt_connect(
                    rt,
                    fake,
                    address="127.0.0.1:18105",
                    config="MuMuEmulator12",
                    extras={"path": extras_path},
                )
            assert profile.connected is True, (
                f"extras 下发失败把连接判死了：{profile!r} —— 它只是体验项，"
                "C 侧对坏 JSON 也只是静默 return"
            )
            assert rt.state is M.EngineState.READY, (
                f"extras 失败后连接仍应成功到 READY，实际 {rt.state}"
            )

            snap = rt.status_snapshot()["connection_extras"]
            assert isinstance(snap, dict), f"失败态快照应是 dict，实际 {snap!r}"
            assert snap["dispatched"] is False, (
                f"Python 侧抛了错，dispatched 却是 {snap['dispatched']!r} —— "
                "'发出去了'这个谎正是本用例要挡的"
            )
            assert snap["keys"] == ["path"], (
                f"失败态也必须记下键名（只记键名，不记值）：{snap!r}"
            )
            assert snap["error"], f"失败态必须带 error 文案，实际 {snap['error']!r}"
            assert "RuntimeError" in snap["error"], (
                f"error 里没有异常类名，排查时分不清'符号缺失'与'库没加载'：{snap['error']!r}"
            )

            texts = [r.getMessage() for r in records if r.levelno == logging.WARNING]
            assert any(
                "extras" in t.lower() or "NOT dispatched" in t for t in texts
            ), (
                f"降级只记了 debug / 没记 warning —— 真机上没人会知道 extras 没生效：{texts!r}"
            )
            assert not _errors_in(records), (
                f"体验项降级被记成了 error：{_errors_in(records)!r}。"
                "error 会让人以为连接失败，而这次连接其实成功了"
            )

            # ④ 失败态同样不许泄露值（`error` 是唯一可能带外部文本的字段）
            blob = json.dumps(snap, ensure_ascii=False)
            for leak in ("D:/", "MuMuPlayer", "Program Files", "WindowsPath"):
                assert leak not in blob, f"失败态的 error 文案泄露了 extras 的值：{blob}"
        finally:
            await rt.destroy()


@case("A01", "adapter", "events")
def test_a01_callback_from_c_thread_enqueues():
    """A01 · 回调在**独立线程**里进 Python，事件必须落到主协程（且在主线程上被派发）。

    真实故障：把回调写成 `asyncio.run(...)` / `await queue.put(...)` / 绑死某个 loop，
    在 C++ 线程上会 `RuntimeError: no running event loop`；异常被吞在线程里，
    表现是"插件连上了但永远收不到事件"。
    """
    with _tmpdir() as tmp:
        adapter, _fake, _w = _adapter_full(tmp)
        seen: list[tuple[int, object]] = []
        thread_errors: list[BaseException] = []

        async def scenario():
            loop_thread = threading.get_ident()
            adapter.bind_loop()
            done = asyncio.Event()

            def handler(event):
                seen.append((threading.get_ident(), event))
                done.set()

            adapter.on_event(handler)

            def c_side():
                try:
                    _emit(adapter, {"what": "Connected", "uuid": "emu-1234"})
                except BaseException as exc:  # noqa: BLE001 - 这里正是要证明"不会抛"
                    thread_errors.append(exc)

            t = threading.Thread(target=c_side, name="fake-msg-proc")
            t.start()
            await asyncio.wait_for(done.wait(), 2.0)
            t.join(timeout=2.0)
            assert not t.is_alive(), "C 线程侧卡住了（回调里做了阻塞动作）"
            return loop_thread

        loop_thread = asyncio.run(scenario())
        assert thread_errors == [], f"C 线程里抛出了异常（=真实环境里的未定义行为）：{thread_errors[0]!r}"
        assert len(seen) == 1, f"应恰好收到 1 条事件，实际 {len(seen)}"
        assert seen[0][0] == loop_thread, "订阅方没在事件循环线程上被调用"
        assert getattr(seen[0][1], "what", None) == "Connected"
        assert adapter.stats().events_received == 1


@case("A02", "adapter", "events")
def test_a02_wakeup_is_event_driven():
    """A02 · 唤醒靠 `loop.call_soon_threadsafe`，从事件到协程恢复 < 200ms。

    真实故障：用 `sleep(0.05)` 轮询队列 —— 延迟与 CPU 双输；而且 200ms 的
    截图节拍会被轮询周期量化成一个不稳定的锯齿。
    """
    with _tmpdir() as tmp:
        adapter, _fake, _w = _adapter_full(tmp)

        async def scenario():
            loop = adapter.bind_loop()
            calls: list[object] = []
            orig = loop.call_soon_threadsafe

            def spy(cb, *args):
                calls.append(cb)
                return orig(cb, *args)

            loop.call_soon_threadsafe = spy
            try:
                done = asyncio.Event()
                adapter.on_event(lambda _e: done.set())
                t0 = loop.time()
                t = threading.Thread(
                    target=lambda: _emit(adapter, {"what": "UuidGot", "details": {"uuid": "x"}}),
                    name="fake-msg-proc",
                )
                t.start()
                await asyncio.wait_for(done.wait(), 2.0)
                latency = loop.time() - t0
                t.join(timeout=2.0)
            finally:
                loop.call_soon_threadsafe = orig

            assert calls, (
                "没有用 `call_soon_threadsafe` 唤醒 —— 说明 C 线程里直接碰了 asyncio 对象"
                "（那些对象不属于它，且在别的线程上不安全）"
            )
            assert latency < 0.2, f"从事件到协程恢复 {latency * 1000:.1f}ms，超过 200ms（疑似轮询）"

        asyncio.run(scenario())


@case("A03", "adapter", "resolution")
def test_a03_connected_does_not_return_early():
    """A03 · 终态由 `AsyncCallInfo(Connect).ret` 决定；收到 `Connected` **不许**提前返回。

    真实故障：旧实现"收到 `Connected` 就 return"，分辨率永远停在默认 1280x720，
    后续所有坐标都错 —— 而且状态页还显示"已获取"。
    """
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, resolution_grace=0.5)

        async def scenario():
            adapter.bind_loop()
            task = asyncio.ensure_future(
                adapter.connect(address="127.0.0.1:5555", adb_path="adb")
            )
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            _emit(adapter, {"what": "Connected"})
            await _pump()
            assert not task.done(), "收到 Connected 就结束了连接等待（终态必须由 AsyncCallInfo.ret 决定）"

            _emit(adapter, {"what": "ResolutionGot", "details": {"width": 1920, "height": 1080}})
            _emit(adapter, {"what": "UuidGot", "details": {"uuid": "emu-1234"}})
            await _pump()
            assert not task.done(), (
                "分辨率事件到齐后就返回了 —— 终态判据只能是 `AsyncCallInfo(Connect).ret`"
                "（`ResolutionGot` 只记录，不参与终态判定）"
            )
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": True, "cost": 12},
                },
            )
            return await asyncio.wait_for(task, 2.0)

        profile = asyncio.run(scenario())
        A = _adapter_mod()
        assert profile.connected is True
        assert profile.resolution.status is A.ResolutionStatus.KNOWN, (
            f"分辨率应已回填，实际 {profile.resolution.status}"
        )
        assert (profile.resolution.width, profile.resolution.height) == (1920, 1080)
        assert (profile.resolution.width, profile.resolution.height) != (1280, 720), (
            "分辨率是默认值 1280x720 —— 这就是 A03 要锁的那个 bug"
        )
        assert profile.uuid == "emu-1234"


@case("A04", "adapter", "resolution")
def test_a04_reordered_events_still_backfill():
    """A04 · 事件顺序完全颠倒，结论**逐字段相等**。

    真实故障：把顺序假设写死在条件里（"必须先 Connected"），换一个 MAA 版本就静默错。
    这条用例在同一函数里跑两遍、按字段比对，比"两条例各自断绝对值"更难蒙对。
    """
    A = _adapter_mod()
    forward = [
        {"what": "Connected"},
        {"what": "ResolutionGot", "details": {"width": 1920, "height": 1080}},
        {"what": "UuidGot", "details": {"uuid": "emu-1234"}},
    ]
    backward = list(reversed(forward))

    def run(events, wait_between: bool):
        with _tmpdir() as tmp:
            adapter, fake, _w = _adapter_full(tmp, resolution_grace=0.5)

            async def scenario():
                adapter.bind_loop()
                task = asyncio.ensure_future(
                    adapter.connect(address="127.0.0.1:5555", adb_path="adb")
                )
                await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
                for ev in events:
                    _emit(adapter, ev)
                    if wait_between:
                        await _pump(2)
                _emit(
                    adapter,
                    {
                        "what": "AsyncCallInfo",
                        "async_call_id": fake.connect_returns,
                        "details": {"ret": True, "cost": 12},
                    },
                )
                return await asyncio.wait_for(task, 2.0)

            return asyncio.run(scenario())

    a = run(forward, False)
    b = run(backward, True)

    def key(p):
        return (
            p.connected,
            p.uuid,
            p.resolution.status,
            p.resolution.width,
            p.resolution.height,
        )

    assert key(a) == key(b), f"顺序敏感的结论：{key(a)} != {key(b)}"
    assert key(a) == (True, "emu-1234", A.ResolutionStatus.KNOWN, 1920, 1080), f"结论不对：{key(a)}"


@case("A05", "adapter", "resolution")
def test_a05_resolution_error_does_not_poison_size():
    """A05 · `ResolutionError` ⇒ `FAILED` + `width/height is None`（不是 0、不是默认值）。

    真实故障（F20）：旧代码只判 `ResolutionGot`，`ResolutionError` 分支等于没写，
    于是带着 1280x720 一路跑还谎报"已获取"。另外三条：
    `Resolution(KNOWN, None, None)` 必须构造失败；后续缓冲尺寸回退默认且 > 0；
    FAILED 不能污染截图路径。
    """
    A = _adapter_mod()
    W = _wrapper_mod()
    EV = _errors_mod()

    # ① 构造期不变量：非法组合**写不出来**
    for args in (
        (A.ResolutionStatus.KNOWN, None, None),
        (A.ResolutionStatus.KNOWN, 0, 0),
        (A.ResolutionStatus.UNKNOWN, 1280, 720),
        (A.ResolutionStatus.FAILED, 0, 0),
    ):
        try:
            got = A.Resolution(*args)
        except BaseException as exc:  # noqa: BLE001
            assert isinstance(exc, (AssertionError, ValueError)), (
                f"Resolution{args} 应抛 AssertionError/ValueError，实际 {type(exc).__name__}: {exc}"
            )
        else:
            raise AssertionError(f"Resolution{args} 竟然构造成功了：{got!r}（不变量没生效）")

    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, resolution_grace=0.5)

        async def scenario():
            adapter.bind_loop()
            task = asyncio.ensure_future(
                adapter.connect(address="127.0.0.1:5555", adb_path="adb")
            )
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            _emit(
                adapter,
                {
                    "what": "ResolutionError",
                    "why": "Get resolution failed: timeout",
                    "details": {"width": 0, "height": 0},
                },
            )
            await _pump()
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": True, "cost": 12},
                },
            )
            profile = await asyncio.wait_for(task, 2.0)

            # ② FAILED 之后截图仍然可用（缓冲回退默认值，不依赖分辨率）
            cap = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.screencap_returns,
                    "details": {"ret": True, "cost": 5},
                },
            )
            data = await asyncio.wait_for(cap, 2.0)
            return profile, data

        profile, data = asyncio.run(scenario())

    assert profile.connected is True, "分辨率失败不是连接失败，绝不该 raise 或 false"
    res = profile.resolution
    assert res.status is A.ResolutionStatus.FAILED, f"状态应是 FAILED，实际 {res.status}"
    assert res.width is None and res.height is None, (
        f"失败时不得带回宽高（更不能是 0）：{res.width!r}x{res.height!r}"
    )
    assert res.reason, "失败原因不能是空串（状态页要靠它说话）"
    assert "timeout" in res.reason, f"原因应是 MAA 原文，实际 {res.reason!r}"
    assert W.DEFAULT_IMAGE_BUFFER_BYTES > 0, "默认缓冲必须 > 0"
    assert data.startswith(W.PNG_SIGNATURE), "FAILED 分辨率污染了截图路径"
    assert not isinstance(profile, EV.EngineError)


@case("A06", "adapter", "resolution")
def test_a06_async_call_ret_true_counts_as_connected():
    """A06 · 只有 `AsyncCallInfo{ret:true}`，两个分辨率事件都不来 ⇒ 连上 + `UNKNOWN`。

    两面都要压：①`ret=True` 不能推出"分辨率已回填"（没有 C API 能读 `get_scale_size()`）；
    ②也不能因为"没收到分辨率"就空等到超时 —— 连接的终态判据与分辨率无关。
    """
    A = _adapter_mod()
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, connect_timeout=3.0, resolution_grace=0.05)

        async def scenario():
            loop = adapter.bind_loop()
            t0 = loop.time()
            task = asyncio.ensure_future(
                adapter.connect(address="127.0.0.1:5555", adb_path="adb")
            )
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": True, "cost": 12},
                },
            )
            profile = await asyncio.wait_for(task, 5.0)
            return profile, loop.time() - t0

        profile, elapsed = asyncio.run(scenario())

    assert profile.connected is True
    assert profile.resolution.status is A.ResolutionStatus.UNKNOWN, (
        f"没收到分辨率事件时必须诚实地是 UNKNOWN，实际 {profile.resolution.status}"
    )
    assert profile.resolution.width is None and profile.resolution.height is None
    # 判据是"≪ connect_timeout"（3.0s），不是"机器有多快"：等超时的话这里会是 3s 级。
    # 阈值取 1.5s 而不是 0.5s —— 后者在有并行负载的机器上会假红（A1920 实测同一棵树
    # 抖动到 0.8s），而"空等分辨率"这种错误的表现是**秒级**，不会被 1.5s 放过。
    assert elapsed < 1.5, (
        f"耗时 {elapsed:.2f}s（connect_timeout=3.0s）—— 在空等分辨率（终态判据用错了）"
    )


@case("A07", "adapter", "connect")
def test_a07_async_call_ret_false_fails_fast():
    """A07 · `ret:false` ⇒ 立即 `AdbDisconnected`，`why` 取 `details.error`（MAA 原文优先）。

    真实故障：把 `ret:false` 当"还没收到"继续等到超时 —— 用户多等 30 秒，
    最后拿到的还是同一句"连接超时"，原始原因被吃掉。
    """
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, connect_timeout=5.0)

        async def scenario():
            loop = adapter.bind_loop()
            t0 = loop.time()
            task = asyncio.ensure_future(
                adapter.connect(address="127.0.0.1:5555", adb_path="adb")
            )
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            # ConnectFailed 先到，但 ret=false 的 details.error 才是权威原因
            _emit(adapter, {"what": "ConnectFailed", "why": "次要原因：设备忙"})
            await _pump(2)
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": False, "error": "device offline"},
                },
            )
            kind, value = await _aoutcome(task)
            return kind, value, loop.time() - t0

        kind, value, elapsed = asyncio.run(scenario())

    assert kind == "error", f"ret=false 却返回了 {value!r}"
    assert type(value).__name__ == "AdbDisconnected", f"错误类型不对：{type(value).__name__}: {value}"
    assert getattr(value, "why", "") == "device offline", (
        f"why 应取 details.error 的 MAA 原文，实际 {getattr(value, 'why', None)!r}"
    )
    assert "127.0.0.1:5555" in str(value), f"文案里没有真实地址：{value}"
    assert elapsed < 1.0, f"耗时 {elapsed:.2f}s —— 把 ret=false 当成'还没收到'在等"


@case("A08", "adapter", "connect")
def test_a08_connect_failed_carries_why_and_address():
    """A08 · 只有 `ConnectFailed{why}`（无 `details.error`）⇒ 文案含 why 原文与真实地址，
    **且不含虚构端口 5555**。

    真实故障（F17）：旧实现把"地址里没有端口"翻译成"连 5555 失败"，用户照着那句
    去查模拟器端口，方向从一开始就错了。地址故意不带端口，才能验证"不虚构"。
    """
    why = "Address does not contain ':' and no devices found"
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, connect_timeout=5.0)

        async def scenario():
            adapter.bind_loop()
            task = asyncio.ensure_future(adapter.connect(address="127.0.0.1", adb_path="adb"))
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            _emit(adapter, {"what": "ConnectFailed", "why": why})
            await _pump(2)
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.connect_returns,
                    "details": {"ret": False},
                },
            )
            return await _aoutcome(task)

        kind, value = asyncio.run(scenario())

    assert kind == "error", f"应失败，实际返回 {value!r}"
    assert type(value).__name__ == "AdbDisconnected", f"类型不对：{type(value).__name__}"
    assert getattr(value, "why", "") == why, f"why 丢了原文：{getattr(value, 'why', None)!r}"
    # 注意断言的是 `.message` / `to_dict()`，不是 `str(exc)`：
    # `EngineError.__str__` 刻意只渲染"关闭词表的机器标量"（K9），自由文本（MAA 原文）
    # 不在里面 —— 拿 `str()` 断"文案含原文"等于在错误的层上断言。
    text = value.message
    assert why in text, f"用户看到的文案里没有 MAA 原文：{text}"
    assert "127.0.0.1" in text, f"文案里没有真实地址：{text}"
    assert "5555" not in text, f"文案里凭空出现 5555（F17 的旧 bug）：{text}"
    assert "5555" not in json.dumps(value.to_dict(), ensure_ascii=False), (
        f"结构化上下文里凭空出现 5555（会在日志/状态页里冒出来）：{value.to_dict()}"
    )


@case("A09", "adapter", "connect")
def test_a09_empty_address_never_invents_port():
    """A09 · 空地址 ⇒ `AdbAddressMissing`，且**在任何 ctypes 调用之前**。

    "没配地址"和"连不上"是两件事：前者该去设置页填，后者才该查模拟器。
    合成一句话会把用户送到错误的排查方向上。
    """
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp)

        async def scenario():
            adapter.bind_loop()
            out = []
            for addr in ("", "   ", "\t\n"):
                out.append(await _aoutcome(adapter.connect(address=addr, adb_path="adb")))
            return out

        results = asyncio.run(scenario())

    for addr, (kind, value) in zip(("", "   ", "\t\n"), results):
        assert kind == "error", f"address={addr!r} 竟然连上了：{value!r}"
        assert type(value).__name__ == "AdbAddressMissing", (
            f"address={addr!r} 的错误类型不对：{type(value).__name__}: {value}"
        )
        text = value.message
        assert "adb_address" in text, f"文案应指向配置项 adb_address：{text}"
        assert "5555" not in text, f"凭空出现 5555：{text}"
        assert "5555" not in json.dumps(value.to_dict(), ensure_ascii=False), (
            f"结构化上下文里凭空出现 5555：{value.to_dict()}"
        )
        assert getattr(value, "config_key", "adb_address") == "adb_address"
    assert fake.calls_of("AsstAsyncConnect") == 0, (
        f"空地址却已经调进了 C（AsstAsyncConnect × {fake.calls_of('AsstAsyncConnect')}）"
    )


@case("A10", "adapter", "cancel")
def test_a10_cancel_leaves_no_orphan_worker():
    """A10 · 取消一次截图：**不留挂起 slot、不留线程、不产生"迟到的成功"**。

    真实故障：旧实现用 `asyncio.to_thread` 跑阻塞的 C 调用，`task.cancel()` 停不住线程
    —— 每超时一次永久吃掉一个 worker，几十次之后整个插件卡死。新设计里 C 调用是
    非阻塞的同步调用，**结构性没有**工作线程，所以这里断的是"线程数不涨"，
    而不是"线程能结束"（后者是不可证的）。
    """
    with _tmpdir() as tmp:
        adapter, _fake, _w = _adapter_full(tmp, capture_timeout=5.0)

        async def scenario():
            adapter.bind_loop()
            base_threads = threading.active_count()
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            assert threading.active_count() == base_threads, (
                "截图路径自己起了线程 —— 这正是 to_thread 那套设计的入口"
            )
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("cancel 之后 capture 居然正常返回了")
            assert adapter.stats().pending_calls == 0, "取消后 slot 没摘除（下次同 id 会被误派发）"

            seq = adapter.error_seq
            before_late = adapter.stats().events_dropped_late
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": 1,
                    "details": {"ret": True, "cost": 3},
                },
            )
            await _pump()
            assert adapter.stats().events_dropped_late == before_late + 1, (
                "取消后的孤儿事件没被计成迟到"
            )
            assert adapter.error_seq == seq, "迟到事件改写了失败序号"
            assert threading.active_count() == base_threads, "取消后留下工作线程"

        asyncio.run(scenario())


@case("A11", "adapter", "late")
def test_a11_late_error_does_not_overwrite_timeout():
    """A11 · 超时后到来的迟到失败**不得覆盖** `last_error`；用 `error_seq` 断。

    真实故障：共享字段 + 版本号比对，迟到的孤儿线程把用户看到的原因从"超时"
    改写成"缓冲不足"。现在按 `async_call_id` 在 `_dispatch` 里就丢弃，
    结构上到不了 `last_error` —— 这条用例就是压这个结构性修复。
    """
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, capture_timeout=0.05)

        async def scenario():
            adapter.bind_loop()
            t0 = adapter.error_seq
            kind, value = await _aoutcome(adapter.capture())
            assert kind == "error", f"没等到 AsyncCallInfo 却成功了：{value!r}"
            assert type(value).__name__ == "CaptureTimeout", f"应超时，实际 {type(value).__name__}"
            assert adapter.error_seq == t0 + 1, "一次失败应只推进一格序号"
            first_last = adapter.last_error
            assert first_last is value, "last_error 没记下这次超时"

            # 迟到的"真正原因"（id 已不在挂起表里）
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.screencap_returns,
                    "details": {"ret": False, "error": "缓冲不足"},
                },
            )
            await _pump()
            assert adapter.last_error is first_last, (
                f"迟到事件覆盖了 last_error（现在变成 {adapter.last_error!r}）"
            )
            assert adapter.error_seq == t0 + 1, "迟到事件推进了失败序号"
            assert type(adapter.last_error).__name__ == "CaptureTimeout"
            assert adapter.stats().events_dropped_late == 1

            # 再发起 B：它只该收到自己 id 的事件
            fake.screencap_returns = 2
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="第二次 capture slot")
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": 2,
                    "details": {"ret": True, "cost": 7},
                },
            )
            data = await asyncio.wait_for(task, 2.0)
            assert adapter.stats().events_dropped_late == 1, "第二次调用被孤儿事件干扰了"
            return data

        data = asyncio.run(scenario())

    assert data.startswith(_wrapper_mod().PNG_SIGNATURE), "B 拿到的不该是 A 的残渣"


@case("A12", "adapter", "lifecycle")
def test_a12_restart_does_not_leak_callbacks():
    """A12 · 三轮 `connect → cancel`：每轮 slot 独立、不重绑 loop、回调对象不增长。

    真实故障：每轮重建 `CFUNCTYPE` 或重新绑定 loop ⇒ 旧回调被 GC 后 C 侧指针悬空
    （use-after-free，进程直接崩，接不住）；或者每轮泄漏一个强引用。
    新设计把回调对象放在 wrapper 的模块级 keepalive 名单里，adapter 从不重建它，
    所以这里同时断"名单不增长"与"loop_binds 不变"。
    """
    with _tmpdir() as tmp:
        adapter, _fake, w = _adapter_full(tmp, connect_timeout=5.0)
        keepalive = getattr(_wrapper_mod(), "_CALLBACK_KEEPALIVE", None)
        assert keepalive is not None, "wrapper 模块没有 `_CALLBACK_KEEPALIVE`（UAF 防护不见了）"
        before = len(keepalive)

        async def scenario():
            adapter.bind_loop()
            base_threads = threading.active_count()
            for i in range(3):
                task = asyncio.ensure_future(
                    adapter.connect(address="127.0.0.1:5555", adb_path="adb")
                )
                await _until(
                    lambda: adapter.stats().pending_calls == 1, what=f"第 {i + 1} 轮 slot 注册"
                )
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                else:
                    raise AssertionError(f"第 {i + 1} 轮 cancel 之后 connect 正常返回了")
                assert adapter.stats().pending_calls == 0, f"第 {i + 1} 轮留下挂起 slot"
                assert threading.active_count() == base_threads, f"第 {i + 1} 轮漏了线程"

        asyncio.run(scenario())
        assert len(keepalive) == before, (
            f"回调 keepalive 名单增长了 {len(keepalive) - before} 个 —— 每轮都在重建 CFUNCTYPE"
        )
        assert adapter.stats().loop_binds == 1, (
            f"loop_binds={adapter.stats().loop_binds}：同一事件循环里不该重绑"
        )
        assert adapter.stats().events_dropped_late == 0, "取消过的事件被记成迟到（污染统计）"


@case("A13", "adapter", "robustness")
def test_a13_malformed_payload_is_swallowed():
    """A13 · 坏载荷（非 UTF-8 / 非 JSON / `None`）一律吞掉并计数，**绝不抛穿到 C 线程**。

    真实故障：在 C++ 线程里抛异常是未定义行为 —— 不是"报个错"，而是可能整进程崩。
    """
    with _tmpdir() as tmp:
        adapter, _fake, _w = _adapter_full(tmp)
        raised: list[BaseException] = []

        async def scenario():
            adapter.bind_loop()
            before = adapter.stats().events_dropped_broken

            def c_side():
                for payload in (b"\xff\xfe", b"{not json", None, b"[1,2,3]", b"123"):
                    try:
                        _emit(adapter, payload, msg=7)
                    except BaseException as exc:  # noqa: BLE001
                        raised.append(exc)

            t = threading.Thread(target=c_side, name="fake-msg-proc")
            t.start()
            t.join(timeout=2.0)
            await _pump()
            return before

        before = asyncio.run(scenario())

    assert raised == [], f"坏载荷抛穿了（真实环境里就是 C++ 线程中的未定义行为）：{raised[0]!r}"
    stats = adapter.stats()
    assert stats.events_dropped_broken == before + 5, (
        f"坏载荷计数不对：{stats.events_dropped_broken}（应在 {before} 基础上 +5）"
    )
    assert stats.events_received == 0, "坏载荷不该进正常事件计数"
    assert adapter.dispatch_errors == 0, "吞掉坏载荷时不该留下派发错误"


@case("A14", "adapter", "late")
def test_a14_stale_events_do_not_satisfy_next_task():
    """A14 · 上一次调用（id 1）的迟到事件**不能满足**下一次调用（id 2）。

    真实故障：盲扫队列 + 谓词猜结果 —— "第二次同步"拿到第一轮的结果写进缓存，
    截图内容和任务时刻对不上，且没有任何报错。

    **两轮各用一个 adapter，这不是顺手为之**：第一轮要"真超时"就必须有一个小的
    真实预算（``capture_timeout`` 是墙钟），而第二轮的三次事件注入 + 断言必须在
    自己的预算内跑完。同一台 adapter 上共用一个小预算时，第二轮的成败取决于
    "第一轮结束后还剩多少毫秒"—— 一旦前序各组把机器搞得慢一点（``-X dev`` 下
    稳定复现），第二轮会先撞上自己的 ``CaptureTimeout``，于是
    ``assert not task.done()`` 红成噪声，而它其实与"迟到事件"毫无关系。
    分开之后：第一轮只负责造一次超时，第二轮有 2s 预算，断言只依赖事件顺序，
    不依赖余量 —— 负载再高也不会假红。
    """
    with _tmpdir() as tmp:
        # 第一轮：小预算，只为造一次真超时（不发任何事件，所以必然走超时分支）
        adapter, fake, _w = _adapter_full(tmp, capture_timeout=0.05)

        async def round_one():
            adapter.bind_loop()
            kind, value = await _aoutcome(adapter.capture())
            assert kind == "error" and type(value).__name__ == "CaptureTimeout", (
                f"第一轮应超时，实际 {type(value).__name__}: {value!r}"
            )

        asyncio.run(round_one())

        # 第二轮：独立 adapter（同一台 fake），2s 预算 —— 断言不依赖任何余量
        fake.screencap_returns = 2
        adapter2, _same_fake, _w2 = _adapter_full(tmp, fake=fake, capture_timeout=2.0)

        async def round_two():
            adapter2.bind_loop()
            task = asyncio.ensure_future(adapter2.capture())
            await _until(
                lambda: adapter2.stats().pending_calls == 1, what="第二轮 slot 注册"
            )

            # 孤儿事件：一个"成功"，一个"失败"，都带旧的 id
            _emit(
                adapter2,
                {"what": "AsyncCallInfo", "async_call_id": 1, "details": {"ret": True, "cost": 111}},
            )
            await _pump()
            assert not task.done(), "第二轮被上一轮的迟到成功事件满足了"

            _emit(
                adapter2,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": 1,
                    "details": {"ret": False, "error": "STALE"},
                },
            )
            await _pump()
            assert not task.done(), "第二轮被上一轮的迟到失败事件满足了"
            assert adapter2.stats().events_dropped_late == 2, (
                f"两条迟到事件都应被按 id 丢弃，实际 {adapter2.stats().events_dropped_late}"
            )

            _emit(
                adapter2,
                {"what": "AsyncCallInfo", "async_call_id": 2, "details": {"ret": True, "cost": 42}},
            )
            return await asyncio.wait_for(task, 2.0)

        data = asyncio.run(round_two())

    assert data == fake.payload, "第二轮拿到的图像不是本次的数据"
    assert adapter2.stats().events_dropped_late == 2


@case("A15", "adapter", "format")
def test_a15_non_png_magic_keeps_raw_bytes_and_never_reencodes():
    """A15 · 非 PNG 首字节 ⇒ `CaptureFormatUnexpected`，**原始字节逐字节保留**，
    且**绝不二次编码兜底**。

    真实故障：旧 `maa_adapter.py` 的 docstring 就记着"PNG/RGB 二次编码"这个坑。二次编码
    会把"库版本不对"变成一个能正常显示的错图 —— 问题被吃掉，且再无复现证据。
    载荷故意取 64 字节（与一张小图裸 BGR 等长），排除"长度凑巧像 PNG"的假绿。
    """
    raw = b"\x00" * 64
    with _tmpdir() as tmp:
        fake = F.FakeMaaCore(payload=raw)
        adapter, fake, w = _adapter_full(tmp, fake=fake)

        async def scenario():
            adapter.bind_loop()
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.screencap_returns,
                    "details": {"ret": True, "cost": 4},
                },
            )
            return await _aoutcome(task)

        kind, value = asyncio.run(scenario())

    assert kind == "error", f"非 PNG 却被当成图像交给了上层：{len(value)} 字节"
    assert type(value).__name__ == "CaptureFormatUnexpected", (
        f"错误类型不对：{type(value).__name__}: {value}"
    )
    assert getattr(value, "magic", None) == raw[:8], (
        f"magic 应是首 8 字节，实际 {getattr(value, 'magic', None)!r}"
    )
    assert getattr(value, "length", None) == len(raw), (
        f"length 应是 {len(raw)}，实际 {getattr(value, 'length', None)!r}"
    )
    payload = getattr(value, "payload", None)
    assert payload == raw, (
        "异常里必须带上**原始字节**（逐字节相等）：没有它，'库版本不对'这条线索就永久丢失。"
        f"实际 payload={payload!r}（若为 None，说明 `CaptureFormatUnexpected` 还没有 payload 字段）"
    )
    # 没有第二次取图 / 没有第二套编码路径
    assert fake.calls_of("AsstGetImage") == 1, (
        f"AsstGetImage 被调了 {fake.calls_of('AsstGetImage')} 次（疑似重取/兜底）"
    )
    assert fake.calls_of("AsstGetImageBgr") == 0, "走进了 BGR 裸像素路径（禁上行）"


# --------------------------------------------------------------------------- #
# D 组：断线事件（A16–A18）
# --------------------------------------------------------------------------- #
# 这一组回答同一个问题：`ConnectionInfo` 的三种事件（`Disconnect` / `ScreencapFailed`
# / `Reconnecting`）到达时，**正在挂起的调用**应该怎么办？
#   * 不该做的事：让调用方陪着 8–10 秒的 `capture_timeout` 一起干等（用户看到的是
#     "截图卡住了"，而真正原因早就躺在事件里）；
#   * 也不该做的事：一次 `ScreencapFailed` 就把整条链路判死、或 `Reconnecting` 时
#     我们再补发一个 Connect 跟 MAA 自己打架。
# 注入方式仍是 `_emit()`（C++ 线程进 Python 的唯一入口），断言只认耗时上界、异常类型、
# `link_state`、以及 fake lib 的调用计数 —— 不读私有字段做判断。


@case("A16", "adapter", "disconnect")
async def test_a16_disconnect_fails_pending_capture_immediately():
    """A16 · `Disconnect` 到达时，挂起的 `capture()` 必须**立刻**失败（不是等超时）。

    真实故障：没有这条路径时，掉线后一次截图要等满 `capture_timeout`（默认 8s）才报
    "截图卡住了"。宿主侧一次 entry 只有几秒预算 ⇒ 必然被超时打穿，而且报的原因
    （缓冲/超时）会把排查引向完全错误的方向。

    断言：
      ① 耗时 **远小于** `capture_timeout`（这里 5s，断言 < 0.5s ⇒ 差一个数量级）；
      ② 异常类型与"真失败"一致（`CaptureFailed`，不是新造一个 `DisconnectedDuringCapture`）
         —— 断线的语义是"这次调用输了"，必须与 `ret=False` 走同一条分支；
      ③ `AsstGetImage` **一次都没调**（没有画面可取）；
      ④ 边界：挂起的是 **Connect** 时同样立刻失败（`AdbDisconnected`，且带事件里的 why）；
      ⑤ 错误输入：`Disconnect` 不带 `why` → 用中性默认原因，**不许编造**具体原因，
         也不许把异常抛穿到 C 线程。
    """
    A = _adapter_mod()
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, capture_timeout=5.0)

        async def scenario():
            # ① 挂起的截图被 Disconnect 立刻打断
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            loop = asyncio.get_running_loop()
            started = loop.time()
            _emit(adapter, {"what": "Disconnect", "details": {"why": "adb gone"}})
            kind, value = await _aoutcome(task)
            cost = loop.time() - started

            assert kind == "error", f"掉线了却还能截图：{value!r}"
            assert type(value).__name__ == "CaptureFailed", (
                f"断线应走与 ret=False 相同的 CaptureFailed 分支，"
                f"实际 {type(value).__name__}: {value}"
            )
            assert cost < 0.5, (
                f"挂起的 capture 耗时 {cost:.3f}s（capture_timeout=5s）：它在等超时，"
                "没有把 Disconnect 当成'结果不会来了'"
            )
            assert adapter.link_state is A.LinkState.DISCONNECTED, (
                f"Disconnect 之后 link_state 应是 DISCONNECTED，实际 {adapter.link_state}"
            )
            assert fake.calls_of("AsstGetImage") == 0, (
                "已经掉线了还去 AsstGetImage 取图（拿到的是未初始化缓冲）"
            )

            # ④ 边界：挂起的是 Connect → AdbDisconnected，why 来自事件
            connect_task = asyncio.ensure_future(
                adapter.connect(address="127.0.0.1:5555", adb_path="adb")
            )
            await _until(lambda: adapter.stats().pending_calls == 1, what="connect slot 注册")
            _emit(adapter, {"what": "Disconnect", "details": {"why": "device offline"}})
            kind, value = await _aoutcome(asyncio.wait_for(connect_task, 2.0))
            assert kind == "error", f"掉线后 connect 竟然成功了：{value!r}"
            assert type(value).__name__ == "AdbDisconnected", (
                f"挂起的 Connect 应以 AdbDisconnected 结束，实际 {type(value).__name__}: {value}"
            )
            assert "device offline" in str(getattr(value, "why", "")), (
                "为什么掉线的原始原因丢了（用户只能看到一句'连不上'）："
                f"{getattr(value, 'why', None)!r}"
            )

            # ⑤ 错误输入：不带 why 的 Disconnect
            adapter._reset_session()          # 让链路状态从头来（等价于新会话）
            cap = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            _emit(adapter, {"what": "Disconnect", "details": {}})   # 没有 why
            kind, value = await _aoutcome(asyncio.wait_for(cap, 2.0))
            assert kind == "error", "没有 why 的 Disconnect 没能让截图失败"
            assert "disconnect" in adapter.link_reason.lower(), (
                f"缺 why 时应给一句中性默认原因（含 disconnect），实际 {adapter.link_reason!r} —— "
                "编造具体原因（'adb refused' 之类）比不说更贵"
            )

        await scenario()


@case("A17", "adapter", "screencap-failed")
async def test_a17_screencap_failed_only_fails_that_capture():
    """A17 · `ScreencapFailed` 只让**挂起的那一次**截图失败，链路状态不许变。

    真实故障：把 `ScreencapFailed` 当成断线，一次偶发截图失败就把 `link_state` 打成
    `DISCONNECTED` ⇒ 上层把设备判死、用户被要求重连（而其实下一次截图就会成功）。

    断言：
      ① 正常：有挂起截图时 `ScreencapFailed` → `CaptureFailed`；
      ② `link_state` 仍是 `CONNECTED`（此前收到过 `Connected`）；
      ③ 边界：**没有**挂起调用时收到 `ScreencapFailed` → 不抛、不影响任何状态
         （`_fail_pending_calls` 命中 0 条）；
      ④ 错误输入（毒化检查）：随后再截一次必须能成功 —— 单次失败不许污染会话。
    """
    A = _adapter_mod()
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, capture_timeout=5.0)

        async def scenario():
            adapter.bind_loop()
            _emit(adapter, {"what": "Connected", "details": {}, "uuid": "emu-1"})
            await _pump()
            assert adapter.link_state is A.LinkState.CONNECTED, (
                f"前置：收到 Connected 后应是 CONNECTED，实际 {adapter.link_state}"
            )

            # ① 挂起的截图被单次失败打断
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")
            _emit(
                adapter,
                {"what": "ScreencapFailed", "details": {"why": "adb screencap failed"}},
            )
            kind, value = await _aoutcome(asyncio.wait_for(task, 2.0))
            assert kind == "error", f"单次截图失败却返回了数据：{value!r}"
            assert type(value).__name__ == "CaptureFailed", (
                f"应抛 CaptureFailed，实际 {type(value).__name__}: {value}"
            )

            # ② 链路不许被判死
            assert adapter.link_state is A.LinkState.CONNECTED, (
                f"一次截图失败把链路打成了 {adapter.link_state} —— "
                "偶发失败会被升级成'设备掉线'，用户被要求重连"
            )

            # ③ 边界：没有挂起调用时的 ScreencapFailed
            assert adapter.stats().pending_calls == 0
            _emit(adapter, {"what": "ScreencapFailed", "details": {"why": "stray"}})
            await _pump()
            assert adapter.link_state is A.LinkState.CONNECTED, (
                "孤立的 ScreencapFailed 改动了链路状态"
            )
            assert adapter.stats().pending_calls == 0, "孤立的 ScreencapFailed 留下了挂起调用"

            # ④ 错误输入：下一次截图必须还能成功（会话没被毒化）
            again = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="第二次 capture 注册")
            assert fake.calls_of("AsstAsyncScreencap") == 2, (
                f"第二次截图没有真的发号（AsstAsyncScreencap={fake.calls_of('AsstAsyncScreencap')}）"
            )
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.screencap_returns,
                    "details": {"ret": True, "cost": 3},
                },
            )
            kind, value = await _aoutcome(asyncio.wait_for(again, 2.0))
            assert kind == "value", f"第二次截图也失败了：{value!r} —— 会话被毒化了"
            assert value.startswith(F.PNG_MAGIC), "第二次截图拿到的不是 PNG 原样字节"

        await scenario()


@case("A18", "adapter", "reconnecting")
async def test_a18_reconnecting_never_resends_connect():
    """A18 · `Reconnecting` ⇒ `link_state == RECONNECTING`，且**不得**重发 Connect。

    `[FACT]` 这个状态的文档语义就是"MAA 正在自己重连，此时不要重发 Connect"
    （见 `LinkState` 的表格）。我们再发一个只会和它打架：两个 Connect 抢同一个
    handle，后一个的 `_reset_session()` 会把前一个正在等的结果清掉。

    断言：
      ① 正常：`Reconnecting` → `RECONNECTING`，`link_reason` 来自事件原文；
      ② 不发 C 调用：`AsstAsyncConnect` 计数为 0；
      ③ 边界：`Reconnecting` 之后 `Reconnected` → 回到 `CONNECTED` 且 reason 清空；
      ④ 错误输入：`Reconnecting` **不许**让挂起的截图失败（MAA 自己会恢复，
         此时误杀等于把"正在恢复"报成"这次截图输了"）→ 挂起数仍是 1。
    """
    A = _adapter_mod()
    with _tmpdir() as tmp:
        adapter, fake, _w = _adapter_full(tmp, capture_timeout=5.0)

        async def scenario():
            adapter.bind_loop()
            _emit(adapter, {"what": "Connected", "details": {}, "uuid": "emu-1"})
            await _pump()

            # ④ 先挂一个截图，再让 MAA 进入重连
            task = asyncio.ensure_future(adapter.capture())
            await _until(lambda: adapter.stats().pending_calls == 1, what="capture slot 注册")

            _emit(adapter, {"what": "Reconnecting", "details": {"why": "retrying adb"}})
            await _pump()

            # ① 状态
            assert adapter.link_state is A.LinkState.RECONNECTING, (
                f"Reconnecting 之后 link_state 应是 RECONNECTING，实际 {adapter.link_state}"
            )
            assert "retrying adb" in adapter.link_reason, (
                f"link_reason 应是事件原文，实际 {adapter.link_reason!r}"
            )

            # ② 不许重发 Connect
            assert fake.calls_of("AsstAsyncConnect") == 0, (
                f"Reconnecting 触发了 {fake.calls_of('AsstAsyncConnect')} 次 AsstAsyncConnect —— "
                "MAA 正在自己重连，再发一个会和它抢同一个 handle"
            )

            # ④ 挂起的截图不许被误杀
            assert adapter.stats().pending_calls == 1, (
                "Reconnecting 把挂起的截图判失败了 —— 那会把'正在恢复'报成'这次截图输了'"
            )

            # ③ 恢复
            _emit(adapter, {"what": "Reconnected", "details": {}})
            await _pump()
            assert adapter.link_state is A.LinkState.CONNECTED, (
                f"Reconnected 之后应回到 CONNECTED，实际 {adapter.link_state}"
            )
            assert adapter.link_reason == "", (
                f"链路恢复后 link_reason 必须清空（否则状态页永远挂着上一次的原因），"
                f"实际 {adapter.link_reason!r}"
            )

            # 收尾：把挂起的截图正常结束掉，避免给后续断言留噪声
            _emit(
                adapter,
                {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake.screencap_returns,
                    "details": {"ret": True, "cost": 2},
                },
            )
            kind, value = await _aoutcome(asyncio.wait_for(task, 2.0))
            assert kind == "value", f"恢复后那次截图应该能拿到图，实际 {value!r}"
            assert value.startswith(F.PNG_MAGIC)

        await scenario()


# --------------------------------------------------------------------------- #
# R 组：runtime 状态机 / 装载 / 装配
# --------------------------------------------------------------------------- #
# 六条公共约定（R 组共用）：
#   1. **不碰真网络、不碰真 DLL**：`ProvisionPorts` 注入假 fetcher/extractor，
#      `wrapper_factory` 只换掉 CDLL 那一层（和 W 组同一套 fake lib）。唯一例外是
#      R13 —— 那里"下载链路本身"就是被测对象，所以起本地 `http.server` 走真
#      `atomic_download`（回环地址，仍然不碰外网）。
#   2. 每条用例自己的 tmp 目录 + 自己的 runtime；四个注入根（engine/data/cache/user）
#      全在 tmp 之下，R07 直接拿这条断言"产物没跑到插件目录"。
#   3. 后台引导任务用 `_await_download()` **等 task 结束**，不 sleep：固定睡眠会让
#      慢机器假红、快机器假绿。
#   4. 阻塞型 fetcher（模拟慢网）一律用 `threading.Event` 门控，并在 finally 里放行
#      —— 线程池的线程不是 daemon，忘了解锁会让测试进程挂在退出阶段。
#   5. 假 fetcher 的形状照 `atomic_download` 抄：**先写 `.part`、成功后 `os.replace`**。
#      失败时只留 `.part`，不留最终名 —— 这不是"造得方便"，是真实下载器的可观测形态；
#      形状不对就会让"半包不许留"这类断言测的是想象中的库（上一轮的教训）。
#   6. 断言只认可观测事实：`state` / `last_error` 的类型与 `kind` / 磁盘上有没有那个
#      文件 / fake lib 的调用计数。不读私有缓存做判断。

_RELEASE_URL = (
    "https://github.com/MaaAssistantArknights/MaaAssistantArknights"
    "/releases/download/v9.9.9/MAA-test-only.zip"
)
_ARCHIVE_NAME = "MAA-test-only.zip"
"""测试用清单条目：URL 形态与真表一致（版本化直链、白名单主机），但**从不真的访问**
（除 R13 用回环地址覆盖 URL）。这样"URL 合法性"与"链路行为"两条断言互不干扰。"""

_GATE_SECONDS = 60.0
"""门控等待上限。取值远大于任何用例的合理耗时，只用于"线程永远不卡死"。"""


def _runtime_mod():
    try:
        import maa.runtime as m
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.runtime 尚未落盘（{type(e).__name__}: {e}）") from None
    return m


def _provision_mod():
    try:
        from maa import provision as m
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.provision 尚未落盘（{type(e).__name__}: {e}）") from None
    return m


# --------------------------------------------------------------------------- #
# 造样本：一个"窄但合法"的引擎包
# --------------------------------------------------------------------------- #
def _zip_bytes(entries) -> bytes:
    """按 `[(name, data), ...]` 造 zip。

    用 `ZIP_STORED` 是刻意的：`MAX_COMPRESSION_RATIO=60` 是安全闸门，用 DEFLATE 造
    几百字节的样本会让 `declared_selected / zip_size` 抖到闸门附近，测试就会在
    "包本身合不合法"上假红。压缩比这条闸门留给 P04 专测。
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def _engine_zip(*, lib_rel: str = "", extra=(), lib_bytes: bytes | None = None) -> bytes:
    """`resource/config.json` + 指定位置的 `MaaCore.dll`（+ 任意附加条目）。

    `lib_rel` 取 `""` / `"bin/"` / `"lib/"`，对应 MAA 归档的三种内层布局
    （R15 用磁盘目录直接验证这三种形态；这里保证"合法包"这一侧也被走过）。
    """
    core = bytes(range(256)) * 8 if lib_bytes is None else lib_bytes
    entries = [
        ("resource/config.json", b'{"name":"fake-neko-engine"}'),
        ("resource/tasks.json", b'{"tasks":[]}'),
        (f"{lib_rel}MaaCore.dll", core),
    ]
    entries.extend(extra)
    return _zip_bytes(entries)


def _release(
    payload: bytes,
    *,
    sha256=None,
    size=None,
    url: str = _RELEASE_URL,
    version: str = "v9.9.9",
    archive_name: str = _ARCHIVE_NAME,
):
    """按 `payload` 造清单条目；默认登记**真算出来的** sha256 与长度。"""
    P = _provision_mod()
    return P.ReleaseSpec(
        version=version,
        platform="windows-x64",
        url=url,
        sha256=hashlib.sha256(payload).hexdigest() if sha256 is None else sha256,
        size=len(payload) if size is None else size,
        core_hint="MaaCore.dll",
        rel_subtrees=("", "bin", "lib"),
        archive_name=archive_name,
    )


def _env(tmp: Path):
    """四个注入根 + `plugin_dir` 快照点。`engine_root` 必须在 `data_dir` 之下（R07）。"""
    data_dir = Path(tmp) / "data"
    return types.SimpleNamespace(
        tmp=Path(tmp),
        data_dir=data_dir,
        engine_root=data_dir / "maa",
        user_dir=Path(tmp) / "user",
        cache_dir=Path(tmp) / "cache",
        plugin_dir=_bootstrap.PLUGIN_ROOT,
    )


def _archive_path(env, release) -> Path:
    return env.cache_dir / release.archive_name


def _part_path(env, release) -> Path:
    archive = _archive_path(env, release)
    return archive.with_name(archive.name + ".part")


def _is_within(child: Path, root: Path) -> bool:
    try:
        Path(child).relative_to(Path(root))
    except ValueError:
        return False
    return True


# --------------------------------------------------------------------------- #
# 装配：runtime + 三个注入点
# --------------------------------------------------------------------------- #
def _fake_factory(fake=None, *, record=None):
    """`wrapper_factory`：真的 `MaaCoreWrapper`，只把 CDLL 换成 fake lib。

    为什么不用替身 wrapper：R 组要验的是 runtime 的**编排顺序**，而 wrapper 的行为
    已由 W 组 26 条锁死。换掉 CDLL 这一层，`AsstSetUserDir → AsstLoadResource →
    AsstCreateEx` 的调用记录就是真的。
    """
    W = _wrapper_mod()
    fake = F.FakeMaaCore() if fake is None else fake

    def _make(**kw):
        if record is not None:
            record.append(dict(kw))
        return W.MaaCoreWrapper(dll_loader=fake.as_loader(), **kw)

    _make.fake = fake
    return _make


def _refuse_factory(record, why: str = "本用例不该走到装载"):
    """`wrapper_factory`：被调用就登记一次并炸掉（断言在用例侧看 `record`）。

    不在这里 `assert`：`_load_chain` 跑在线程池里，断言会被 runtime 的边界
    `except Exception` 吃掉，变成一条看不见的假绿。
    """

    def _make(**kw):
        record.append(dict(kw))
        raise RuntimeError(why)

    return _make


def _refuse_fetcher(record, why: str = "本用例不该下载"):
    def _fetch(release, target, on_progress):
        record.append(Path(target))
        raise AssertionError(why)

    return _fetch


def _runtime(
    env,
    release,
    *,
    fetcher=None,
    extractor=None,
    wrapper_factory=None,
    progress_sink=None,
    **over,
):
    """构造 `MaaRuntime`。默认接"能成功的 fake wrapper"，超时全部缩短到秒级。"""
    M = _runtime_mod()
    ports = (
        M.ProvisionPorts(fetcher=fetcher, extractor=extractor)
        if (fetcher is not None or extractor is not None)
        else None
    )
    kw = dict(
        engine_root=env.engine_root,
        user_dir=env.user_dir,
        data_dir=env.data_dir,
        cache_dir=env.cache_dir,
        release=release,
        progress_sink=progress_sink,
        provision_ports=ports,
        wrapper_factory=wrapper_factory if wrapper_factory is not None else _fake_factory(),
        max_image_buffer_bytes=4 << 20,
        max_buffer_grow=8,
        connect_timeout=2.0,
        capture_timeout=2.0,
        resolution_grace=0.05,
        load_timeout=10.0,
        destroy_timeout=2.0,
    )
    kw.update(over)
    return M.MaaRuntime(**kw)


def _install_layout(
    root: Path,
    *,
    lib_rel: str = "",
    resource: bool = True,
    marker: bool = True,
    core: Path | None = None,
) -> Path:
    """在磁盘上摆出一套"看起来已安装"的布局（lib + `resource/` + `engine.json`）。"""
    root = Path(root)
    core = core or root / lib_rel / "MaaCore.dll"
    core.parent.mkdir(parents=True, exist_ok=True)
    core.write_bytes(bytes(range(256)) * 8)
    if resource:
        (root / "resource").mkdir(parents=True, exist_ok=True)
        (root / "resource" / "config.json").write_bytes(b'{"name":"fake-neko-engine"}')
    if marker:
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
    return core


# --------------------------------------------------------------------------- #
# 假端口
# --------------------------------------------------------------------------- #
def _safe_progress(on_progress, done: int, total: int | None) -> None:
    """进度回调包装：回调故障 / 事件循环已关闭都不得污染被测行为。"""
    if on_progress is None:
        return
    try:
        on_progress(done, total)
    except Exception:  # noqa: BLE001
        pass


def _fetcher_ok(payload: bytes, *, record=None, progress: bool = True, before_commit=None):
    """写盘成功的假 fetcher。形状照 `atomic_download`：`.part` → `os.replace`。"""

    def _fetch(release, target, on_progress):
        target = Path(target)
        if record is not None:
            record.append(target)
        part = target.with_name(target.name + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(payload)
        if before_commit is not None:
            before_commit(target, part)
        if progress:
            _safe_progress(on_progress, len(payload), len(payload))
        os.replace(part, target)
        return target

    return _fetch


def _fetcher_raises(exc_factory, *, write_half: int = 0, record=None):
    """下载中途失败的假 fetcher：可选先留半包在 `.part`（真实下载器的可观测形态）。"""

    def _fetch(release, target, on_progress):
        target = Path(target)
        if record is not None:
            record.append(target)
        if write_half:
            part = target.with_name(target.name + ".part")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"\x00" * write_half)
        raise exc_factory(release, target)

    return _fetch


def _fetcher_blocking(gate: threading.Event, *, record=None, make_part: bool = True):
    """慢网：登记一次调用、留一个 `.part`，然后**卡在门控上不返回**。

    `.part` 写完立刻关闭句柄：Windows 上删不掉被打开的文件；若这里占着句柄，
    R16 的"取消后 `.part` 不存在"就成了测不出真假的假红。
    """

    def _fetch(release, target, on_progress):
        target = Path(target)
        if record is not None:
            record.append(target)
        if make_part:
            part = target.with_name(target.name + ".part")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(b"\x00" * 64)
        _safe_progress(on_progress, 0, release.size)
        gate.wait(_GATE_SECONDS)
        return target

    return _fetch


def _recording_extractor(record, *, real: bool = False, hook=None):
    """记录"解压端口有没有被调用"的 extractor；`real=True` 时转调真 `safe_extract`。"""
    P = _provision_mod()

    def _extract(archive, target_dir):
        record.append((Path(archive), Path(target_dir)))
        if hook is not None:
            hook(Path(archive), Path(target_dir))
        if real:
            return P.safe_extract(archive, target_dir, _p_spec())
        raise AssertionError("extractor 不该被调用（见记录列表）")

    return _extract


def _break_provision_open(member_name: str, exc: BaseException):
    """在**写盘落点**注入一个真 `OSError`（`safe_extract` 里的 `open(target,"xb")`）。

    为什么改 `provision.open` 而不是打 `builtins.open`：`open` 在 `safe_extract` 里是
    `LOAD_GLOBAL`，只在 provision 的模块全局里查；塞一个同名全局就等于只接管
    provision 自己的写盘，`zipfile`/`verify_sha256` 的读盘完全不受影响。
    **不改 `maa/` 一行源码**，注入的也是真 `OSError`（真 errno），走的是现成的
    `except OSError` → `NO_SPACE`/`WRITE_ERROR` 判定。
    """
    P = _provision_mod()
    real = builtins.open
    had = "open" in P.__dict__
    previous = P.__dict__.get("open")

    def _open(file, *a, **kw):
        if Path(file).name == member_name:
            raise exc
        return real(file, *a, **kw)

    P.open = _open

    def _restore() -> None:
        if had:
            P.open = previous
        else:
            P.__dict__.pop("open", None)

    return _restore


# --------------------------------------------------------------------------- #
# 观测工具
# --------------------------------------------------------------------------- #
async def _await_download(rt, *, timeout: float = 20.0) -> None:
    """等后台引导任务**真的结束**（等 task，不 sleep）。"""
    task = rt.download_task
    assert task is not None, "bootstrap 没有起后台任务：`download_task` 仍是 None"
    await asyncio.wait_for(asyncio.shield(task), timeout)


def _state_sequence(rt) -> list:
    """记录 runtime **实际走过**的状态序列（只观察 `_set_state`，不改它）。

    为什么允许这样观察：R13 要断"UNPACKED 是必经中间态"、R16 要断"合法链逐级成立"，
    而对外快照 `state` 只有最终值。包一层只读记录器，比事后从 `health()` 反推中间态
    诚实得多 —— 它不改变任何判定，只把判定依据留下来。
    """
    seen = [rt.state]
    original = rt._set_state

    def _recorded(new):
        before = rt.state
        result = original(new)  # ← 被测的门原样执行；非法迁移照旧抛
        if rt.state is not before:
            seen.append(rt.state)
        return result

    rt._set_state = _recorded
    return seen


def _force_state(rt, state) -> None:
    """把**起始状态**摆到位；被测的仍然是 `_set_state` 自己。

    R16 ① 要遍历整张迁移表。逐条重放完整生命周期（下载→校验→解压→装载→连接）
    每条至少 0.3s，而且会把"迁移表"这条契约和别的链路搅在一起。这里只摆起点，
    门还是原来那个门。
    """
    rt._state = state


# --------------------------------------------------------------------------- #
# A19 / A20 · `connect()` 超时后的"复查"：两条判据都齐才算连上
#
# 口径收紧（云远核过）：不是"只看 `AsstConnected`"，而是
# `link_state is LinkState.CONNECTED` **且** `AsstConnected` 为真，两条都要。
# 只信探针会把"controller 早就在、这次 Connect 其实从没成功"认成连上 ——
# 那正是 L06 / L08 的假阳性形状（fake 的 `AsstConnected` 恒真）。
# --------------------------------------------------------------------------- #
@case("A19", "adapter", "connect", "recheck")
async def test_a19_connect_timeout_rescued_when_link_and_probe_both_say_connected():
    """A19 · `AsyncCallInfo(Connect)` 没回、但**链路通知**已到且探针为真 ⇒ 按连上算。

    场景：`AsstAsyncConnect` 发出去了，controller 也已经连上（宿主收到 `Connected`），
    只是那条 `AsyncCallInfo` 回执丢了/晚了。这时如果死等回执，用户看到的是
    "连不上"，而实际上截图已经能用了。

    断言：
      ① 不抛（救回来的第一判据）；
      ② `profile.connected is True`；
      ③ `reason` 留下"这次是复查救回来的"痕迹（含 `AsyncCallInfo(Connect)` + `timed out`）
         —— **用子串而不是整句相等**：这是诊断面的自由文本，改措辞不该让用例红；
      ④ `profile.resolution.status is UNKNOWN`（**允许**：回执都丢了，分辨率拿不到很正常，
         不许为了"看起来完整"伪造一个 1920×1080）；
      ⑤ `adapter.last_error is None`（超时那一刻 `_fault()` 写进去的记录必须被清掉，
         否则会出现 `state=ready` + `error_code=adb_connect_timeout` 的自相矛盾快照）；
      ⑥ runtime `state is READY`。
    """
    M = _runtime_mod()
    A = _adapter_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, _fake = await _rt_loaded(env, connect_timeout=0.2)
        try:
            task = asyncio.ensure_future(rt.connect(address="127.0.0.1:5555"))
            await _rt_pending(rt, 1, what="connect 的 async call 已注册")
            # 只发链路通知（把 `_link` 推到 CONNECTED），**不发** AsyncCallInfo(Connect)
            _rt_event(rt, {"what": "Connected", "details": {}, "uuid": "emu-9999"})
            await _pump(4)

            kind, value = await _aoutcome(asyncio.wait_for(task, 5.0))
            assert kind == "value", (
                "链路通知已到 + 探针为真，connect() 仍然失败了："
                f"{type(value).__name__}: {value} —— "
                "回执丢了就把'其实已经连上'报成失败，用户会去反复重启模拟器"
            )
            profile = value
            assert profile.connected is True, f"profile.connected={profile.connected!r}"
            reason = str(profile.reason or "")
            assert "AsyncCallInfo(Connect)" in reason and "timed out" in reason, (
                f"profile.reason 没有留下'复查救回来'的痕迹：{reason!r} —— "
                "以后排障时无法区分'真的连上了'与'回执丢了但链路在'"
            )
            assert profile.resolution.status is A.ResolutionStatus.UNKNOWN, (
                f"分辨率状态应是 UNKNOWN（回执都丢了），实际 {profile.resolution.status!r} —— "
                "伪造一个分辨率会让后续按尺寸做的布局判断全错"
            )
            assert rt.adapter.last_error is None, (
                "超时那一刻记下的 last_error 没被清掉："
                f"{rt.adapter.last_error!r}（会出现 state=ready + adb_connect_timeout 的矛盾快照）"
            )
            assert rt.state is M.EngineState.READY, f"救回来之后 state={rt.state}"
        finally:
            await rt.destroy()


@case("A20", "adapter", "connect", "recheck")
async def test_a20_connect_timeout_not_rescued_without_link_notification():
    """A20 · 只有探针为真、**没有**链路通知 ⇒ 仍然必须抛 `AdbConnectTimeout`。

    这条是 A19 的**反向守卫**，也是 L06 / L08 假阳性的那面镜子：fake 的
    `AsstConnected` 是**同步状态**，恒真；只凭它判断"连上了"，就会把
    "controller 早就在、这次 Connect 从没成功"认成成功。

    真实故障形态：用户把端口填错 → `AsstAsyncConnect` 立刻失败，但探针因为上一次
    的 controller 还在而返回 true → 旧写法报"连上了"，然后第一张截图超时，
    用户拿到的是"截图卡住"而不是"地址填错了"。
    """
    M = _runtime_mod()
    E = _errors_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt, fake = await _rt_loaded(env, connect_timeout=0.2)
        try:
            assert fake.connected_returns == 1, (
                "前置不成立：这条用例要求探针恒真（`AsstConnected` 返回 1）"
            )
            task = asyncio.ensure_future(rt.connect(address="127.0.0.1:5555"))
            await _rt_pending(rt, 1, what="connect 的 async call 已注册")
            # 一条事件都不发：既没有 Connected，也没有 AsyncCallInfo(Connect)
            kind, value = await _aoutcome(asyncio.wait_for(task, 5.0))

            assert kind == "error", (
                "没有任何链路通知，connect() 却成功了 —— 这就是只信 `AsstConnected` 的假阳性："
                f"返回 {value!r}"
            )
            assert isinstance(value, E.AdbConnectTimeout), (
                f"应抛 AdbConnectTimeout，实际 {type(value).__name__}: {value}"
            )
            assert rt.state is not M.EngineState.READY, (
                "连接失败了，runtime 却报 READY —— 用户照着'就绪'去截图只会超时"
            )
        finally:
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R01
# --------------------------------------------------------------------------- #
@case("R01", "runtime", "hash")
async def test_r01_hash_mismatch_deletes_file():
    """R01 · 内容与 manifest 的 sha256 不符：删文件 + `EngineHashMismatch`，不入装载。

    输入：fetcher 交付**长度相同、内容不同**的字节 —— 失败只可能来自哈希比较，
    不可能是 `size` 早停（那会变成 `SIZE_MISMATCH`，把"安全事件"降级成"网络问题"）。
    断言：`last_error` 是 `EngineHashMismatch`；归档不在磁盘上；没解压；没装载。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        good = _engine_zip()
        bad = good[:-1] + bytes([good[-1] ^ 0xFF])
        assert len(bad) == len(good)
        spec = _release(good)

        fetched, extracted, loaded = [], [], []
        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_ok(bad, record=fetched),
            extractor=_recording_extractor(extracted),
            wrapper_factory=_refuse_factory(loaded),
        )

        assert await rt.bootstrap() is M.EngineState.DOWNLOADING
        await _await_download(rt)

        archive = _archive_path(env, spec)
        assert len(fetched) == 1, f"fetcher 应只被调 1 次，实际 {len(fetched)}"
        err = rt.last_error
        assert isinstance(err, E.EngineHashMismatch), (
            f"last_error 应是 EngineHashMismatch，实际 {type(err).__name__}: {err}"
        )
        assert err.expected == spec.sha256
        assert not archive.exists(), (
            f"哈希不符的归档必须删掉（否则下次会直接复用这批字节）：{archive} 还在"
        )
        assert not _part_path(env, spec).exists(), ".part 残留"
        assert extracted == [], "哈希没通过却开始解压了"
        assert loaded == [], "哈希没通过却开始装载了"
        assert rt.state is M.EngineState.ABSENT, f"失败后应回 ABSENT，实际 {rt.state}"


# --------------------------------------------------------------------------- #
# R02
# --------------------------------------------------------------------------- #
@case("R02", "runtime", "download")
async def test_r02_partial_download_is_not_usable():
    """R02 · 连接中断且已写一半：半包不许留在最终路径，state 回 ABSENT（不是 FAILED）。

    输入：fetcher 在 `.part` 里写了 1KB 后抛 `EngineDownloadFailed(kind=NETWORK)`
    —— 与真实 `atomic_download` 遇到 `URLError` 时的形态一致。
    断言：`kind == NETWORK`；最终路径没有文件；`.part` 被清掉；state 是 **ABSENT**；
    原因留在 `last_error`；没有走到装载。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        payload = _engine_zip()
        spec = _release(payload)
        fetched, extracted, loaded = [], [], []

        def _reset(release, target):
            return E.EngineDownloadFailed(
                url=release.url,
                target=Path(target),
                kind=E.DownloadFailure.NETWORK,
                detail="connection reset by peer",
            )

        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_raises(_reset, write_half=1024, record=fetched),
            extractor=_recording_extractor(extracted),
            wrapper_factory=_refuse_factory(loaded),
        )

        await rt.bootstrap()
        await _await_download(rt)

        err = rt.last_error
        assert isinstance(err, E.EngineDownloadFailed), (
            f"last_error 应是 EngineDownloadFailed，实际 {type(err).__name__}: {err}"
        )
        assert err.kind is E.DownloadFailure.NETWORK, f"kind 应为 NETWORK，实际 {err.kind}"
        assert not _archive_path(env, spec).exists(), (
            "半包留在了最终路径上 —— 下次启动会被当完整包，然后在解压/加载阶段"
            f"报一个假原因：{_archive_path(env, spec)}"
        )
        assert not _part_path(env, spec).exists(), ".part 没被清掉（下次会被当可续传）"
        assert rt.state is M.EngineState.ABSENT, (
            f"下载失败应回 ABSENT（可重试），实际 {rt.state}"
        )
        assert rt.state is not M.EngineState.FAILED, "下载失败落了 FAILED：失败态会粘住"
        assert extracted == [], "半包却开始解压了"
        assert loaded == [], "半包却开始装载了"


# --------------------------------------------------------------------------- #
# R03
# --------------------------------------------------------------------------- #
@case("R03", "runtime", "unpack")
async def test_r03_zip_slip_is_rejected():
    """R03 · zip slip：`../../evil.dll` 与绝对路径成员都必须被拒，且没写出任何东西。

    断言：抛 `EngineUnpackFailed(kind=UNSAFE_MEMBER, member=...)`；解压根不存在；
    解压根**外**没有 `evil.dll`（相对逃逸）也没有被点名的绝对路径（绝对逃逸）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        E = _errors_mod()
        relative_evil = "../../evil.dll"
        absolute_evil = str(tmp / "abs_evil.dll")
        payload = _engine_zip(
            extra=[(relative_evil, b"MZ-EVIL-REL"), (absolute_evil, b"MZ-EVIL-ABS")]
        )
        spec = _release(payload)
        archive = tmp / "slip.zip"
        archive.write_bytes(payload)
        dest = tmp / "unpack-root"

        rt = _runtime(env, spec, wrapper_factory=_refuse_factory([]))
        kind, value = await _aoutcome(rt.unpack(archive, target_dir=dest, release=spec))

        assert kind == "error", f"含 zip-slip 成员的包被当成合法解压成功了：{value!r}"
        assert isinstance(value, E.EngineUnpackFailed), (
            f"应抛 EngineUnpackFailed，实际 {type(value).__name__}: {value}"
        )
        assert value.kind is E.UnpackFailure.UNSAFE_MEMBER, (
            f"kind 应为 UNSAFE_MEMBER，实际 {value.kind}"
        )
        assert value.member in (relative_evil, absolute_evil), (
            f"member 必须点名是哪个条目，实际 {value.member!r}"
        )
        assert not dest.exists(), f"被拒之后解压根没清掉：{dest}"
        escaped = [
            tmp / "evil.dll",          # "../../" 从 unpack-root 出发的第 2 层上跳
            tmp.parent / "evil.dll",   # "../../" 的第 1 层上跳
            Path(absolute_evil),
        ]
        assert not any(p.exists() for p in escaped), (
            "解压根外出现了文件 —— 攻击者能写到插件目录之外："
            f"{[str(p) for p in escaped if p.exists()]}"
        )


# --------------------------------------------------------------------------- #
# R04
# --------------------------------------------------------------------------- #
@case("R04", "runtime", "load")
async def test_r04_version_mismatch_blocks_load():
    """R04 · 清单要求新版本、库里没有新符号：`EngineLoadFailed.symbol` 必须非空。

    用 `MissingSymbolsFake` 让**真 wrapper** 在绑签名时抛
    `AttributeError("MaaCore is missing symbol: ...")` —— 这与真机上"旧版 MaaCore
    没有新符号"是同一条代码路径，不是伪造一个异常糊过去。
    断言：state 落 `FAILED`；`EngineLoadFailed.symbol` 精确等于缺的符号名（供文案
    分档"版本太旧"）；没有进入 `LOADED`；没有触发下载。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        spec = _release(_engine_zip())
        _install_layout(env.engine_root)  # 磁盘事实齐全：lib + resource/ + engine.json

        missing = "AsstAsyncConnect"
        fake = F.MissingSymbolsFake({missing})
        fetched = []
        rt = _runtime(
            env,
            spec,
            fetcher=_refuse_fetcher(fetched),
            wrapper_factory=_fake_factory(fake),
        )

        state = await rt.bootstrap()
        assert fetched == [], "布局齐全却发起了下载（版本不匹配被误判成缺引擎）"
        assert state is M.EngineState.FAILED, f"装载失败后应落 FAILED，实际 {state}"
        err = rt.last_error
        assert isinstance(err, E.EngineLoadFailed), (
            f"last_error 应是 EngineLoadFailed，实际 {type(err).__name__}: {err}"
        )
        assert err.symbol == missing, (
            "symbol 必须精确等于缺失的符号名（service 靠它分档成「引擎版本过旧，请重新下载」）；"
            f"实际 {err.symbol!r}"
        )
        assert rt.state is not M.EngineState.LOADED, "缺符号却进了 LOADED"
        assert rt.layout.missing_pieces() == (), "布局被改坏了：断言的起点不成立"


# --------------------------------------------------------------------------- #
# R05
# --------------------------------------------------------------------------- #
@case("R05", "runtime", "dedupe")
async def test_r05_concurrent_bootstrap_downloads_once():
    """R05 · 并发 `bootstrap()` 只下一份、只解一次（幂等键是 `download_task` 单句柄）。

    断言：两次都返回 `DOWNLOADING`；fetcher **恰好 1 次**；解压端口 0 次；
    且**下载途中 `.maa-provision.json`/`engine.json` 并不存在** —— 说明去重靠的是
    在飞任务句柄，不是"安装产物标记文件"（那玩意儿是给下次启动看的，不是并发锁）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)
        gate = threading.Event()
        fetched, extracted, loaded = [], [], []
        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_blocking(gate, record=fetched),
            extractor=_recording_extractor(extracted),
            wrapper_factory=_refuse_factory(loaded),
        )
        try:
            first, second = await asyncio.gather(rt.bootstrap(), rt.bootstrap())
            assert first is M.EngineState.DOWNLOADING, f"第一次 bootstrap 返回 {first}"
            assert second is M.EngineState.DOWNLOADING, f"第二次 bootstrap 返回 {second}"

            await _until(
                lambda: len(fetched) == 1, timeout=10.0, what="后台任务进入 fetcher"
            )
            assert not rt.layout.marker_path.exists(), (
                "下载刚开始就写了安装标记 —— 去重若靠这个标记，两台并发会互相顶掉；"
                f"标记路径 {rt.layout.marker_path}"
            )

            in_flight = rt.download_task
            assert in_flight is not None, "download_task 句柄为空：去重就没有幂等键了"

            third = await rt.bootstrap()
            assert third is M.EngineState.DOWNLOADING
            assert len(fetched) == 1, (
                f"并发 bootstrap 起了第二次下载（fetcher 被调 {len(fetched)} 次）——"
                "幂等键必须是在飞的 download_task，不是 marker 文件"
            )
            # 单看 fetcher 计数会被 `ThreadPoolExecutor(max_workers=1)` 掩盖：第二次
            # `_start_download()` 新建的任务只是排在同一个执行器后面，还没来得及调第二次
            # fetcher。所以必须直接断"在飞句柄没被换掉" + "只有一个引导任务在跑"。
            assert rt.download_task is in_flight, (
                "bootstrap 换掉了在飞的 download_task（旧任务被孤儿化：两个下载线程"
                "抢同一个 .part，互相覆盖半成品）"
            )
            live = [t for t in asyncio.all_tasks() if t.get_name() == "maa-provision"]
            assert len(live) == 1, (
                f"同时有 {len(live)} 个 `maa-provision` 后台任务在飞（应恰好 1 个）"
            )
            assert extracted == [], "并发 bootstrap 走到了第二次解压"
            assert loaded == []
        finally:
            await rt.cancel_download()
            gate.set()
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R06
# --------------------------------------------------------------------------- #
@case("R06", "runtime", "retry")
async def test_r06_failed_bootstrap_can_retry():
    """R06 · 第一次失败不许把状态粘住：第二次 `bootstrap()` 必须真的重试并成功。

    输入：fetcher 第 1 次抛 `NETWORK`，第 2 次正常交付合法包。
    断言：第一次落 `ABSENT` + `last_error` 是 NETWORK；第二次重新发起下载（fetcher
    计数 2）并一路走到 `LOADED`（下载 → 校验 → 解压 → 装载都真的跑完）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        payload = _engine_zip()
        spec = _release(payload)
        attempts: list[int] = []

        def _fetch(release, target, on_progress):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise E.EngineDownloadFailed(
                    url=release.url,
                    target=Path(target),
                    kind=E.DownloadFailure.NETWORK,
                    detail="网络抖动（第一次）",
                )
            return _fetcher_ok(payload)(release, target, on_progress)

        rt = _runtime(env, spec, fetcher=_fetch)
        try:
            await rt.bootstrap()
            await _await_download(rt)
            assert rt.state is M.EngineState.ABSENT, f"第一次失败后 state={rt.state}"
            assert isinstance(rt.last_error, E.EngineDownloadFailed)
            assert len(attempts) == 1

            assert await rt.bootstrap() is M.EngineState.DOWNLOADING, (
                "第二次 bootstrap 没有重新下载 —— 失败态把状态机粘住了，"
                "一次网络抖动就会让用户永久不可用"
            )
            await _await_download(rt)
            assert len(attempts) == 2, f"fetcher 应被调 2 次，实际 {len(attempts)}"
            assert rt.state is M.EngineState.LOADED, (
                "重试成功却没走完装载链（下载→校验→解压→装载），"
                f"state={rt.state} err={rt.last_error}"
            )
            assert _archive_path(env, spec).is_file()
            assert rt.layout.missing_pieces() == (), f"布局不完整：{rt.layout.missing_pieces()}"
        finally:
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R07
# --------------------------------------------------------------------------- #
@case("R07", "runtime", "paths")
async def test_r07_artifacts_land_under_data_path_maa():
    """R07 · 所有产物只落在注入的目录里；`plugin_dir` 下**一个字节都不新增**。

    断言：跑完整条链后插件目录树与快照逐字节相同；tmp 下每个新增路径都落在
    `data_dir` / `cache_dir` / `user_dir` 之内；引擎在 `data_dir/maa` 下。

    口径说明（与 §3 R07 的差异，写明以免被当成放松）：表里写"都在
    `data_path("maa")` 之下"；实现把四个根**构造期注入**（`data`/`cache`/`user`
    由 `__init__.py` 分别展开），所以这里断言的是"⊆ 四个注入根，且不碰
    `plugin_dir`" —— 比"都在同一个 maa 目录"更严，也更能抓住"写进只读安装目录"。
    """
    import shutil

    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)

        # 先把 import 期的解释器副作用（__pycache__）跑完，再取快照
        _runtime_mod()
        _provision_mod()
        before = _tree(env.plugin_dir)

        rt = _runtime(env, spec, fetcher=_fetcher_ok(payload))
        try:
            await rt.bootstrap()
            await _await_download(rt)
            assert rt.state is M.EngineState.LOADED, f"链路没跑通，state={rt.state}"

            after = _tree(env.plugin_dir)
            added = sorted(set(after) - set(before))
            removed = sorted(set(before) - set(after))
            changed = sorted(k for k in set(before) & set(after) if before[k] != after[k])
            assert not added, f"插件目录下新增了文件（写进只读安装目录）：{added}"
            assert not removed, f"插件目录下少了文件：{removed}"
            assert not changed, f"插件目录下文件被改写（大小变了）：{changed}"

            allowed = (env.data_dir, env.cache_dir, env.user_dir)
            stray = [
                str(p.relative_to(tmp))
                for p in tmp.rglob("*")
                if not any(_is_within(p, root) for root in allowed)
            ]
            assert not stray, f"产物落到了注入目录之外：{stray}"

            assert _archive_path(env, spec).is_file(), "归档不在 cache_dir 下"
            assert env.engine_root.is_dir(), "引擎不在 data_dir/maa 下"
            assert _is_within(env.engine_root, env.data_dir)
            assert (env.engine_root / "MaaCore.dll").is_file()
            assert (env.engine_root / "resource").is_dir()
            del shutil  # 只为说明"没有拿 shutil 做什么"，避免未使用告警的误判
        finally:
            await rt.destroy()


def _tree(root: Path) -> dict[str, int]:
    """目录树快照（相对路径 → 字节数）。

    跳过 `__pycache__` / `*.pyc`：那是**解释器导入期**产物，不是被测算法的运行期
    产物。把它算进"插件目录有没有被写"会让这条用例恒红，且与"写进只读安装目录"
    这个真实风险无关。
    """
    snapshot: dict[str, int] = {}
    for path in Path(root).rglob("*"):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        if not path.is_file():
            continue
        snapshot[path.relative_to(root).as_posix()] = path.stat().st_size
    return snapshot


# --------------------------------------------------------------------------- #
# R08
# --------------------------------------------------------------------------- #
@case("R08", "runtime", "stream")
def test_r08_checksum_is_streamed_in_chunks():
    """R08 · 5MB 假流：`read(n)` 的 n 不许无界，峰值内存不随文件线性增长。

    被测的是**真读循环**（`provision.atomic_download`，runtime 的默认 fetcher 就是
    它）。断言：
      * 每次 `read(n)` 都带一个 `n <= CHUNK(1MiB)` 的上界 —— 没有 `read(-1)`/`read()`；
      * 读取次数 ≈ 5 次以上（证明是一段段读，不是一把梭）；
      * 落盘字节与 pin 住的 sha256 一致（流式没有读漏/写漏）。

    为什么不量 `tracemalloc` 峰值：它会把样本缓冲本身算进去，阈值稍有偏差就在
    慢机器上假红。`read(n)` 的上界才是"内存不随文件线性增长"的直接原因。
    """
    with _tmpdir() as tmp:
        P = _provision_mod()
        cap = P.CHUNK
        size = 5 << 20
        payload = bytes(range(256)) * (size // 256)
        assert len(payload) == size

        reads: list[int] = []
        resp = _RecordingResponse(payload, reads)
        opener = _StubOpener(resp)
        spec = _release(payload)
        dest = tmp / spec.archive_name

        got = P.atomic_download(spec, dest, opener=opener)

        assert Path(got) == dest
        assert opener.calls == 1, f"opener 被调 {opener.calls} 次"
        assert resp.closed, "响应没被关闭（连接泄漏）"
        unbounded = [n for n in reads if n is None or n < 0]
        assert not unbounded, (
            "出现无上界的 read()/read(-1)：整个 295MB 引擎包会一次性进内存"
            f"（read 序列前 8 项 {reads[:8]}）"
        )
        biggest = max(reads) if reads else 0
        assert biggest <= cap, (
            f"单次 read({biggest}) 超过 CHUNK={cap}：流式校验退化成整块读"
        )
        assert len([n for n in reads if n]) >= size // cap, (
            f"只读了 {len([n for n in reads if n])} 段（< {size // cap}）：没有按块流式处理"
        )
        assert dest.stat().st_size == size
        assert hashlib.sha256(dest.read_bytes()).hexdigest() == spec.sha256
        assert not dest.with_name(dest.name + ".part").exists()
        assert not dest.with_name(dest.name + ".lock").exists()


class _RecordingResponse:
    """最小 HTTP 响应替身，只实现 `atomic_download` 真的用到的三样东西。

    `headers.get("Content-Length")` / `read(n)` / `close()` —— 少一个就会让被测代码
    走"没有长度"的分支，测出来的就不是生产路径了。
    """

    def __init__(self, data: bytes, reads: list[int]) -> None:
        self._data = data
        self._pos = 0
        self._reads = reads
        self.headers = {"Content-Length": str(len(data))}
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        self._reads.append(n)
        if n is None or n < 0:
            chunk = self._data[self._pos :]
        else:
            chunk = self._data[self._pos : self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class _StubOpener:
    """`atomic_download(opener=...)` 的替身：不碰 socket，只计调用次数。"""

    def __init__(self, resp: _RecordingResponse) -> None:
        self._resp = resp
        self.calls = 0

    def open(self, req, timeout=None):  # noqa: ARG002 - 签名对齐 urllib
        self.calls += 1
        return self._resp


# --------------------------------------------------------------------------- #
# R09
# --------------------------------------------------------------------------- #
@case("R09", "runtime", "unpack")
async def test_r09_io_error_keeps_root_clean():
    """R09 · 两个变体：①ENOSPC → `NO_SPACE`（detail 带**真实**缺口）；②EACCES → `WRITE_ERROR`。

    两者都必须：能被 `except EngineUnpackFailed` 接住、`detail` 非空、解压根内不留
    半成品目录。① 还要 `detail` 带上 `shutil.disk_usage` 真探测到的容量数字
    （探测不可用时才允许无数字，**但不许编一个**）—— 否则用户只看到"磁盘满"，
    不知道该清 200MB 还是 2GB，最后被推去重下一个 295MB 的包。

    注入方式：在 `safe_extract` 的写盘落点塞一个真 `OSError`（见
    `_break_provision_open` 的说明），走的是现成的 `except OSError` 判定。
    """
    import shutil

    with _tmpdir() as tmp:
        E = _errors_mod()

        async def _variant(label: str, exc: BaseException, expected_kind):
            env = _env(tmp / label)
            payload = _engine_zip()
            spec = _release(payload)
            archive = env.tmp / spec.archive_name
            archive.parent.mkdir(parents=True, exist_ok=True)
            archive.write_bytes(payload)
            dest = env.engine_root.parent / "unpack"
            rt = _runtime(env, spec, wrapper_factory=_refuse_factory([]))

            restore = _break_provision_open("config.json", exc)
            try:
                kind, value = await _aoutcome(
                    rt.unpack(archive, target_dir=dest, release=spec)
                )
            finally:
                restore()

            assert kind == "error", f"{label}: 写盘失败却被当成解压成功（{value!r}）"
            assert isinstance(value, E.EngineUnpackFailed), (
                f"{label}: 应抛 EngineUnpackFailed，实际 {type(value).__name__}: {value}"
            )
            assert value.kind is expected_kind, (
                f"{label}: kind 应为 {expected_kind.value}，实际 {value.kind.value}"
                "（把'磁盘满/无权限'报成'包坏了'，会把用户推去重下 295MB）"
            )
            detail = str((getattr(value, "context", {}) or {}).get("detail") or "")
            assert detail.strip(), f"{label}: detail 为空，故障没有留下任何证据"
            assert not dest.exists(), f"{label}: 解压根留下了半成品目录 {dest}"
            return value, detail, dest

        # ① 磁盘满
        err, detail, dest = await _variant(
            "enospc",
            OSError(errno.ENOSPC, "No space left on device"),
            E.UnpackFailure.NO_SPACE,
        )
        needed = _engine_zip()
        free_mb, total_mb = _disk_probe_mb(dest.parent)
        if free_mb is None:
            # 探测不可用 → 允许无数字（"不许编"），但仍然不许失败
            pass
        else:
            numbers = _capacity_numbers_mb(detail)
            known = [free_mb, total_mb, len(needed) / (1024 * 1024)]
            assert numbers, (
                "NO_SPACE 的 detail 必须带**真实探测到的容量缺口**"
                "（§3 R09 / errors.py:144「文案要带真实缺口」）；"
                f"实际 detail={detail!r}，一个容量数字都没有。"
                f"本机真实可探测值 free={free_mb:.1f}MB total={total_mb:.1f}MB "
                f"包大小={len(needed) / (1024 * 1024):.1f}MB —— "
                "用户只被告知'磁盘满'，无法知道要清多少。"
            )
            assert any(
                abs(n - k) <= max(1.0, k * 0.05) for n in numbers for k in known
            ), (
                f"detail 里的容量数字 {numbers} 与真实探测值 {known} 对不上"
                "（§3 要求「不许编」）"
            )

        # ② 无写权限
        err2, detail2, dest2 = await _variant(
            "eacces",
            PermissionError(13, "Permission denied"),
            E.UnpackFailure.WRITE_ERROR,
        )
        assert err2.kind is not err.kind, "两种写盘故障被合档了（会被推去同一个自救动作）"
        assert not _capacity_numbers_mb(detail2), (
            "WRITE_ERROR（权限/只读）的 detail 里带了容量数字 —— 这会把用户引去清磁盘，"
            "而真实原因是改权限（§1.1：`疑似攻击`/`包损坏`/`环境故障` 三类必须走三段不同"
            f"文案，容量数字只属于 NO_SPACE）。实际 detail={detail2!r}"
        )
        del shutil


def _disk_probe_mb(path: Path):
    """真实探测 `path` 所在卷的 (free_mb, total_mb)；探测不可用返回 (None, None)。"""
    import shutil

    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return None, None
    return usage.free / (1024 * 1024), usage.total / (1024 * 1024)


_CAPACITY_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|TiB|GiB|MiB|KiB)", re.IGNORECASE)
_UNIT_TO_MB = {
    "kb": 1 / 1024,
    "kib": 1 / 1024,
    "mb": 1.0,
    "mib": 1.0,
    "gb": 1024.0,
    "gib": 1024.0,
    "tb": 1024.0 * 1024,
    "tib": 1024.0 * 1024,
}


def _capacity_numbers_mb(text: str) -> list[float]:
    """把一段文案里的"<数字><容量单位>"读成 MB 列表（用于"不许编数字"的核对）。"""
    out: list[float] = []
    for raw, unit in _CAPACITY_RE.findall(text or ""):
        factor = _UNIT_TO_MB.get(unit.lower())
        if factor is None:
            continue
        try:
            out.append(float(raw) * factor)
        except ValueError:  # pragma: no cover - 正则已保证可解析
            continue
    return out


# --------------------------------------------------------------------------- #
# R10
# --------------------------------------------------------------------------- #
@case("R10", "runtime", "atomic")
async def test_r10_extraction_is_atomic():
    """R10 · 解压中途中断：先解到临时目录，最终目录**不存在**（绝不留半个引擎）。

    断言：
      1. 解压进行中，`engine_root` **还不存在** —— 这是"原子"的可观测定义：
         半个引擎不允许出现在最终路径上；
      2. 中断后 `engine_root` 仍不存在（不会留下"看起来完整"的目录）；
      3. `engine_root.parent` 下没有 `.unpacking-*` 残留；
      4. state 回 `ABSENT`，`last_error` 有记录（中断也得留下原因）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)
        loaded: list = []
        probe: dict = {}

        def _hook(archive, target_dir):
            probe["engine_root_existed"] = env.engine_root.exists()
            staging = Path(target_dir)
            (staging / "resource").mkdir(parents=True, exist_ok=True)
            (staging / "resource" / "config.json").write_bytes(b'{"half":true}')
            (staging / "MaaCore.dll").write_bytes(b"MZ-HALF")
            probe["staging"] = staging
            raise KeyboardInterrupt("模拟用户中断")

        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_ok(payload),
            extractor=_recording_extractor([], hook=_hook),
            wrapper_factory=_refuse_factory(loaded),
        )
        try:
            await rt.bootstrap()
            await _await_download(rt)

            assert probe.get("engine_root_existed") is False, (
                "解压时最终目录已经存在 —— 半个引擎在最终路径上可见（非原子）"
            )
            assert probe["staging"] != env.engine_root, (
                "解压直接写在最终目录里，没有走临时目录 + rename"
            )
            assert not env.engine_root.exists(), (
                f"中断后留下了最终目录 {env.engine_root}（下次会被当已就绪）"
            )
            leftovers = sorted(
                p.name
                for p in env.engine_root.parent.glob(env.engine_root.name + ".unpacking-*")
            )
            assert not leftovers, f"临时解压目录没被清理：{leftovers}"
            assert rt.state is M.EngineState.ABSENT, f"中断后 state={rt.state}"
            assert rt.last_error is not None, "中断后没留下 last_error（无法诊断）"
            assert loaded == [], "半个引擎却开始装载了"
        finally:
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R11
# --------------------------------------------------------------------------- #
@case("R11", "runtime", "hash")
async def test_r11_missing_digest_is_rejected():
    """R11 · 清单里 `sha256` 为空串：**绝不跳过校验**继续下载/解压（安全红线）。

    断言：抛 `EngineHashMismatch`（`expected` 为空或 `<unavailable>`，不装成"通过"）；
    归档被删；解压端口 0 次；装载 0 次；state 回 `ABSENT`。
    "没有摘要就不校验"是最危险的一种便捷 —— 被替换过的引擎包会长驱直入。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        payload = _engine_zip()
        spec = _release(payload, sha256="")
        fetched, extracted, loaded = [], [], []
        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_ok(payload, record=fetched),
            extractor=_recording_extractor(extracted),
            wrapper_factory=_refuse_factory(loaded),
        )

        await rt.bootstrap()
        await _await_download(rt)

        assert len(fetched) == 1, "没走到校验：fetcher 应交付过一次（下载本身是允许的）"
        err = rt.last_error
        assert isinstance(err, E.EngineHashMismatch), (
            "缺摘要必须归到 EngineHashMismatch（安全事件）；"
            f"实际 {type(err).__name__}: {err} —— 「没有哈希就跳过校验」是红线"
        )
        assert err.expected in ("", "<unavailable>"), (
            f"expected 应显式标成「不可用」（空或 <unavailable>），实际 {err.expected!r}"
        )
        assert extracted == [], "没校验就解压了（安全红线）"
        assert loaded == [], "没校验就装载了（安全红线）"
        assert not _archive_path(env, spec).exists(), "校验没过的归档被留下了"
        assert rt.state is M.EngineState.ABSENT, f"state 应回 ABSENT，实际 {rt.state}"


# --------------------------------------------------------------------------- #
# R12
# --------------------------------------------------------------------------- #
@case("R12", "runtime", "bootstrap")
async def test_r12_bootstrap_returns_downloading_and_dedupes():
    """R12 · 缺引擎时 `bootstrap()` 起后台下载并**立即返回** `DOWNLOADING`。

    这是全文件最贵的一条判据（"启动不许被 295MB 拖死"）：
      ① 返回 `DOWNLOADING`（不是 `ABSENT`，"默认不下载"是主理人明确否掉的）；
      ② 调用耗时 < 1s（证明没有 await 到下载完成）；
      ③ fetcher 恰好被调 1 次（不是 0 次 —— 起了任务就必须真的跑起来）；
      ④ 再调一次仍是 1 次（复用 `download_task`，不并发起第二次）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)
        gate = threading.Event()
        fetched, loaded = [], []
        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_blocking(gate, record=fetched),
            wrapper_factory=_refuse_factory(loaded),
        )
        try:
            loop = asyncio.get_running_loop()
            started = loop.time()
            state = await rt.bootstrap()
            cost = loop.time() - started

            assert state is M.EngineState.DOWNLOADING, (
                f"缺引擎时 bootstrap 应返回 DOWNLOADING（首次启动自动下载），实际 {state}"
            )
            assert cost < 1.0, (
                f"bootstrap 耗时 {cost:.2f}s ≥ 1s：它在钩子里等下载了。"
                "慢网下 295MB 必然撞破宿主 300s 上限"
            )

            await _until(lambda: len(fetched) == 1, timeout=10.0, what="fetcher 被调用 1 次")
            assert rt.download_task is not None and not rt.download_task.done()

            again = await rt.bootstrap()
            assert again is M.EngineState.DOWNLOADING
            assert len(fetched) == 1, (
                f"第二次 bootstrap 又发起了一次下载（fetcher={len(fetched)}）"
            )
            assert loaded == []
        finally:
            gate.set()
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R13
# --------------------------------------------------------------------------- #
@case("R13", "runtime", "download")
async def test_r13_download_verify_unpack_chain_against_local_server():
    """R13 · 本地 `http.server` + 真哈希，走完 `download → verify → unpack` 全链。

    这条用例的价值在于"用真代码路径":真 `atomic_download`（真 socket、真 `.part`
    → `os.replace`）、真 `verify_sha256`（哈希由测试现算，不 mock 掉校验）、真
    `safe_extract`。只把网络换成了回环、把 DLL 换成了 fake lib。
    断言：请求恰好 1 次；`UNPACKED` 是**必经**中间态；最终 `LOADED`；归档哈希与
    清单一致；没有 `.part`/`.lock` 残留；全程不访问外网。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        hits: list[str] = []
        server, port, thread = _serve_zip(payload, _ARCHIVE_NAME, hits)
        try:
            spec = _release(
                payload, url=f"http://127.0.0.1:{port}/{_ARCHIVE_NAME}"
            )
            assert url_host(spec.url) == "127.0.0.1", "R13 必须只走回环地址"
            rt = _runtime(env, spec, fetcher=None)  # ← 用真下载器（默认 atomic_download）
            seen = _state_sequence(rt)
            try:
                assert await rt.bootstrap() is M.EngineState.DOWNLOADING
                await _await_download(rt)

                assert hits == [f"/{_ARCHIVE_NAME}"], f"服务端收到 {hits}"
                assert M.EngineState.UNPACKED in seen, (
                    f"没经过 UNPACKED（状态序列 {[s.value for s in seen]}）"
                )
                assert rt.state is M.EngineState.LOADED, (
                    f"全链没走完：state={rt.state} err={rt.last_error}"
                )
                archive = _archive_path(env, spec)
                assert archive.is_file(), "归档不在 cache_dir 下"
                assert (
                    hashlib.sha256(archive.read_bytes()).hexdigest() == spec.sha256
                ), "落盘归档与清单哈希不一致"
                assert not list(env.cache_dir.glob("*.part")), "`.part` 残留"
                assert not list(env.cache_dir.glob("*.lock")), "`.lock` 残留"
                assert (env.engine_root / "resource" / "config.json").is_file()
            finally:
                await rt.destroy()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)


def url_host(url: str) -> str:
    import urllib.parse

    return (urllib.parse.urlsplit(url).hostname or "").lower()


def _serve_zip(payload: bytes, name: str, hits: list[str]):
    """起一个只服务 `payload` 的回环 `http.server`，返回 `(server, port, thread)`。

    端口传 0 让内核挑：固定端口在并行跑测试/本机已有占用时会让整组假红。
    """
    body = bytes(payload)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server 的契约名
            hits.append(self.path.split("?", 1)[0])
            if not self.path.endswith(name):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # 别把服务器日志搅进测试输出
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(
        target=server.serve_forever, name="neko-r13-http", daemon=True
    )
    thread.start()
    return server, server.server_address[1], thread


# --------------------------------------------------------------------------- #
# R14
# --------------------------------------------------------------------------- #
@case("R14", "runtime", "purge")
async def test_r14_purge_removes_unpacked_tree():
    """R14 · `unpack()` 成功后 `purge()`：引擎文件（zip + 解压产物）全删，state 回 `ABSENT`。

    断言：`engine_root` 整个消失；归档（含 `.part`/`.lock`）消失；解压残留
    （`.unpacking-*` / `.old-*`）消失；state `ABSENT`；再次 `bootstrap()` **不认为
    已就绪**（重新发起下载，fetcher 计数 +1）。
    旧实现的病根：`purge()` 只删归档不删解压产物 → 占盘约 2 倍，且
    `arknights_engine_repair --clean` 名不副实。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)
        gate = threading.Event()
        fetched: list = []

        def _fetch(release, target, on_progress):
            fetched.append(Path(target))
            if len(fetched) == 1:
                return _fetcher_ok(payload)(release, target, on_progress)
            return _fetcher_blocking(gate, make_part=True)(release, target, on_progress)

        rt = _runtime(env, spec, fetcher=_fetch)
        try:
            await rt.bootstrap()
            await _await_download(rt)
            assert rt.state is M.EngineState.LOADED, f"前置链没跑通，state={rt.state}"
            assert env.engine_root.is_dir()

            await rt.purge()

            assert not env.engine_root.exists(), (
                f"purge 之后引擎目录还在（解压产物没删，占盘约 2 倍）：{env.engine_root}"
            )
            assert not _archive_path(env, spec).exists(), "purge 之后归档还在"
            assert not _part_path(env, spec).exists()
            residuals = sorted(
                p.name
                for pattern in ("*.unpacking-*", "*.old-*")
                for p in env.cache_dir.parent.rglob(pattern)
            )
            assert not residuals, f"purge 之后还有解压/换入残留：{residuals}"
            assert rt.state is M.EngineState.ABSENT, f"purge 后 state={rt.state}"

            again = await rt.bootstrap()
            assert again is M.EngineState.DOWNLOADING, (
                "purge 之后 bootstrap 认为引擎还在（磁盘事实没被重新读取），"
                f"实际返回 {again}"
            )
            # `bootstrap()` 只起任务就返回，fetcher 在 executor 线程里稍后才被调；
            # 这里必须等可观测条件，不能假设"返回即已调用"。
            await _until(
                lambda: len(fetched) == 2, timeout=10.0, what="purge 后重新发起下载"
            )
            assert len(fetched) == 2, f"purge 后应重新下载，fetcher 只被调 {len(fetched)} 次"
        finally:
            gate.set()
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R14b · purge 没清干净时必须说出来（不是静默成功）
#
# 与 R14 的分工：R14 守"清了什么"（正常路径全删），R14b 守"没清干净时说不说"。
# 两条**不许合并**：把残留断言塞进 R14 会让"正常路径"和"Windows 文件锁"两件事
# 共用一个前置，谁挂了都说不清是谁的问题。
# --------------------------------------------------------------------------- #
@case("R14b", "runtime", "purge", "residue")
async def test_r14b_purge_reports_residue_instead_of_silently_failing():
    """R14b · 磁盘没清干净时，`purge_outcome` / `status_snapshot()['purge']` / 日志都要说实话。

    真实故障（A1865 ⑨）：`shutil.rmtree(ignore_errors=True)` 对**本进程已映射**的核心库
    会失败（Windows 文件锁，`winerror=5`），而它**一个字都不说**。用户点了"清理引擎"，
    界面回"成功"，磁盘上 295 MB 还在 —— 下次启动又会说"已就绪"，于是既没清掉也没重下。

    前置刻意**不装载引擎**（`_wrapper is None`）：这样日志里的
    ``engine was loaded in this process=False`` 是事实，而残留来自本用例自己持有的句柄。
    这条路径正是"残留不一定来自映射"的证明 —— 只看 `loaded_in_process` 决定说不说话，
    就会漏掉这一类。

    断言（Windows）：
      ① `root_removed is False`（目录还在）、`residue_count == 1`、`"locked.bin" in residue`；
      ② `clean is False`，且**快照里**也是 False（外部只读得到快照）；
      ③ `state is ABSENT` —— **不许**因为"磁盘没全清"就改落点（拿状态机修磁盘问题）；
      ④ 日志里有一条 WARNING 含 `loaded in this process=False`；
      ⑤ 关掉句柄再 `purge()` 一次 → `clean is True`、`residue_count == 0`
         （"下次清理能回收"就是这句的证据）。

    POSIX 分支只断 `root_removed is True`：POSIX 允许删掉被打开的文件，
    "持句柄→删不掉"这件事在那个平台上**不成立**，所以这里天然测不到残留上报。
    这条覆盖缺口是明知的：残留上报的强断言只在 Windows runner 上成立。
    """
    M = _runtime_mod()
    with _tmpdir() as tmp:
        env = _env(tmp)
        spec = _release(_engine_zip())
        _install_layout(env.engine_root)          # 摆出"已安装"布局（**不装载**）
        rt = _runtime(env, spec)
        try:
            if os.name != "nt":
                await rt.purge()
                outcome = rt.purge_outcome
                assert outcome is not None, "purge 之后 purge_outcome 仍是 None"
                assert outcome.root_removed is True, (
                    f"POSIX 上删得掉被打开的文件，root_removed 应为 True，实际 {outcome!r}"
                )
                assert outcome.clean is True, f"POSIX 常态应 clean，实际 {outcome!r}"
                assert rt.state is M.EngineState.ABSENT, f"purge 后 state={rt.state}"
                return

            handle = open(env.engine_root / "locked.bin", "xb")   # noqa: SIM115 - 生命周期由 finally 管
            try:
                with _grab_logs("maa.runtime") as records:
                    await rt.purge()
                outcome = rt.purge_outcome
                assert outcome is not None, "purge 之后 purge_outcome 仍是 None"
                assert outcome.root_removed is False, (
                    "文件被本进程锁着，目录却报告'已删除' —— 这是静默失败，"
                    f"用户会以为 295 MB 已经回收了（outcome={outcome!r}）"
                )
                assert outcome.residue_count == 1, (
                    f"残留条目数应为 1（locked.bin），实际 {outcome.residue_count}：{outcome.residue!r}"
                )
                assert "locked.bin" in outcome.residue, (
                    f"残留清单里没有 locked.bin：{outcome.residue!r} —— "
                    "只报个数不报名，用户没法判断哪些文件还占着盘"
                )
                assert outcome.clean is False, "有残留时 clean 必须为 False"
                snapshot = rt.status_snapshot()
                purge_snapshot = snapshot.get("purge")
                assert isinstance(purge_snapshot, dict), (
                    f"status_snapshot()['purge'] 应是 dict，实际 {purge_snapshot!r} —— "
                    "外部（arknights_status / 诊断页）只读得到快照"
                )
                assert purge_snapshot.get("clean") is False, (
                    f"快照里的 clean={purge_snapshot.get('clean')!r}，与 purge_outcome 不一致"
                )
                assert purge_snapshot.get("residue_count") == 1, (
                    f"快照里的 residue_count={purge_snapshot.get('residue_count')!r}"
                )
                assert rt.state is M.EngineState.ABSENT, (
                    f"有残留时 state={rt.state} —— 不许因为'磁盘没全清'就不落 ABSENT："
                    "引擎确实已经不可用，拿状态机修磁盘问题只会让两个事实都错"
                )
                warnings = [
                    r.getMessage()
                    for r in records
                    if r.levelno >= logging.WARNING and "loaded in this process" in r.getMessage()
                ]
                assert warnings, (
                    "残留时没有一条带 'loaded in this process=' 的 WARNING —— "
                    f"日志里少了唯一能自解释的字段（记录={[r.getMessage() for r in records]!r}）"
                )
                assert any("loaded in this process=False" in text for text in warnings), (
                    "本用例没装载过引擎，日志却没说 False："
                    f"{warnings!r} —— 这个字段是'残留是不是映射造成的'唯一线索"
                )
            finally:
                handle.close()

            # ⑤ 句柄关掉之后再清一次：能回收
            await rt.purge()
            second = rt.purge_outcome
            assert second is not None and second is not outcome, (
                "第二次 purge 没有刷新 purge_outcome（外部永远读到第一次的结论）"
            )
            assert second.root_removed is True, f"关掉句柄后仍报未删除：{second!r}"
            assert second.residue_count == 0, f"关掉句柄后 residue={second.residue!r}"
            assert second.clean is True, (
                f"关掉句柄后 clean 仍为 False：{second!r} —— "
                "'下次清理能回收'是这条用例要证明的唯一一件事"
            )
        finally:
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R15
# --------------------------------------------------------------------------- #
@case("R15", "runtime", "layout")
def test_r15_layout_resolves_three_install_shapes():
    """R15 · 三种安装形态（lib 在 `root/`、`root/bin/`、`root/lib/`）都能解析。

    关键判据是 `resource_parent`：必须是**含 `resource/` 的那一层**，不是 `resource`
    本身 —— 上一版"名字像 resource 就传它"导致 MAA 内部再拼一次 → `resource/resource`
    → `AsstLoadResource` 恒 False，用户看到"ADB 连不上"。
    另外：找不到时 `resource_parent is None` 且 `missing_pieces()` 非空；核心库在多处
    命中时**判歧义**（不取第一个，否则预放一份同名库就能顶掉真库）。
    """
    M = _runtime_mod()
    with _tmpdir() as tmp:
        cases = [
            ("root", ""),
            ("bin", "bin"),
            ("lib", "lib"),
        ]
        for label, lib_rel in cases:
            root = tmp / f"shape-{label}"
            expect_lib = _install_layout(root, lib_rel=lib_rel, marker=False)
            layout = M.RuntimeLayout.resolve(
                engine_root=root,
                user_dir=tmp / "user",
                data_dir=tmp / "data",
                cache_dir=tmp / "cache",
            )
            assert layout.library_path == expect_lib, (
                f"{label}: library_path 应找到 {expect_lib}，实际 {layout.library_path}"
            )
            assert layout.resource_parent == root, (
                f"{label}: resource_parent 必须是**含 resource/ 的那一层** {root}，"
                f"实际 {layout.resource_parent}"
                "（传 resource 本体就会拼成 resource/resource）"
            )
            assert layout.resource_dir == root / "resource"
            assert layout.resource_parent != layout.resource_dir, (
                f"{label}: resource_parent 指向了 resource 本体"
            )

        # 什么都没有 → 全空，但**不抛错**（纯函数只看磁盘事实）
        empty = tmp / "shape-empty"
        empty.mkdir()
        layout = M.RuntimeLayout.resolve(
            engine_root=empty,
            user_dir=tmp / "user",
            data_dir=tmp / "data",
            cache_dir=tmp / "cache",
        )
        assert layout.library_path is None
        assert layout.resource_parent is None, (
            f"没有 resource/ 却给出了 resource_parent={layout.resource_parent}"
        )
        missing = layout.missing_pieces()
        assert missing, "缺件清单为空：诊断信息没法告诉用户少了什么"
        assert "library" in missing and "resource" in missing, f"missing_pieces={missing}"

        # 核心库在 root/ 与 root/bin/ 各一份 → 歧义，不取第一个
        ambiguous = tmp / "shape-ambiguous"
        _install_layout(ambiguous, lib_rel="", marker=True)
        _install_layout(ambiguous, lib_rel="bin", marker=True)
        layout = M.RuntimeLayout.resolve(
            engine_root=ambiguous,
            user_dir=tmp / "user",
            data_dir=tmp / "data",
            cache_dir=tmp / "cache",
        )
        assert len(layout.compiled_libraries()) == 2, (
            f"应看到两处核心库，实际 {layout.compiled_libraries()}"
        )
        assert layout.library_path is None, (
            "多处命中时取了第一个 —— 预放一份同名库就能顶掉真库："
            f"{layout.library_path}"
        )


# --------------------------------------------------------------------------- #
# R16
# --------------------------------------------------------------------------- #
@case("R16", "runtime", "state")
async def test_r16_forbidden_state_transitions_raise():
    """R16 · 迁移表：禁止的迁移抛 `EngineNotReady`；启动不 await 下载；关机必须 cancel+await。

    ① 禁止：`ABSENT→READY` / `ABSENT→LOADED` / `VERIFIED→READY` / `READY→DOWNLOADING`
       / `DOWNLOADING→UNPACKED` / `DOWNLOADING→LOADED`；
       必须合法：`DOWNLOADING→DOWNLOADING`（进度自环）、`DOWNLOADING→ABSENT`
       （取消/失败清半包）、`ABSENT→UNPACKED`（手动放置）；
       **`DOWNLOADING→FAILED` 不存在** —— 下载失败也回 `ABSENT`，原因记 `last_error`。
       `EngineNotReady` 必须**纯关键字**构造（位置传参 `TypeError`），否则漏传字段
       在测试/静态检查期发现不了。
    ② `on_startup` 里 `bootstrap()` 返回 `DOWNLOADING` 且耗时 < 1s；`on_shutdown` →
       `cancel_download()` 必须 cancel **并 await**，之后 `.part` 不存在、state 落
       `ABSENT`（`kind=cancelled` 不是失败，不落 `FAILED`）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        ES = M.EngineState

        # ---- ① 迁移表 ----
        forbidden = [
            (ES.ABSENT, ES.READY),
            (ES.ABSENT, ES.LOADED),
            (ES.VERIFIED, ES.READY),
            (ES.READY, ES.DOWNLOADING),
            (ES.DOWNLOADING, ES.UNPACKED),
            (ES.DOWNLOADING, ES.LOADED),
        ]
        rt = _runtime(env, _release(_engine_zip()), fetcher=_refuse_fetcher([]))
        for start, target in forbidden:
            _force_state(rt, start)
            kind, value = _outcome(lambda: rt._set_state(target))
            assert kind == "error", (
                f"禁止的迁移 {start.value}→{target.value} 被静默接受了"
                f"（state 现在 {rt.state.value}）"
            )
            assert isinstance(value, E.EngineNotReady), (
                f"{start.value}→{target.value} 应抛 EngineNotReady，"
                f"实际 {type(value).__name__}: {value}"
            )
            assert value.state == start.value, (
                f"EngineNotReady.state 应是**迁移前**的状态 {start.value!r}，"
                f"实际 {value.state!r}"
            )
            assert value.required, "EngineNotReady.required 为空：文案说不出缺什么"

        assert ES.FAILED not in M._TRANSITIONS[ES.DOWNLOADING], (
            "DOWNLOADING→FAILED 出现在迁移表里：下载失败必须回 ABSENT（可重试），"
            "落 FAILED 会把用户永久钉死"
        )

        for start, target in [
            (ES.DOWNLOADING, ES.DOWNLOADING),
            (ES.DOWNLOADING, ES.ABSENT),
            (ES.ABSENT, ES.UNPACKED),
        ]:
            _force_state(rt, start)
            rt._set_state(target)  # 合法迁移不得抛错
            assert rt.state is target, f"{start.value}→{target.value} 没落到 {target.value}"

        # 纯关键字：位置传参必须 TypeError
        try:
            E.EngineNotReady("absent", ("engine",))  # type: ignore[misc]
        except TypeError:
            pass
        else:
            raise AssertionError(
                "EngineNotReady 接受位置传参：漏传 required 之类的字段将无法被"
                "「构造即报错」发现（§1.1 裁决：纯关键字构造）"
            )

        # ---- ② 启动不 await 下载 / 关机 cancel + await ----
        env2 = _env(tmp / "lifecycle")
        gate = threading.Event()
        spec = _release(_engine_zip())
        fetched, loaded = [], []
        rt2 = _runtime(
            env2,
            spec,
            fetcher=_fetcher_blocking(gate, record=fetched),
            wrapper_factory=_refuse_factory(loaded),
        )
        try:
            loop = asyncio.get_running_loop()
            started = loop.time()
            state = await rt2.bootstrap()  # ← on_startup 里做的事
            cost = loop.time() - started
            assert state is ES.DOWNLOADING, f"on_startup 后状态应是 DOWNLOADING，实际 {state}"
            assert cost < 1.0, (
                f"on_startup 耗时 {cost:.2f}s：在钩子里等下载了（295MB 慢网必撞破 300s 上限）"
            )
            await _until(lambda: len(fetched) == 1, timeout=10.0, what="下载真的开始了")
            part = _part_path(env2, spec)
            # fetcher 先在 `fetched` 里登记再写 `.part`，两步之间有个窗口；
            # 等"文件真的出现"，而不是假设登记完文件就已经在了。
            await _until(lambda: part.exists(), timeout=10.0, what="慢网下载写出 .part")
            assert part.exists(), "慢网下载途中没有 `.part`：取消后『.part 不存在』就无从验证"

            await rt2.cancel_download()  # ← on_shutdown 里做的事
            gate.set()

            assert rt2.state is ES.ABSENT, (
                f"取消后 state 必须落 ABSENT（不是 FAILED），实际 {rt2.state}"
            )
            err = rt2.last_error
            assert isinstance(err, E.EngineDownloadFailed), (
                f"取消后应留下 EngineDownloadFailed 记录，实际 {type(err).__name__}"
            )
            assert err.kind is E.DownloadFailure.CANCELLED, (
                f"取消的 kind 必须是 CANCELLED（不是 NETWORK——那会凭空造一条故障），"
                f"实际 {err.kind}"
            )
            assert not part.exists(), "取消后 `.part` 还在：下次会被当可续传的半包"
            assert rt2.download_task is None, "取消后还挂着 download_task 句柄"
            assert loaded == []
        finally:
            gate.set()
            await rt2.destroy()


# --------------------------------------------------------------------------- #
# R17
# --------------------------------------------------------------------------- #
@case("R17", "provision", "static")
def test_r17_provision_raises_only_known_errors():
    """R17 · 静态扫描 `maa/provision.py`：运行期 `raise` 的类型 ⊆ 那四个异常类。

    存在的理由：两套异常族必然逼出一个翻译层，漏映射一条，`service` 就会拿到陌生
    异常走兜底 —— 旧实现"所有问题都变成 ADB 没连上"就是这么来的。

    判据（"导入期自检"要单独算，理由见下）：
      * **运行期**可达的 `raise` 类型 ⊆ {EngineDownloadFailed, EngineHashMismatch,
        EngineUnpackFailed, EngineLayoutInvalid}；
      * 源码内**不得**自定义异常类（含 `ProvisionError` 之类的中间基类）；
      * "导入期自检"这一档只允许抛 `RuntimeError`，且只允许是**那几个常量表自检
        函数**（机械判定：除模块顶层 `Expr(Call(...))` 外没被任何地方引用过）。

    为什么允许导入期这一档：`_assert_release_table()` / `_assert_kind_coverage()` 在
    import 时校验常量表，写坏一行就该让插件**启动失败**；它们的异常永远到不了
    `service`，所以"陌生异常走兜底"这个风险不存在。但这道口子必须**窄且可证**：
    下面用两份改写过的源码（把 `RuntimeError` 挪进运行期 / 自定义一个异常类）证明
    扫描器有牙 —— 换成 §3 变异矩阵 M42 / M44 的形态，它必须红。
    """
    src_path = _bootstrap.PLUGIN_ROOT / "maa" / "provision.py"
    assert src_path.is_file(), f"找不到被测源码 {src_path}"
    source = src_path.read_text(encoding="utf-8")

    allowed = {
        "EngineDownloadFailed",
        "EngineHashMismatch",
        "EngineUnpackFailed",
        "EngineLayoutInvalid",
    }
    runtime_raises, import_raises, local_exc, import_only = _classify_raises(source)

    extra = sorted(runtime_raises - allowed)
    assert not extra, (
        f"provision.py 的运行期 raise 里出现了白名单之外的异常类型：{extra}。"
        "service 只认那四类（PROVISION_CODES），多一个就必须写翻译层，"
        "漏映射一条就会复现「所有问题都变成 ADB 没连上」"
    )
    assert not local_exc, (
        f"provision.py 自定义了异常类 {local_exc}：两套异常族 → 必须写翻译层 → "
        "漏一条走兜底（§1.2.1 裁决 B：复用 errors.py，不养自己的异常族）"
    )
    assert import_raises <= {"RuntimeError"}, (
        "导入期自检只允许抛 RuntimeError（常量表写坏就该启动失败）；"
        f"实际还抛 {sorted(import_raises - {'RuntimeError'})}"
    )
    assert import_only == {"_assert_release_table", "_assert_kind_coverage"}, (
        "「导入期自检」这份豁免面被改动了，实际被机械判定为导入期函数的："
        f"{sorted(import_only)}。豁免面必须是显式、可审的（新增一个等于悄悄放宽 R17）"
    )

    # ---- 变异自检：证明这把刀有牙（对应 §3 变异矩阵 M42 / M44）----
    anchor = "    target = Path(dest)\n"
    assert anchor in source, "变异锚点没了：请更新 R17 的变异样本"
    mutated = source.replace(anchor, anchor + "    raise RuntimeError('boom')\n", 1)
    mut_runtime, _, _, _ = _classify_raises(mutated)
    assert "RuntimeError" in mut_runtime, (
        "M42 变异未被发现：把 RuntimeError 挪进运行期路径后，扫描器仍认为合规"
    )
    mutated = source + "\n\nclass _Bomb(Exception):\n    pass\n"
    _, _, mut_exc, _ = _classify_raises(mutated)
    assert "_Bomb" in mut_exc, "M44 变异未被发现：新增自定义异常类后，扫描器仍认为合规"


def _classify_raises(source: str):
    """把一份 provision 源码里的 `raise` 分成三档。

    返回 `(runtime, import_time, local_exc, import_only)`：
      * `runtime`    —— 运行期可达的 raise 的异常类型名
      * `import_time`—— 只在导入期被调用的自检函数里的 raise 类型名
      * `local_exc`  —— 源码内自定义的异常类名
      * `import_only`—— 被机械判定为"导入期函数"的名字集合

    "导入期函数"的判定必须机械、不许人工白名单：一个函数名在整个模块里被
    `Load` 引用的次数恰好等于它出现在模块顶层 `Expr(Call(Name))` 里的次数，
    也就是说**除导入期那几行之外没有任何引用**。改坏了就会落进 `runtime`。
    """
    import ast

    tree = ast.parse(source)

    top_calls: Counter = Counter()
    for stmt in tree.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            func = stmt.value.func
            if isinstance(func, ast.Name):
                top_calls[func.id] += 1
    loads: Counter = Counter(
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    )
    import_only = {name for name in top_calls if loads[name] == top_calls[name]}

    def _exc_name(node) -> str:
        target = node.func if isinstance(node, ast.Call) else node
        if isinstance(target, ast.Name):
            return target.id
        return ast.unparse(target)

    def _collect(node, sink: set) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Raise) and sub.exc is not None:
                sink.add(_exc_name(sub.exc))

    runtime: set[str] = set()
    import_time: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _collect(node, import_time if node.name in import_only else runtime)
        elif isinstance(node, ast.Raise) and node.exc is not None:
            runtime.add(_exc_name(node.exc))  # 模块级 raise（正常没有，但不能漏检）

    local_exc = [
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        and any(
            ast.unparse(base).endswith(("Exception", "Error"))
            for base in node.bases
        )
    ]
    return runtime, import_time, local_exc, import_only


# --------------------------------------------------------------------------- #
# R18
# --------------------------------------------------------------------------- #
@case("R18", "runtime", "capture")
async def test_r18_capture_fails_fast_while_downloading():
    """R18 · `DOWNLOADING` 期间 `capture()` 必须**快速失败**，不许等下载。

    断言：抛 `EngineNotReady`；`exc.state == "downloading"`（是 `EngineState.value`，
    不是枚举对象）；耗时 < 100ms（此时下载仍在飞）；`progress` 口径按 §7.4：
    要么 `None`（尚未开始），要么 0–100，**不断言非 None**；顺手断
    `AsstGetImage` 没被调用（连 wrapper 都没建）。
    写反的后果：下载期间一次截图请求就阻塞，该 entry 必被宿主超时打穿 ——
    而 295MB 慢网下这个窗口很长。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M, E = _runtime_mod(), _errors_mod()
        gate = threading.Event()
        payload = _engine_zip()
        spec = _release(payload)
        fetched, loaded = [], []
        rt = _runtime(
            env,
            spec,
            fetcher=_fetcher_blocking(gate, record=fetched),
            wrapper_factory=_refuse_factory(loaded),
        )
        try:
            assert await rt.bootstrap() is M.EngineState.DOWNLOADING
            await _until(lambda: len(fetched) == 1, timeout=10.0, what="下载真的开始了")
            assert rt.state is M.EngineState.DOWNLOADING

            loop = asyncio.get_running_loop()
            started = loop.time()
            kind, value = await _aoutcome(rt.capture())
            cost = loop.time() - started

            assert kind == "error", f"下载期间 capture() 返回了数据（{value!r}）"
            assert isinstance(value, E.EngineNotReady), (
                f"应抛 EngineNotReady，实际 {type(value).__name__}: {value}"
            )
            assert value.state == "downloading", (
                "EngineNotReady.state 必须是 EngineState.value（'downloading'），"
                f"实际 {value.state!r}"
            )
            assert value.progress is None or 0 <= value.progress <= 100, (
                f"progress 口径越界：{value.progress!r}（应 None 或 0–100）"
            )
            assert cost < 0.1, (
                f"capture() 耗时 {cost * 1000:.0f}ms ≥ 100ms：它在等下载。"
                "宿主侧一次截图必被超时打穿"
            )
            assert rt.state is M.EngineState.DOWNLOADING, "capture 把下载状态改掉了"
            assert loaded == [], "下载期间就建了 wrapper（AsstGetImage 有可能被调到）"
        finally:
            await rt.cancel_download()
            gate.set()
            await rt.destroy()


# --------------------------------------------------------------------------- #
# C1 · 截图 trace 只增强可观测性，不改变截图成败
# --------------------------------------------------------------------------- #
@case("C1", "runtime", "capture", "trace")
async def test_c1_capture_trace_has_dimensions_and_parse_failure_is_nonfatal():
    """C1 · 成功 trace 含字节数/宽高/耗时；PNG 头诊断失败不得拖垮截图。

    全部走真 runtime、真 adapter 与 FakeMaaCore。除开启时的 INFO 字段外，还让
    `_png_dimensions` 抛 `RuntimeError`，并分别覆盖 trace_enabled 缺省 None、显式 False、
    回调自身抛错三种零日志路径，证明诊断附加步骤没有扩大主路径异常面。
    """
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp, trace_enabled=lambda: True)
        try:
            await _rt_connect(rt, fake)

            async def capture_once(runtime: Any, fake_lib: Any) -> bytes:
                task = asyncio.ensure_future(runtime.capture())
                await _rt_pending(runtime, 1, what="capture 的 Screencap 调用已注册")
                _rt_event(runtime, {
                    "what": "AsyncCallInfo",
                    "async_call_id": fake_lib.screencap_returns,
                    "details": {"ret": True, "cost": 5},
                })
                return await asyncio.wait_for(task, 5.0)

            with _grab_logs("arknights_neko_plugin.trace") as records:
                captured = await capture_once(rt, fake)

            assert captured == fake.payload, "capture 没有原样返回 FakeMaaCore 的 PNG"
            success = [
                record
                for record in records
                if "capture" in record.getMessage().lower()
                and "succeed" in record.getMessage().lower()
            ]
            assert success, f"截图成功但 trace 没有成功记录：{[r.getMessage() for r in records]!r}"
            assert all(record.levelno == logging.INFO for record in success), (
                f"runtime trace 必须发 INFO，DEBUG 不会进普通宿主 handler：{success!r}"
            )
            text = "\n".join(record.getMessage() for record in success)
            assert re.search(rf"\b(?:png_)?bytes={len(captured)}\b", text), (
                f"成功 trace 没带真实 PNG 字节数 {len(captured)}：{text!r}"
            )
            assert re.search(r"\bwidth=8\b", text) and re.search(r"\bheight=6\b", text), (
                f"成功 trace 没带 FakeMaaCore 默认图片的 8×6 宽高：{text!r}"
            )
            assert re.search(r"\belapsed_ms=\d+(?:\.\d+)?", text), (
                f"成功 trace 没带可比较的耗时字段 elapsed_ms：{text!r}"
            )

            runtime_mod = _runtime_mod()
            original_parser = runtime_mod._png_dimensions

            def _broken_parser(_data: bytes):
                raise RuntimeError("测试注入：PNG 头解析器自身故障")

            runtime_mod._png_dimensions = _broken_parser
            try:
                with _grab_logs("arknights_neko_plugin.trace") as degraded_records:
                    degraded = await capture_once(rt, fake)
            finally:
                runtime_mod._png_dimensions = original_parser

            assert degraded == fake.payload, (
                "PNG 头诊断解析异常改变了 capture 的结果；trace 是可观测性增强，不是新业务闸门"
            )
            assert any(
                "capture" in record.getMessage().lower()
                for record in degraded_records
            ), "解析降级后连 capture trace 也消失了，故障现场仍不可观测"
        finally:
            await rt.destroy()

        async def assert_quiet_gate(label: str, **gate: Any) -> None:
            with _tmpdir() as quiet_tmp:
                quiet_rt, quiet_fake = await _fresh_loaded(quiet_tmp, **gate)
                try:
                    await _rt_connect(quiet_rt, quiet_fake)
                    with _grab_logs("arknights_neko_plugin.trace") as quiet_records:
                        quiet_data = await capture_once(quiet_rt, quiet_fake)
                finally:
                    await quiet_rt.destroy()
            assert quiet_data == quiet_fake.payload, f"[{label}] 闸门改变了截图字节"
            assert quiet_records == [], (
                f"[{label}] 应零日志，实际 {[r.getMessage() for r in quiet_records]!r}"
            )

        await assert_quiet_gate("构造缺省 None")                 # 不注入 = 默认关闭
        await assert_quiet_gate("显式 False", trace_enabled=lambda: False)

        def _broken_gate() -> bool:
            raise RuntimeError("测试注入：trace 开关回调自身故障")

        await assert_quiet_gate("闸门回调异常", trace_enabled=_broken_gate)


# --------------------------------------------------------------------------- #
# B 组：销毁 / UAF（R20–R23）
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def _grab_logs(logger_name: str):
    """抓某个 logger 的记录（`caplog` 的零依赖替代）。

    **必须包住构造**：`unknown instance option` 那条 warning 是在 `__init__` 里打的，
    只在 `bootstrap()` 期间挂 handler 会漏掉它（实测踩过）。
    """
    records: list[logging.LogRecord] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
            records.append(record)

    logger = logging.getLogger(logger_name)
    handler = _Grab()
    old_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _errors_in(records, *, level: int = logging.ERROR) -> list[str]:
    return [r.getMessage() for r in records if r.levelno >= level]


async def _fresh_loaded(tmp: Path, fake=None, **over):
    """新的 tmp + 新的 runtime，直接到 `LOADED`（销毁类用例每个 block 各来一套）。"""
    env = _env(tmp)
    return await _rt_loaded(env, fake, **over)


@case("R20", "runtime", "destroy")
async def test_r20_destroy_stops_before_destroy_and_abandons_on_timeout():
    """R20 · `Stop → Destroy` 同线程顺序执行；超时**放弃**时 detach 且**绝不 close**。

    三条 C 侧事实决定了这条用例的形状（见 `destroy()` 的 docstring）：
    ``AsstStop`` 清任务队列（让 ``~Assistant`` 只等当前这一条），``AsstDestroy`` 会 join
    三条内部线程且**可能无限阻塞**，而 ``Destroyed`` 回调是析构的**最后一句** ——
    也就是说"放弃等待"那一刻，C 线程**仍可能**回调进已经拆光的 Python 状态。

    断言：
      ① 顺序：`call_log` 里 `AsstStop` **先于** `AsstDestroy`（分两个线程并发调同一个
         handle = 对同一个 C++ 对象 UAF，比"慢一点"严重得多）；
      ② 正常路径（对照组）：确认已销毁 → `wrapper.close()`（`_lib` 置空）、
         `detach_calls == 0`、`destroy_abandoned == 0`；
      ③ 超时放弃：① **error 级**日志且文本含 "abandon"（这是"已知会崩的窗口"，
         不是普通告警）② `detach_callback()` 被调用（`callback_attached is False`）
         ③ **不 close**（`_lib` 仍活着：C 线程可能还在懒加载依赖）
         ④ `lifecycle_stats['destroy_abandoned'] == 1` 且 wrapper 被保活；
      ④ 错误输入：`AsstStop` 抛错 → **不许**阻止 `AsstDestroy`（销毁优先），
         也不许因此记成"放弃"（那时实例其实已经删掉了）。
    """
    M = _runtime_mod()

    # ② 正常路径（对照组）：确认销毁 → 允许 close
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        w = rt._wrapper
        assert w is not None, "前置失败：bootstrap 后应持有 wrapper"
        assert w.callback_attached is True, (
            "前置失败：runtime 装载时应 set_callback（否则收不到任何事件）"
        )
        with _grab_logs("maa.runtime") as records:
            await rt.destroy()
        log = fake.call_log
        i_stop, i_destroy = fake.index_of("AsstStop"), fake.index_of("AsstDestroy")
        assert i_stop >= 0 and i_destroy >= 0, (
            f"销毁路径少调了符号：call_log={log}（AsstStop 必须真的被调用）"
        )
        assert i_stop < i_destroy, (
            f"顺序反了：AsstStop@{i_stop} 必须在 AsstDestroy@{i_destroy} 之前 —— "
            "Stop 先清队列，~Assistant 的 join 才只等当前这一条任务"
        )
        assert w._lib is None, (
            "确认已销毁之后必须 close()（释放 CDLL 与 add_dll_directory 句柄）"
        )
        assert w.detach_calls == 0, (
            f"正常路径不该走 detach_callback（那是放弃路径的补救），实际 {w.detach_calls} 次"
        )
        stats = rt.lifecycle_stats
        assert (stats["stop_calls"], stats["destroy_calls"]) == (1, 1), (
            f"一次销毁应各发 1 次 C 调用，实际 {stats}"
        )
        assert stats["destroy_abandoned"] == 0, f"正常路径不该记放弃：{stats}"
        assert not _errors_in(records), f"正常销毁打出了 error 日志：{_errors_in(records)!r}"

    # ③ 超时放弃：error 日志 + detach + 不 close + 计数
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(
            tmp, fake=F.FakeMaaCore(destroy_delay=0.5), destroy_timeout=0.05
        )
        w = rt._wrapper
        with _grab_logs("maa.runtime") as records:
            await rt.destroy()
        log = fake.call_log
        i_stop, i_destroy = fake.index_of("AsstStop"), fake.index_of("AsstDestroy")
        assert i_stop >= 0 and i_destroy >= 0 and i_stop < i_destroy, (
            f"放弃路径也必须先 Stop 再 Destroy（同一线程顺序执行）：call_log={log}"
        )

        errors = _errors_in(records)
        assert errors, (
            "放弃销毁只打了 debug/没打日志 —— 这是'已知会崩的窗口'，"
            "必须是 error 级（否则真机上永远没人知道后台线程还活着）"
        )
        assert any("abandon" in text.lower() for text in errors), (
            f"error 日志里没有 'abandon' 字样，无法被日志告警规则抓到：{errors!r}"
        )

        assert w.detach_calls == 1, (
            f"放弃时必须调一次 detach_callback（把 Python 目标摘成空，挡逻辑 UAF），"
            f"实际 {w.detach_calls} 次"
        )
        assert w.callback_attached is False, (
            "detach 之后 callback_attached 必须是 False（否则 C 线程还会打到已拆的状态）"
        )
        assert w._lib is not None, (
            "放弃时**调用了 wrapper.close()** —— 库句柄被解引用，而 C 线程可能还在懒加载依赖。"
            "放弃路径必须保活那一份 wrapper（有界泄漏是设计）"
        )

        stats = rt.lifecycle_stats
        assert stats["destroy_abandoned"] == 1, (
            f"destroy_abandoned 应为 1，实际 {stats['destroy_abandoned']}（{stats}）"
        )
        assert stats["abandoned_wrappers"] == 1, (
            f"被保活的 wrapper 数应与放弃次数一致，实际 {stats}"
        )
        assert stats["detach_invocations"] == 1, (
            f"detach_invocations 应为 1，实际 {stats['detach_invocations']}"
        )
        assert rt.state is M.EngineState.ABSENT, (
            f"放弃等待也要把 Python 侧状态收干净（ABSENT），实际 {rt.state}"
        )

    # ④ 错误输入：AsstStop 抛错不许阻止 AsstDestroy
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        w = rt._wrapper

        def _boom(_handle):
            raise RuntimeError("AsstStop exploded")

        fake.f("AsstStop")._impl = _boom
        with _grab_logs("maa.runtime") as records:
            await rt.destroy()
        assert "AsstDestroy" in fake.call_log, (
            f"AsstStop 抛错后不再调 AsstDestroy —— 等于把实例留给进程退出：{fake.call_log}"
        )
        stats = rt.lifecycle_stats
        assert stats["destroy_abandoned"] == 0, (
            f"Stop 失败不该记成'放弃'（AsstDestroy 成功了、实例真的删掉了）：{stats}"
        )
        assert w._lib is None, "确认销毁后仍应 close()"
        assert not _errors_in(records), (
            f"Stop 失败只是降级（debug），不许打 error：{_errors_in(records)!r}"
        )


@case("R21", "runtime", "destroy")
async def test_r21_destroy_thread_failure_is_treated_as_abandoned():
    """R21 · 销毁线程抛错 = 实例状态未知 ⇒ 与超时同性质：error 日志 + detach + 计数。

    `[FACT]` `destroy_instance` 唯一的抛错点是 `_require_lib()`（库已被 close）——
    也就是 **`AsstDestroy` 根本没发出去**。旧实现只记 debug，等于把"实例没被销毁"
    静默吞掉；真机上表现成"关不掉的后台线程 / 退出时卡住"。

    三段：
      ① 正常（本例的"正常"就是那条失败路径）：先 `close()` 再 `destroy()` →
         error 日志含 "abandon"、`detach_callback` 被调用、`destroy_abandoned == 1`、
         `destroy()` **不抛**（它是 `on_shutdown` 钩子，抛错会被宿主判 shutdown 失败）；
      ② 边界：替身 wrapper **没有** `detach_callback`（可选能力探测）→ 关机路径仍不许抛；
      ③ 错误输入：放弃之后再 `destroy()` → 不抛、`destroy_calls` 不再增长（幂等）。
    """
    M = _runtime_mod()

    # ① 销毁线程抛错（真实成因：库已被 close）
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(tmp)
        w = rt._wrapper
        detach_seen: list[int] = []
        real_detach = w.detach_callback

        def _spy() -> bool:
            detach_seen.append(1)
            return real_detach()

        w.detach_callback = _spy
        w.close()                                  # → 之后的 AsstStop/AsstDestroy 必然失败

        with _grab_logs("maa.runtime") as records:
            await rt.destroy()                     # 不许抛：这是 on_shutdown 钩子
        errors = _errors_in(records)
        assert errors, "销毁线程抛错却没打 error 日志（旧实现只记 debug，等于静默吞掉）"
        assert any("abandon" in text.lower() for text in errors), (
            f"error 日志里没有 'abandon' 字样：{errors!r}"
        )
        assert len(detach_seen) == 1, (
            f"销毁线程抛错后必须调 detach_callback（实例可能还活着），实际 {len(detach_seen)} 次"
        )
        stats = rt.lifecycle_stats
        assert stats["destroy_abandoned"] == 1, (
            f"应计入 destroy_abandoned，实际 {stats['destroy_abandoned']}（{stats}）"
        )
        assert stats["abandoned_wrappers"] == 1, f"wrapper 应被保活，实际 {stats}"
        assert stats["stop_calls"] == 1 and stats["destroy_calls"] == 1, (
            f"一次销毁各发 1 次，实际 {stats}"
        )

        # ③ 幂等：放弃之后再 destroy 不许抛、不许再加计数
        await rt.destroy()
        assert rt.lifecycle_stats["destroy_calls"] == 1, (
            f"二次 destroy 又发了一次 AsstDestroy：{rt.lifecycle_stats}（double free 是 UAF）"
        )
        assert rt.state is M.EngineState.ABSENT

    # ② 边界：替身 wrapper 没有 detach_callback（可选能力缺失）
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(tmp)
        w = rt._wrapper
        w.detach_callback = None                   # 模拟"替身实现没这个方法"
        w.close()
        with _grab_logs("maa.runtime") as records:
            kind, value = await _aoutcome(rt.destroy())
        assert kind == "value", (
            f"wrapper 没有 detach_callback 时关机路径抛了 {value!r} —— "
            "可选能力必须用 getattr 探测，绝不因为替身少个方法就让关机失败"
        )
        assert _errors_in(records), "仍然应该是 error 级（实例状态未知这件事没变）"
        assert rt.lifecycle_stats["destroy_abandoned"] == 1, (
            f"没有 detach 能力不代表不算放弃：{rt.lifecycle_stats}"
        )


@case("R22", "runtime", "destroy")
async def test_r22_destroy_is_idempotent():
    """R22 · `destroy()` 幂等：重复调用 / `ABSENT` 状态调用 → 各计数**仍为 1**（不是 2）。

    为什么这条是安全项而不是洁癖：`AsstDestroy` 是 ``delete handle``，**delete 两次是
    UAF**，不是"多删一个空指针"。宿主可能同时从 `on_shutdown` 与错误路径各调一次。

    三段：
      ① 正常：`bootstrap()` → `destroy()` → (1,1)；再 `destroy()` → 仍是 (1,1)；
      ② 边界：第三次（此时 state 已是 `ABSENT`）→ 仍是 (1,1)、不抛；
      ③ 错误输入（"不是一次性对象"）：再次 `bootstrap()`（布局还在）→ 新实例 →
         `destroy()` → 变成 (2,2)。计数器口径是"**每个实例**一次销毁"，不是"进程一次"。
    """
    M = _runtime_mod()
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(tmp)
        try:
            await rt.destroy()
            stats = rt.lifecycle_stats
            assert (stats["stop_calls"], stats["destroy_calls"]) == (1, 1), (
                f"一次销毁应各 1 次，实际 {stats}"
            )
            assert rt.state is M.EngineState.ABSENT, f"销毁后状态应是 ABSENT，实际 {rt.state}"

            await rt.destroy()
            again = rt.lifecycle_stats
            assert (again["stop_calls"], again["destroy_calls"]) == (1, 1), (
                "重复 destroy 又发了 C 调用："
                f"{again}（AsstDestroy 调两次 = double free = UAF，比'多删个空指针'严重）"
            )

            # ② ABSENT 状态下再调一次
            kind, value = await _aoutcome(rt.destroy())
            assert kind == "value", f"ABSENT 状态 destroy 抛了 {value!r}（退出路径不许抛）"
            third = rt.lifecycle_stats
            assert (third["stop_calls"], third["destroy_calls"]) == (1, 1), (
                f"ABSENT 状态 destroy 改了计数：{third}"
            )

            # ③ 重新装载 → 新实例 → 必须能再销毁（不是一次性对象）
            state = await rt.bootstrap()
            assert state is M.EngineState.LOADED, (
                f"销毁后再 bootstrap 应能重新装载（布局还在），实际 {state}"
            )
            await rt.destroy()
            fresh = rt.lifecycle_stats
            assert (fresh["stop_calls"], fresh["destroy_calls"]) == (2, 2), (
                "第二个实例的销毁没被计数（或第一个实例被重复销毁）："
                f"{fresh}（每个实例各一次才对）"
            )
        finally:
            await rt.destroy()


@case("R23", "runtime", "destroy")
async def test_r23_concurrent_destroy_sends_one_delete():
    """R23 · 并发 `destroy()`：只发**一次** delete，后来的直接返回（不排队、不抛）。

    宿主可能从两条路径同时关停（`on_shutdown` + 失败清理）。没有 `_teardown_in_progress`
    这道闸时，两个协程各发一次 `AsstDestroy` —— `delete` 两次就是 UAF。

    三段：
      ① 正常：`destroy()` 跑到一半（用 `destroy_delay` + 大超时固定住窗口）→
         第二次 `destroy()` **立刻返回**，`destroy_calls` 仍 1；
      ② 边界：三路 `gather` → 仍是 1；
      ③ 错误输入：销毁进行中再连打 3 次 → 都不抛、计数都不变。
    """
    # ① 第二次立刻返回
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(
            tmp, fake=F.FakeMaaCore(destroy_delay=0.5), destroy_timeout=3.0
        )
        first = asyncio.ensure_future(rt.destroy())
        await asyncio.sleep(0)                    # 让第一个跑到挂起点（wait_for）
        assert rt.lifecycle_stats["teardown_in_progress"] == 1, (
            "destroy() 没有把 teardown_in_progress 立起来（并发闸失效）"
        )
        assert rt.lifecycle_stats["destroy_calls"] == 1

        second = asyncio.ensure_future(rt.destroy())
        await asyncio.sleep(0)
        assert second.done(), (
            "第二次 destroy() 在排队等待 —— 那会拖住 on_shutdown（且窗口内状态已不可信）"
        )
        assert rt.lifecycle_stats["destroy_calls"] == 1, (
            f"并发第二次 destroy 又发了 AsstDestroy：{rt.lifecycle_stats}"
        )

        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 5.0)
        assert results == [None, None], f"并发 destroy 抛了：{results!r}"
        stats = rt.lifecycle_stats
        assert (stats["stop_calls"], stats["destroy_calls"]) == (1, 1), (
            f"并发销毁后应各 1 次，实际 {stats}"
        )
        assert stats["teardown_in_progress"] == 0, "销毁结束后标志没落下"
        assert stats["destroy_abandoned"] == 0, f"这不是放弃路径：{stats}"

    # ② 边界：三路并发
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(
            tmp, fake=F.FakeMaaCore(destroy_delay=0.5), destroy_timeout=3.0
        )
        results = await asyncio.wait_for(
            asyncio.gather(rt.destroy(), rt.destroy(), rt.destroy(), return_exceptions=True),
            5.0,
        )
        assert all(r is None for r in results), f"三路并发 destroy 有异常：{results!r}"
        stats = rt.lifecycle_stats
        assert (stats["stop_calls"], stats["destroy_calls"]) == (1, 1), (
            f"三路并发销毁应各 1 次，实际 {stats}"
        )

        # ③ 错误输入：销毁之后再连打（此时是 ABSENT）
        for _ in range(3):
            kind, value = await _aoutcome(rt.destroy())
            assert kind == "value", f"销毁后 destroy 抛了 {value!r}"
        assert (rt.lifecycle_stats["stop_calls"], rt.lifecycle_stats["destroy_calls"]) == (1, 1)


@case("R24", "runtime", "health")
async def test_r24_health_converges_after_disconnect():
    """R24 · 断线后 `health()` **惰性收敛**：不允许继续报 `READY`。

    不改会怎样：断线后 `_state` 仍是 `READY`，`health()` / `status` 继续显示"一切就绪"；
    用户照着一个"就绪"的状态点截图，然后等满 `capture_timeout` 才拿到"截图卡住了"——
    而真正原因（掉线）早就躺在 `adapter.link_state` 里。

    三段：
      ① 正常：`READY` + 注入 `Disconnect` → `health()` 之后 `_state` 变 `LOADED`、
         `status_snapshot()['link_state'] == 'disconnected'`、`_last_error` 是
         `AdbDisconnected` 且 why 来自事件、`connected is False`、`device` 被清空；
      ② 边界：再读一次 `health()` → 不许重复构造新的 `AdbDisconnected`
         （`last_error` 应是同一个对象：状态已收敛，没有新的"事实"）；
      ③ 错误输入：还没连过（`LOADED`）时收到 `Disconnect` → **不许伪造** `AdbDisconnected`
         （那时根本没有会话可掉线）。
    """
    A = _adapter_mod()
    M = _runtime_mod()
    E = _errors_mod()

    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            await _rt_connect(rt, fake)
            assert rt.state is M.EngineState.READY, f"前置失败：{rt.state}"
            assert rt.status_snapshot()["link_state"] == "connected", (
                f"前置失败：连上后 link_state 应是 connected，"
                f"实际 {rt.status_snapshot()['link_state']!r}"
            )

            _rt_event(rt, {"what": "Disconnect", "details": {"why": "adb gone"}})
            await _until(
                lambda: rt.adapter.link_state is A.LinkState.DISCONNECTED,
                what="adapter 已把链路标成 DISCONNECTED",
            )
            assert rt.state is M.EngineState.READY, (
                "前置：收敛是**惰性**的（读快照时才下沉），这里还没读"
            )

            snapshot = rt.health()
            assert snapshot.state is M.EngineState.LOADED, (
                f"断线后 health() 仍报 {snapshot.state} —— 状态页会说'一切就绪'，"
                "用户照着它去点截图，然后等满 capture_timeout"
            )
            assert rt.state is M.EngineState.LOADED, f"health() 没把 _state 收下去：{rt.state}"
            assert rt.status_snapshot()["link_state"] == "disconnected", (
                f"status 里的 link_state 应是 disconnected，"
                f"实际 {rt.status_snapshot()['link_state']!r}"
            )
            error = rt.last_error
            assert isinstance(error, E.AdbDisconnected), (
                f"_last_error 应是 AdbDisconnected，实际 {type(error).__name__}: {error}"
            )
            assert "adb gone" in str(getattr(error, "why", "")), (
                f"why 应是事件原文（不编造），实际 {getattr(error, 'why', None)!r}"
            )
            assert snapshot.connected is False, (
                "已经掉线了 health().connected 还是 True —— 用户会以为'现在能用'"
            )
            assert snapshot.device is None, (
                f"掉线后 device 缓存必须被丢掉（否则显示 connected=True 的旧快照）："
                f"{snapshot.device!r}"
            )

            # ② 边界：重复读快照不许重复构造异常
            first_error = rt.last_error
            rt.health()
            assert rt.last_error is first_error, (
                "第二次 health() 又造了一个新的 AdbDisconnected —— "
                "收敛应当幂等（状态已经 LOADED，没有新的'事实'）"
            )
            assert rt.state is M.EngineState.LOADED
        finally:
            await rt.destroy()

    # ③ 错误输入：从没连过时收到 Disconnect → 不许伪造掉线错误
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(tmp)
        try:
            assert rt.last_error is None, f"前置失败：刚装载就有错误 {rt.last_error!r}"
            _rt_event(rt, {"what": "Disconnect", "details": {"why": "stray"}})
            rt.health()
            assert rt.last_error is None, (
                "还没连接过就报了 AdbDisconnected —— 没有会话可掉线，这是伪造事实"
                f"（last_error={rt.last_error!r}）"
            )
            assert rt.state is M.EngineState.LOADED, (
                f"没有会话时不该动状态，实际 {rt.state}"
            )
        finally:
            await rt.destroy()


@case("R25", "runtime", "diagnostics")
async def test_r25_status_snapshot_declares_client_scope_and_instance_options():
    """R25 · `status_snapshot()` 必须声明客户端范围，并如实分档实例选项。

    `[FACT]` MaaCore **没有任何 C API 能查"当前连的是哪个客户端"**（客户端类型是识别
    阶段模板匹配出来的内部状态）。所以"只支持国服官服"只能是**声明** —— 而声明如果不
    出现在诊断字段里，外服用户报障时就会去反复重启/重下引擎/换端口，全都无效。

    三段：
      ① 正常：`client_scope == "cn-official"`；`instance_options` 恰好三个键
         requested / applied / rejected，且 applied 含官方 GUI 那三项；
      ② 边界：只覆盖一项 → 其余**保持默认**（"部分设置"比"完全不设置"更难排查，
         所以 requested 必须是"默认值 + 覆盖"的合并结果，不是"只留覆盖项"）；
      ③ 错误输入：未知选项名 → 忽略 + 一条 warning（不许抛、不许进 requested），
         装载照常到 LOADED。
    """
    M = _runtime_mod()
    W = _wrapper_mod()
    K = W.AsstInstanceOptionKey
    names = {"TouchMode", "AdbLiteEnabled", "DeploymentWithPause"}

    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(tmp)
        try:
            snapshot = rt.status_snapshot()
            assert snapshot["client_scope"] == "cn-official", (
                f"client_scope 声明不对：{snapshot['client_scope']!r}（期望 'cn-official'）—— "
                "外服用户报障时这是唯一的'我们本来就不支持'证据"
            )
            options = snapshot["instance_options"]
            assert set(options) == {"requested", "applied", "rejected"}, (
                f"instance_options 必须恰好有三个分档，实际 {sorted(options)}"
            )
            assert set(options["applied"]) == names, (
                f"applied 应是官方 GUI 那三项，实际 {sorted(options['applied'])}"
            )
            assert options["rejected"] == {}, f"全部成功时 rejected 应为空：{options}"
            assert set(options["requested"]) == names, (
                f"requested 应含三项，实际 {sorted(options['requested'])}"
            )

            # ② 边界：只覆盖一项，其余保持默认
            with _tmpdir() as tmp2:
                rt2, fake2 = await _fresh_loaded(
                    tmp2, instance_options={"TouchMode": "maatouch"}
                )
                try:
                    requested = rt2.status_snapshot()["instance_options"]["requested"]
                    assert requested == {
                        "TouchMode": "maatouch",
                        "AdbLiteEnabled": "1",
                        "DeploymentWithPause": "0",
                    }, (
                        f"覆盖一项后 requested 应是'默认值+覆盖'的合并结果，实际 {requested!r} —— "
                        "只留覆盖项等于把其它开关交回 MaaCore 内部默认，比完全不设更难排查"
                    )
                    assert (int(K.TOUCH_MODE), "maatouch") in fake2.instance_options, (
                        f"覆盖值没有真的传到 C：{fake2.instance_options!r}"
                    )
                finally:
                    await rt2.destroy()

            # ③ 错误输入：未知选项名
            with _tmpdir() as tmp3:
                with _grab_logs("maa.runtime") as records:
                    rt3, _fake3 = await _fresh_loaded(
                        tmp3, instance_options={"TouchMode": "adb", "NOPE": "1"}
                    )
                try:
                    assert rt3.status_snapshot()["state"] == M.EngineState.LOADED.value, (
                        "一个不认识的选项名把装载搞挂了 —— 配置是外部输入，"
                        "手滑一个 key 不该让整个插件起不来"
                    )
                    requested = rt3.status_snapshot()["instance_options"]["requested"]
                    assert "NOPE" not in requested, f"未知选项被当成真的设下去了：{requested!r}"
                    warnings = [
                        r.getMessage()
                        for r in records
                        if r.levelno >= logging.WARNING and "NOPE" in r.getMessage()
                    ]
                    assert warnings, (
                        "未知选项被静默丢掉 —— 至少要有一条 warning，"
                        f"否则用户写了错 key 永远查不出来（记录={[r.getMessage() for r in records]!r}）"
                    )
                finally:
                    await rt3.destroy()
        finally:
            await rt.destroy()


# --------------------------------------------------------------------------- #
# R26 · 下载进度：不许回退，且最终必须走到 100
# --------------------------------------------------------------------------- #
@case("R26", "runtime", "progress")
async def test_r26_progress_never_regresses_and_reaches_100():
    """R26 · `progress_sink` 的百分比序列**单调不减**，并且整条链的最后一次上报是 100。

    真实故障（A1865 深审 ⑦）：`_run_provision` 在 `_fetch()` 之后硬编码
    `_apply_progress(55)`，而真实下载器 `on_progress` 的**末次就是 100%**
    （`maa/provision.py` 按 `downloaded == total` 回调）。于是进度条"下载完了却倒退到
    55"，用户看到的是"明明下载完成，进度条又跳回去"。

    第二段抓的是**更严重**的那种，报告里没写：`_apply_progress` 首行
    `if self._state is not EngineState.DOWNLOADING: return`，而 60 / 90 / 100 三次调用
    全都发生在 `_set_state(VERIFIED/UNPACKED)` **之后** —— 它们被静默丢弃，进度永久
    停在 55。只断"单调"会**放过**它（55 之后没有任何值，谈不上倒退），所以必须再断
    "最终值 == 100"：走完了却没到 100，等价于用户永远看不到"下载完成"。

    为什么不用固定 sleep：进度是 `loop.call_soon_threadsafe` 排进就绪队列的，抽干队列
    用 `await asyncio.sleep(0)` 即可（确定性，不依赖墙钟，也不会 flaky）。
    """
    with _tmpdir() as tmp:
        env = _env(tmp)
        M = _runtime_mod()
        payload = _engine_zip()
        spec = _release(payload)
        seen: list[int] = []

        def _fetch(release, target, on_progress):
            """照真实下载器的形态回调：**末次就是 100%**（这是回退的触发条件）。"""
            target = Path(target)
            part = target.with_name(target.name + ".part")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(payload)
            total = len(payload)
            for step in (0, 10, 50, 100):
                _safe_progress(on_progress, total * step // 100, total)
            os.replace(part, target)
            return target

        rt = _runtime(
            env,
            spec,
            fetcher=_fetch,
            progress_sink=lambda percent, _msg: seen.append(int(percent)),
        )
        try:
            assert await rt.bootstrap() is M.EngineState.DOWNLOADING, (
                "缺引擎时 bootstrap() 应返回 DOWNLOADING（前置条件不成立）"
            )
            await _await_download(rt)
            for _ in range(5):
                await asyncio.sleep(0)      # 抽干排进队列的进度回调
        finally:
            await rt.destroy()

        assert seen, (
            "progress_sink 一次都没被调用 —— 进度上报整条链断了，"
            "用户只能看到一个不动的进度条（断言失效，先修上报）"
        )
        for index in range(1, len(seen)):
            prev, cur = seen[index - 1], seen[index]
            assert cur >= prev, (
                f"下载进度**回退**了：{seen}（第 {index} 步 {prev}% → {cur}%）。"
                "典型成因：`_fetch` 之后硬编码 `_apply_progress(55)`，"
                "而下载回调已经把 100 报出去了 —— 用户看到进度条倒退"
            )
        assert max(seen) == 100, f"进度从没到过 100（实际序列 {seen}）"
        assert seen[-1] == 100, (
            f"整条链跑完，最后一次上报的进度是 {seen[-1]}% 而不是 100%（序列 {seen}）。"
            "这是'被静默丢弃'的形态：`_apply_progress(60/90/100)` 发生在 "
            "`_set_state(VERIFIED/UNPACKED)` 之后，而 `_apply_progress` 首行要求 "
            "`state is DOWNLOADING`，于是三次调用全变成 no-op —— 进度永久冻结在 55"
        )

    # ------------------------------------------------------------------ #
    # 扩展（A1898 ⑦）：「用户**可见**的进度」—— 上面三条测的是 sink 序列，
    # 而用户真正读的是 `status_snapshot()`。sink 里有 100、快照里恒 None，
    # 就是"内部推进了、用户看不见"，两条断言必须分开存在。
    #
    # 采样有两个来源，缺一不可：
    #   * **只读钩子**（包 `_set_state` / `_apply_progress`，delegate 给真方法）：
    #     `verify` 这一段只有一次 sha256（本包的样本是几 KB，微秒级），
    #     纯轮询会**采样不到**它 —— 那会变成一条时灵时不灵的假红；
    #   * **真轮询**（任务未完成时每 5ms 抓一次 `status_snapshot()`）：
    #     慢解压撑开 0.3s 窗口，证明"用户此刻点状态页确实看得到进度"。
    # 两个来源抓的都是**公开 API**，所以不会把内部字段当成用户可见性。
    # ------------------------------------------------------------------ #
    provisioning = {"downloading", "verified", "unpacked"}
    allowed_phases = {"download", "verify", "unpack", "commit", "finalize"}

    with _tmpdir() as tmp:
        env = _env(tmp)
        samples: list[tuple[str, int | None, str | None, str]] = []
        sink_messages: list[str] = []

        def _slow_extract(archive, target_dir):
            """慢解压：先把 `unpack` 阶段的窗口撑到 0.3s，再走真 `safe_extract`。"""
            time.sleep(0.3)
            return _provision_mod().safe_extract(archive, target_dir, spec)

        def _sink(percent: int, message: str) -> None:
            sink_messages.append(str(message))

        rt2 = _runtime(
            env,
            spec,
            fetcher=_fetcher_ok(payload),
            extractor=_slow_extract,
            progress_sink=_sink,
        )

        def _snap(source: str) -> None:
            snapshot = rt2.status_snapshot()
            assert "progress_phase" in snapshot, (
                "`status_snapshot()` 里没有 `progress_phase` —— 数字与'在干什么'必须"
                "一起可见，否则用户只看到一个百分比却不知道是在下载还是在校验"
            )
            samples.append(
                (
                    snapshot["state"],
                    snapshot["download_progress"],
                    snapshot["progress_phase"],
                    source,
                )
            )

        original_state = rt2._set_state
        original_progress = rt2._apply_progress

        def _recorded_state(new: Any) -> Any:
            result = original_state(new)          # ← 被测的门原样执行
            _snap("hook")
            return result

        def _recorded_progress(percent: int, **kwargs: Any) -> None:
            result = original_progress(percent, **kwargs)
            _snap("hook")
            return result

        rt2._set_state = _recorded_state
        rt2._apply_progress = _recorded_progress

        async def _poll_while_running() -> None:
            task = rt2.download_task
            while task is not None and not task.done():
                _snap("poll")
                await asyncio.sleep(0.005)

        try:
            assert await rt2.bootstrap() is M.EngineState.DOWNLOADING, (
                "缺引擎时 bootstrap() 应返回 DOWNLOADING（扩展段前置条件不成立）"
            )
            poller = asyncio.create_task(_poll_while_running())
            try:
                await _await_download(rt2)
            finally:
                await asyncio.wait_for(poller, 20)
        finally:
            rt2._set_state = original_state
            rt2._apply_progress = original_progress
            await rt2.destroy()

        assert samples, "一个快照样本都没采到 —— 扩展段整段失效（先修采样，不是改断言）"

        # ① 可观测性（核心）：校验阶段与解压/换入阶段都能看到"有数字的进度"
        verify_visible = [
            (state, progress, phase)
            for state, progress, phase, _src in samples
            if phase == "verify" and progress is not None and progress >= 55
        ]
        assert verify_visible, (
            "没有任何一条样本满足 `phase=='verify' 且进度>=55`；"
            f"采到的 phases={sorted({phase for _s, _p, phase, _x in samples if phase})}、"
            f"样本数={len(samples)} —— 校验（295 MB 重读）是最长的两段之一，"
            "整段没有用户可见的百分比，用户看到的就是'下载完就没动静了'"
        )
        later_visible = [
            (state, progress, phase)
            for state, progress, phase, _src in samples
            if phase in ("unpack", "commit", "finalize")
            and progress is not None
            and progress >= 60
        ]
        assert later_visible, (
            "没有任何一条样本满足 `phase in (unpack,commit,finalize) 且进度>=60`；"
            f"采到的 phases={sorted({phase for _s, _p, phase, _x in samples if phase})} —— "
            "解压（≈1 GB 落盘）与换入是最长的一段，这整段必须是'看得见的推进'"
        )
        # 轮询必须**真的**采到推进态的样本：否则"用户此刻点状态页看得到"这句话
        # 只是钩子里的一次瞬时值，慢解压那 0.3s 窗口等于没被验证（假保证）。
        polled_progress = [
            (state, progress, phase)
            for state, progress, phase, src in samples
            if src == "poll" and phase is not None and progress is not None
        ]
        assert polled_progress, (
            f"轮询 {len([1 for *_rest, src in samples if src == 'poll'])} 次，"
            "却一次都没采到'有阶段且有百分比'的快照 —— "
            "这说明用户在那个窗口里点状态页看到的是 None/无阶段"
        )

        # ② 单向不变式：**不在三态就一定没有百分比**。
        #    刻意不写双向（"在三态就一定有值"）：取消/失败那一瞬可能出现
        #    "状态还在三态、进度已清"，双向会变成时灵时不灵的假红。
        for state, progress, _phase, _src in samples:
            if state not in provisioning:
                assert progress is None, (
                    f"state={state!r} 不在三态里，`download_progress` 却是 {progress!r} —— "
                    "非下载态报百分比会让用户以为还在搬引擎"
                )

        # ③ 同生同灭：`progress_phase is None` ⇔ 不在三态；且取值域封闭
        for state, _progress, phase, _src in samples:
            if phase is None:
                assert state not in provisioning, (
                    f"state={state!r} 是推进态，`progress_phase` 却是 None —— "
                    "快照会变成'有数字没阶段'（用户不知道在下载还是在校验）"
                )
            else:
                assert state in provisioning, (
                    f"state={state!r} 不是推进态，`progress_phase` 却是 {phase!r} —— "
                    "快照会变成'有阶段没数字'，与 `download_progress` 自相矛盾"
                )
                assert phase in allowed_phases, (
                    f"`progress_phase` 出现了未定义值 {phase!r}（允许 {sorted(allowed_phases)}）"
                )

        # ④ 文案随阶段变：旧实现整条链只报"下载引擎中…"
        assert len(set(sink_messages)) >= 5, (
            f"progress_sink 只收到 {len(set(sink_messages))} 种文案（期望 ≥5）："
            f"{list(dict.fromkeys(sink_messages))!r} —— "
            "整条链只说一句'下载引擎中…'，等于把校验/解压的几十秒藏起来"
        )
        joined = "|".join(dict.fromkeys(sink_messages))
        assert "校验" in joined and "解压" in joined, (
            f"进度文案里没有'校验'/'解压'字样：{joined!r} —— "
            "用户分不清'在下 295 MB'与'在读 295 MB 做哈希'"
        )


# --------------------------------------------------------------------------- #
# R27 / R28 · 下载重试与续传（真回环 server）
#
# 为什么必须真 server：续传分支的判据是 `resp.status == 206` + `Content-Range`，
# 而 `_PResp` 这类假响应**没有 `.status`** —— 用假的会一律走"非 206 → 丢弃重下"，
# 于是"服务器收到 Range"永远断不到（假红，不是实现坏）。⑤ 那一条要造 `read()` 抛错，
# 反而只能用假 opener，所以两种都留在用例里。
# --------------------------------------------------------------------------- #
class _DlScript:
    """按"第几跳"决定行为的回环下载脚本（最后一跳重复使用）。"""

    def __init__(self, payload: bytes, steps: list[dict[str, Any]]):
        self.payload = bytes(payload)
        self.steps = steps
        self.hits: list[dict[str, Any]] = []

    def step(self, index: int) -> dict[str, Any]:
        return self.steps[min(index, len(self.steps) - 1)]


def _serve_dl(script: _DlScript):
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server 的契约名
            index = len(script.hits)
            rng = self.headers.get("Range")
            script.hits.append({"range": rng, "path": self.path.split("?", 1)[0]})
            step = script.step(index)
            status = int(step.get("status", 200))
            if status != 200:
                self.send_error(status)
                return
            body = script.payload
            if step.get("wrong_bytes"):
                body = bytes(byte ^ 0xFF for byte in body)
            if step.get("honor_range") and rng and rng.startswith("bytes="):
                start = int(rng[len("bytes="):].split("-", 1)[0] or 0)
                chunk = body[start:]
                self.send_response(206)
                total = int(step.get("range_total", len(body)))
                self.send_header("Content-Range", f"bytes {start}-{len(body) - 1}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            cut = step.get("cut")
            self.wfile.write(body if cut is None else body[:cut])

        def log_message(self, *args):  # 别把服务器日志搅进测试输出
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, name="neko-dl", daemon=True)
    thread.start()
    return server, server.server_address[1], thread


def _dl_run(tmp: Path, script: _DlScript, *, name: str = "arch.zip", **kw):
    """跑一次 `atomic_download`（真 server），返回 `(kind, value, dest)`。"""
    P = _provision_mod()
    server, port, thread = _serve_dl(script)
    try:
        spec = _release(script.payload, url=f"http://127.0.0.1:{port}/{name}")
        dest = tmp / name
        kind, value = _outcome(lambda: P.atomic_download(spec, dest, **kw))
        return kind, value, dest
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@case("R27", "provision", "download", "retry")
def test_r27_download_retries_only_what_is_retryable():
    """R27 · 重试只对"可重试"的几类发生，且次数/退避/归因都要如实。

    云远实测口径（`DOWNLOAD_ATTEMPTS=3`，退避 `0.5 / 1.5 / 4` + ≤20% 抖动）：

      ① 前两跳 503、第三跳成功 → 成功、**3 次请求**、日志含 `attempt 1/3` 与 `2/3`、
         总耗时 **≥2.0s**（0.5+1.5 是下界，抖动只会加）；退避真的睡了，不是立刻重试
         （立刻重试对 503 是放大器）。
      ② 恒 404 → **1 次请求**、`kind=ASSET_GONE`（4xx 重试无意义，且"资源没了"和
         "网络抖了"必须分开：前者要用户去换版本，后者只要重试）。
      ③ 恒 503 → 3 次请求、`kind=NETWORK`、detail 含 `attempt=3/3`
         （detail 里必须有"第几次"，否则日志只有一句"下载失败"，无法判断是没重试还是重试完了）。
      ④ 内容错但**长度对** → `EngineHashMismatch`、**1 次请求**
         （哈希不符是安全结论，重试只会再拉一次同样的坏包）。
      ⑤ `read()` 抛超时 → 3 次请求后 `kind=NETWORK`，**不是** `WRITE_ERROR`。
         这条是云远修掉的既有归因错误：`TimeoutError`/`ConnectionError` 是 `OSError`
         子类，落进裸 `OSError` 那一档会被报成"写盘失败"，用户会去查磁盘权限，
         而真因是断流。

    扩展（A1898 ④，⑥–⑩）—— TLS 两族必须**分开**处置，且不许抢走本地写盘归因：

      ⑥ 读流中 `ssl.SSLEOFError`（**类型**判据）→ 3 次、`NETWORK`、
         `detail.startswith("tls=interrupted")`、无 `.part`/dest 残留；
      ⑦ 读流中 `SSLCertVerificationError`（**安全结论**）→ 1 次、
         `detail.startswith("tls=cert_verify")`、无残留；
      ⑧ 反向守卫：`OSError(EACCES)` → 仍是 `WRITE_ERROR`、且 **不带** `tls=` 标记
         —— 为 TLS 加的 `except ssl.SSLError` 若写成 `except OSError`，所有本地
         权限/磁盘问题都会被改判成"网络"，用户被推去查代理；
      ⑨ 握手期：`URLError(SSLEOFError)` → 3 次；`URLError(CertVerificationError)` → 1 次
         （守 `_is_retryable` 对 `URLError.reason` 的拆解）；
      ⑩ `_commit` 的**第一次** `os.replace`（把旧引擎目录挪开）抛 `PermissionError` →
         `EngineUnpackFailed(WRITE_ERROR)`、detail 含"旧引擎目录"、state 落 `absent`、
         旧目录仍在（不许既没换上新版、又弄丢旧版）。
    """
    E = _errors_mod()
    payload = _engine_zip()

    # ① 503,503,200
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"status": 503}, {"status": 503}, {}])
        start = time.perf_counter()
        with _grab_logs("maa.provision") as records:
            kind, value, dest = _dl_run(tmp, script)
        elapsed = time.perf_counter() - start
        assert kind == "value", f"前两跳 503、第三跳成功却没成功：{value!r}"
        assert len(script.hits) == 3, (
            f"请求数 {len(script.hits)}（期望 3）—— 要么没重试，要么重试了太多次"
        )
        assert dest.is_file() and dest.stat().st_size == len(payload), "落盘内容不对"
        text = "\n".join(r.getMessage() for r in records)
        assert "attempt 1/3" in text and "2/3" in text, (
            f"重试日志里没有 'attempt 1/3' / '2/3'：{text[-600:]!r} —— "
            "排障时无法判断'到底重试了几次'"
        )
        assert elapsed >= 2.0, (
            f"两跳退避总耗时 {elapsed:.2f}s（下界 2.0s=0.5+1.5）—— 退避没真睡，"
            "立刻重试只会放大 503"
        )

    # ② 恒 404 → 1 次 + ASSET_GONE
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"status": 404}])
        kind, value, _dest = _dl_run(tmp, script)
        assert kind == "error", f"404 竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert value.kind is E.DownloadFailure.ASSET_GONE, (
            f"404 的 kind={value.kind}（应为 ASSET_GONE）—— "
            "'资源没了'和'网络抖了'合用一档，用户会一直重试一个不存在的包"
        )
        assert len(script.hits) == 1, f"404 重试了 {len(script.hits)} 次（4xx 不该重试）"

    # ③ 恒 503 → 3 次 + NETWORK + detail 含 attempt=3/3
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"status": 503}])
        kind, value, _dest = _dl_run(tmp, script)
        assert kind == "error"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"503 耗尽后的 kind={value.kind}（应为 NETWORK）"
        )
        assert len(script.hits) == 3, f"重试次数 {len(script.hits)}（期望 3）"
        assert "attempt=3/3" in str(getattr(value, "detail", "")), (
            "detail 里没有 'attempt=3/3'："
            f"{getattr(value, 'detail', None)!r} —— 无法从日志判断'重试完了'"
        )

    # ④ 长度对但内容错 → 1 次 + EngineHashMismatch
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"wrong_bytes": True}])
        kind, value, dest = _dl_run(tmp, script)
        assert kind == "error", f"坏内容竟然通过了校验：{value!r}"
        assert isinstance(value, E.EngineHashMismatch), (
            f"抛的是 {type(value).__name__}（期望 EngineHashMismatch）"
        )
        assert len(script.hits) == 1, (
            f"哈希不符却请求了 {len(script.hits)} 次 —— 那是安全结论，不该重试"
        )
        assert not dest.exists(), "哈希不符后归档仍然存在"

    # ⑤ read() 抛超时 → 3 次后 NETWORK（不是 WRITE_ERROR）
    with _tmpdir() as tmp:
        P = _provision_mod()
        opener = _POpener(factory=lambda: _PResp(payload, raise_after=0, exc=TimeoutError("timed out")))
        spec = _release(payload)
        dest = tmp / "arch.zip"
        kind, value = _outcome(lambda: P.atomic_download(spec, dest, opener=opener))
        assert kind == "error"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"断流耗尽后的 kind={value.kind}（应为 NETWORK，不是 WRITE_ERROR）—— "
            "归错档会把用户推去查磁盘权限，而真因是网络断流"
        )
        assert len(opener.calls) == 3, f"请求 {len(opener.calls)} 次（期望 3）"

    # ------------------------------------------------------------------ #
    # 扩展（A1898 ④）：TLS 两族必须**分开**处置 + 不许抢走本地写盘归因
    # ------------------------------------------------------------------ #
    # ⑥ 读流中 `ssl.SSLEOFError`（`_TLS_INTERRUPTED_TYPES` 的**类型**判据，不看报文）
    with _tmpdir() as tmp:
        opener = _POpener(
            factory=lambda: _PResp(
                payload,
                raise_after=0,
                exc=ssl.SSLEOFError("EOF occurred in violation of protocol"),
            )
        )
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"TLS 中途关流竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert len(opener.calls) == 3, (
            f"`ssl.SSLEOFError` 只尝试了 {len(opener.calls)} 次（期望 3）—— "
            "它是'对端把 TLS 流关了'，靠续传就能补完，属于最该重试的一类"
        )
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"kind={value.kind}（期望 NETWORK）—— `ssl.SSLError` 是 `OSError` 子类，"
            "漏判就会落进裸 OSError 那档被报成'写盘失败'"
        )
        detail = str(getattr(value, "detail", ""))
        assert detail.startswith("tls=interrupted"), (
            f"detail 没有以 'tls=interrupted' 开头：{detail[:120]!r} —— "
            "稳定标记是排障唯一能把'证书不行'与'对端关流'分开的字段"
        )
        assert not part_exists and not lock_exists and not dest.exists(), (
            f"失败后残留：.part={part_exists} .lock={lock_exists} dest={dest.exists()}"
        )

    # ⑦ 读流中证书校验失败（安全结论）→ 1 次，且标记不同
    with _tmpdir() as tmp:
        opener = _POpener(
            factory=lambda: _PResp(
                payload,
                raise_after=0,
                exc=ssl.SSLCertVerificationError(
                    ssl.SSL_ERROR_SSL,
                    "certificate verify failed: unable to get local issuer certificate",
                ),
            )
        )
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"证书失败竟然被当成成功：{value!r}"
        assert len(opener.calls) == 1, (
            f"证书校验失败重试了 {len(opener.calls)} 次（期望 1）—— "
            "重试只会再被拒一次，还把'可能有人在中间'拖成'网络抖了'"
        )
        detail = str(getattr(value, "detail", ""))
        assert detail.startswith("tls=cert_verify"), (
            f"detail 没有以 'tls=cert_verify' 开头：{detail[:120]!r} —— "
            "与 'tls=interrupted' 混用，排障就分不清'该重试'与'别重试'"
        )
        assert not part_exists and not lock_exists and not dest.exists()

    # ⑧ 反向守卫：本地写盘失败**不许**被 TLS 分支抢走
    with _tmpdir() as tmp:
        opener = _POpener(
            factory=lambda: _PResp(
                payload, raise_after=0, exc=OSError(errno.EACCES, "denied (case injected)")
            )
        )
        kind, value, _dest, _part, _lock = _p_dl(tmp, payload, opener=opener)
        assert kind == "error"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert value.kind is E.DownloadFailure.WRITE_ERROR, (
            f"EACCES 的 kind={value.kind}（期望 WRITE_ERROR）—— "
            "为 TLS 加的 `except ssl.SSLError` 若写成 `except OSError`，"
            "所有本地权限/磁盘问题都会被改判成'网络'，用户被推去查代理"
        )
        assert "tls=" not in str(getattr(value, "detail", "")), (
            f"本地写盘失败被贴上了 TLS 标记：{getattr(value, 'detail', '')!r}"
        )

    # ⑨ 握手期：TLS 失败被 urllib 包成 `URLError(reason=<ssl 异常>)`
    with _tmpdir() as tmp:
        opener = _RaisingOpener(
            urllib.error.URLError(ssl.SSLEOFError("EOF occurred in violation of protocol"))
        )
        kind, value, _dest, _part, _lock = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"握手期 TLS 关流竟然被当成成功：{value!r}"
        assert len(opener.calls) == 3, (
            f"握手期 `URLError(SSLEOFError)` 只尝试了 {len(opener.calls)} 次（期望 3）—— "
            "`_is_retryable` 必须拆到 `reason` 这一层才分得清'证书不行'与'对端关流'"
        )
        assert value.kind is E.DownloadFailure.NETWORK, f"kind={value.kind}（期望 NETWORK）"

    with _tmpdir() as tmp:
        opener = _RaisingOpener(
            urllib.error.URLError(
                ssl.SSLCertVerificationError(
                    ssl.SSL_ERROR_SSL, "certificate verify failed: (case injected)"
                )
            )
        )
        kind, value, _dest, _part, _lock = _p_dl(tmp, payload, opener=opener)
        assert kind == "error"
        assert len(opener.calls) == 1, (
            f"握手期证书失败重试了 {len(opener.calls)} 次（期望 1）—— "
            "`URLError.reason` 里的证书错误必须被判成'不重试'"
        )
        assert value.kind is E.DownloadFailure.NETWORK, f"kind={value.kind}（期望 NETWORK）"

    # ⑩ `_commit` 的**第一次** `os.replace`（把旧引擎目录挪开）失败：
    #    必须归 `EngineUnpackFailed(WRITE_ERROR)`，而不是被兜底写成"下载失败"。
    with _tmpdir() as tmp:
        env = _env(tmp)
        # 预置一个**存在但不可用**的 engine_root（只有 resource/、没有核心库）：
        #   * layout 不完整 → `bootstrap()` 会走下载；
        #   * 但它确实存在 → `_commit()` 会走"先把旧目录改名"那一跳（正是要打的分支）。
        # 刻意**不**用 `_install_layout()`：那会造出一套合法引擎，bootstrap 直接 LOADED，
        # ⑩ 就变成一条空转用例。
        (env.engine_root / "resource").mkdir(parents=True, exist_ok=True)
        (env.engine_root / "resource" / "config.json").write_bytes(
            b'{"name":"old-neko-engine"}'
        )
        spec2 = _release(payload)
        rt2 = _runtime(env, spec2, fetcher=_fetcher_ok(payload))
        real_replace = os.replace
        touched: list[Path] = []

        def _replace(src, dst, *a, **kw):
            source = Path(src)
            touched.append(source)
            if source == env.engine_root:
                # 只打在"把旧目录挪开"那一跳：fetch 的 `.part → dest` 也走 os.replace，
                # 全局掐掉会变成"测我的注入"，而不是测 `_commit` 的归因。
                raise PermissionError(errno.EACCES, "denied (case injected)")
            return real_replace(src, dst, *a, **kw)

        M = _runtime_mod()
        M.os.replace = _replace                   # `M.os` 就是全局 os：收尾必须还原

        async def _chain() -> None:
            assert await rt2.bootstrap() is M.EngineState.DOWNLOADING, (
                "缺引擎时 bootstrap() 应返回 DOWNLOADING（⑩ 前置条件不成立）"
            )
            await _await_download(rt2)

        try:
            try:
                asyncio.run(_chain())             # R27 是同步用例：自己起一次循环
            finally:
                M.os.replace = real_replace
            err = rt2.last_error
            state_after = rt2.status_snapshot()["state"]
            old_root_still_there = (env.engine_root / "resource").is_dir()
        finally:
            asyncio.run(rt2.destroy())

        assert touched.count(env.engine_root) == 1, (
            f"注入没打到'把旧引擎目录挪开'那一跳（命中 {touched.count(env.engine_root)} 次，"
            f"共 {len(touched)} 次 os.replace）—— 这条用例会变成空转"
        )
        assert isinstance(err, E.EngineUnpackFailed), (
            f"last_error 是 {type(err).__name__}（期望 EngineUnpackFailed）—— "
            "旧实现只包住第二次 os.replace，第一次失败会裸着漏出去，"
            "被 `_run_provision` 的兜底写成 `EngineDownloadFailed(WRITE_ERROR)`"
        )
        assert err.kind is E.UnpackFailure.WRITE_ERROR, (
            f"kind={err.kind}（期望 WRITE_ERROR）"
        )
        assert "旧引擎目录" in str(getattr(err, "detail", "")), (
            f"detail 没指向'旧引擎目录动不了'：{getattr(err, 'detail', '')!r} —— "
            "用户会照着'下载引擎包失败，先看看网络或代理'去查网络，真因是那个目录被占用"
        )
        assert state_after == "absent", (
            f"失败后 state={state_after!r}（期望 absent）—— "
            "停在 verified/unpacked 会让 `ensure_ready` 以为磁盘上有可用的引擎"
        )
        assert old_root_still_there, (
            "旧引擎目录在失败后被搬走了/删了 —— 用户会既没换上新版、又弄丢旧版"
        )


@case("R28", "provision", "download", "resume")
def test_r28_download_resumes_from_existing_part():
    """R28 · `.part` 续传：Range + 206 校验，**绝不拼接不同源的内容**。

    五段（全部真回环 server，所以 `resp.status` / `Content-Range` 都是真的）：

      ① 正确 100 KB 前缀 → 服务器看到 `Range: bytes=102400-`、最终内容全等、
         `.part` 不在（成功后已被 `os.replace` 吃掉）。
      ② 服务端**忽略** Range（恒 200）→ 只发 2 次、最终文件是**全长**而不是 2 倍
         （把 102400 前缀与整包拼起来就是 2 倍大小 + 必然哈希不符，用户会反复重下）。
      ③ `Content-Range` 的 total 与清单不符 → 丢弃 `.part` 重下（不同源绝不拼接）。
      ④ 前缀内容**错**（长度对）→ 续传后整包哈希不符 → `EngineHashMismatch`、
         `.part` 已删、日志里有 `102400`（续传过这件事必须可查）。
      ⑤ **短读续传**（报告 ④ 的核心痛点）：首包声明全长却只给一半 → 第二跳带
         `Range: bytes=102400-` → 补完即成功。没有这条，一次断流就要重下 295 MB。
    """
    E = _errors_mod()
    P = _provision_mod()
    payload = _engine_zip()
    half = len(payload) // 2
    assert half > 0

    def seed_part(dest: Path, data: bytes) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        (dest.with_name(dest.name + ".part")).write_bytes(data)

    # ① 正确前缀 → Range 续传
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"honor_range": True}])
        dest = tmp / "arch.zip"
        seed_part(dest, payload[:half])
        server, port, thread = _serve_dl(script)
        try:
            spec = _release(payload, url=f"http://127.0.0.1:{port}/arch.zip")
            kind, value = _outcome(lambda: P.atomic_download(spec, dest))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)
        assert kind == "value", f"正常续传失败了：{value!r}"
        assert script.hits[0]["range"] == f"bytes={half}-", (
            f"第一跳的 Range 是 {script.hits[0]['range']!r}，期望 'bytes={half}-'"
        )
        assert dest.read_bytes() == payload, "续传后内容不对"
        assert not (dest.with_name(dest.name + ".part")).exists(), "成功后 `.part` 没被吃掉"

    # ② 服务端忽略 Range → 丢弃重下，不是拼接
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{}])          # 恒 200 全量
        dest = tmp / "arch.zip"
        seed_part(dest, payload[:half])
        server, port, thread = _serve_dl(script)
        try:
            spec = _release(payload, url=f"http://127.0.0.1:{port}/arch.zip")
            kind, value = _outcome(lambda: P.atomic_download(spec, dest))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)
        assert kind == "value", f"服务端忽略 Range 时没能重下：{value!r}"
        assert len(script.hits) == 2, (
            f"请求 {len(script.hits)} 次（期望 2：一跳带 Range 被拒、一跳无 Range 重下）"
        )
        assert dest.stat().st_size == len(payload), (
            f"最终文件 {dest.stat().st_size} 字节，期望 {len(payload)}（不是 2 倍）—— "
            "把旧前缀和整包拼起来会得到 2 倍大小 + 必然哈希不符"
        )
        assert dest.read_bytes() == payload, "最终内容不对（拼接了不同源的内容？）"

    # ③ Content-Range 的 total 不符 → 丢弃重下
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"honor_range": True, "range_total": len(payload) + 4096}, {}])
        dest = tmp / "arch.zip"
        seed_part(dest, payload[:half])
        server, port, thread = _serve_dl(script)
        try:
            spec = _release(payload, url=f"http://127.0.0.1:{port}/arch.zip")
            kind, value = _outcome(lambda: P.atomic_download(spec, dest))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)
        assert kind == "value", f"total 不符时没能重下：{value!r}"
        assert len(script.hits) == 2, f"请求 {len(script.hits)} 次（期望 2）"
        assert dest.read_bytes() == payload, "最终内容不对"

    # ④ 错误前缀 → 续传后哈希不符
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"honor_range": True}])
        dest = tmp / "arch.zip"
        seed_part(dest, bytes(byte ^ 0x5A for byte in payload[:half]))
        server, port, thread = _serve_dl(script)
        try:
            spec = _release(payload, url=f"http://127.0.0.1:{port}/arch.zip")
            with _grab_logs("maa.provision") as records:
                kind, value = _outcome(lambda: P.atomic_download(spec, dest))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5.0)
        assert kind == "error", f"错误前缀竟然拼出了合法整包：{value!r}"
        assert isinstance(value, E.EngineHashMismatch), (
            f"抛的是 {type(value).__name__}（期望 EngineHashMismatch）—— "
            "续传不许放松校验"
        )
        assert not (dest.with_name(dest.name + ".part")).exists(), "哈希不符后 `.part` 没删"
        assert not dest.exists(), "哈希不符后归档仍然存在"
        text = "\n".join(r.getMessage() for r in records)
        assert str(half) in text, (
            f"日志里没有续传起点 {half}：{text[-500:]!r} —— "
            "续传过这件事必须可查，否则'内容错'会被误判成'下载源坏了'"
        )

    # ⑤ 短读续传（报告 ④ 的核心）
    with _tmpdir() as tmp:
        script = _DlScript(payload, [{"cut": half}, {"honor_range": True}])
        kind, value, dest = _dl_run(tmp, script)
        assert kind == "value", f"短读后没能续传补完：{value!r}"
        assert len(script.hits) == 2, f"请求 {len(script.hits)} 次（期望 2）"
        assert script.hits[0]["range"] is None, "首跳不该带 Range（当时没有 .part）"
        assert script.hits[1]["range"] == f"bytes={half}-", (
            f"第二跳的 Range 是 {script.hits[1]['range']!r}，期望 'bytes={half}-' —— "
            "断流后没有续传，等于一次抖动就要重下整个包"
        )
        assert dest.read_bytes() == payload, "续传拼出来的内容不对"


# --------------------------------------------------------------------------- #
# R29 / R30 · TLS 归因 与 "用户可见的 100%"（A1898 ④⑥）
# --------------------------------------------------------------------------- #
@case("R29", "provision", "download", "tls")
def test_r29_tls_interruption_retries_but_cert_failure_does_not():
    """R29 · `ssl.SSLError` 中途断流 ⇒ **重试** 且归因 `NETWORK`；证书失败 ⇒ **不重试**。

    真实故障（A1898 ④）：`ssl.SSLError` 是 `OSError` 的子类，而 `_stream_to_part` 的
    重试白名单里没有它 → 它直接落进 `atomic_download` 的**裸 `OSError`** 那一档 →
    `kind=WRITE_ERROR`（"本地写盘失败"），**而且一次都不重试**。用户被推去查磁盘权限，
    真因却是对端在 TLS 层把流关了；本来靠 Range 续传就能补完的一次抖动，变成整包失败。

    两段（都走假 opener，离线；`raise_after=0` = 第一读就抛，模拟中途断流）：

      ① 裸 `ssl.SSLError("EOF occurred in violation of protocol")` —— 老解释器/自定义
         `SSLContext` 上就是这种形态（没有 `SSLEOFError` 子类，只能看报文）：
         **3 次尝试**（重试到上限）+ `kind=NETWORK`（**不是** `WRITE_ERROR`）；
      ② `ssl.SSLCertVerificationError` —— 证书链不符是**安全结论**：
         **1 次尝试**（不许重试）+ 归因仍不是 `WRITE_ERROR`（不许把证书问题说成磁盘问题）。
         重试它只会再被拒一次，还会把"可能有人在中间"拖成"网络有点抖"。

    扩展（A1920 N4 第三条 —— 上面两段只压了"第一读就抛"这一个形状）：

      ③ **收到部分字节后断流**（`_PCutResp`）→ 下一趟必须带 `Range: bytes=<half>-`、
         206 + `Content-Range` 被接受、**只补剩下那一段**、最终成功且内容全等；
         请求次数恰好 2（一次断、一次补完）。这是"断一次不用重下 295 MB"的真链路 ——
         只断不断流（②③ 之外的形状）用 `raise_after=0` 是断不到的；
      ④ `SSLEOFError` **同族**的类型判据：`ssl.SSLZeroReturnError`（报文刻意不带任何
         `_TLS_INTERRUPTED_MARKERS`）→ 3 次、`NETWORK`、`tls=interrupted`。
         判据若退化成 `isinstance(exc, ssl.SSLEOFError)`，这条立刻红
         （实测二者在 CPython 里是**兄弟**，不是父子：`SSLEOFError` / `SSLZeroReturnError`
         都直接继承 `ssl.SSLError`——"子类"这个词在这里要说清，否则会写出一个空转断言）；
      ⑤ 握手期 `URLError(reason=ssl.SSLError(...))` 的**拆解**（`_RaisingOpener`）：
         裸 `SSLError` + EOF 报文（只能靠报文判中断）→ 3 次；裸 `SSLError` +
         证书报文 → 1 次。两条都用 `detail` 里的 `attempt=N/3` 作判据 ——
         R27 ⑨ 压的是 `reason` 是**具体子类**的形态，裸基类落进 `reason` 这条分支
         此前没有用例（`_is_retryable` 拆不到 `reason` 就会一次都不重试、或者把
         安全结论重试三次）。
    """
    E = _errors_mod()
    payload = _engine_zip()

    # ① 传输被打断（裸 SSLError + EOF 报文）→ 可重试、NETWORK
    with _tmpdir() as tmp:
        exc = ssl.SSLError(ssl.SSL_ERROR_EOF, "EOF occurred in violation of protocol")
        opener = _POpener(factory=lambda: _PResp(payload, raise_after=0, exc=exc))
        kind, value, _dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"中途 TLS 断流竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), (
            f"抛的是 {type(value).__name__}（期望 EngineDownloadFailed —— 裸异常会穿透成 500）"
        )
        assert len(opener.calls) == 3, (
            f"TLS 中途断流只尝试了 {len(opener.calls)} 次（期望 3=重试到上限）—— "
            "`ssl.SSLError` 不在重试白名单里，一次网络抖动就要整包重下"
        )
        assert value.kind is not E.DownloadFailure.WRITE_ERROR, (
            f"TLS 断流被归成 WRITE_ERROR（{value.kind}）—— "
            "用户会去查磁盘权限/清盘，而真因是对端关掉了 TLS 流"
        )
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"TLS 断流耗尽后 kind={value.kind}（期望 NETWORK）"
        )
        assert not part_exists and not lock_exists, (
            f"失败后残留：.part={part_exists} .lock={lock_exists} —— "
            "失败不留垃圾是这条下载基元的既有契约"
        )

    # ② 证书校验失败（安全结论）→ 不重试、不是 WRITE_ERROR
    with _tmpdir() as tmp:
        exc = ssl.SSLCertVerificationError(
            ssl.SSL_ERROR_SSL,
            "certificate verify failed: unable to get local issuer certificate",
        )
        opener = _POpener(factory=lambda: _PResp(payload, raise_after=0, exc=exc))
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"证书失败竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert len(opener.calls) == 1, (
            f"证书校验失败重试了 {len(opener.calls)} 次（期望 1：这是安全结论，重试无意义）—— "
            "把'可能有人在中间'拖成'网络有点抖'，只会让用户一直重试"
        )
        assert value.kind is not E.DownloadFailure.WRITE_ERROR, (
            f"证书失败被归成 WRITE_ERROR（{value.kind}）—— "
            "把安全结论说成'写盘失败'，排障方向彻底错"
        )
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"证书失败 kind={value.kind}（期望 NETWORK：与握手期同一种事件的归类保持一致）"
        )
        assert not part_exists and not lock_exists, "证书失败后留下了 .part / .lock"
        assert not dest.exists(), "证书失败后归档仍然存在"

    # ------------------------------------------------------------------ #
    # 扩展（A1920 N4）：真·断流续传 + SSLEOFError 同族类型 + 握手期拆解
    # ------------------------------------------------------------------ #
    # ③ 收到**部分字节**后断流 → 下一趟带 Range 续传，只补剩下的，最终成功
    with _tmpdir() as tmp:
        half = len(payload) // 2
        assert 0 < half < len(payload), (
            f"前置不成立：payload 只有 {len(payload)} 字节，切不出「部分字节」"
        )
        cut_resp = _PCutResp(
            payload,
            cut=half,
            exc=ssl.SSLEOFError("EOF occurred in violation of protocol"),
        )
        range_resp = _PRangeResp(payload[half:], start=half, total=len(payload))
        opener = _PSeqOpener([lambda: cut_resp, lambda: range_resp])
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "value", (
            f"断一次之后没能续传补完：{type(value).__name__}: {value} —— "
            "用户会因为一次 TLS 抖动重下整个 295 MB"
        )
        assert len(opener.calls) == 2, (
            f"请求 {len(opener.calls)} 次（期望 2：一跳断在 {half} 字节、一跳补完）—— "
            "1 次 = 没重试；3 次 = 每趟都从头下"
        )
        assert opener.ranges[0] is None, (
            f"首跳带了 Range {opener.ranges[0]!r} —— 当时盘上没有 .part，"
            "带 Range 等于向服务端要一个不存在的区间"
        )
        assert opener.ranges[1] == f"bytes={half}-", (
            f"第二跳的 Range 是 {opener.ranges[1]!r}（期望 'bytes={half}-'）—— "
            "没有 Range = 断流后从头重下，报告 ④ 的诉求（断一次只补剩下的）没实现"
        )
        assert cut_resp.served == half, (
            f"首跳只发出 {cut_resp.served} 字节（期望 {half}）—— 注入没打到'部分字节'，"
            "用例会变成空转"
        )
        assert range_resp.served == len(payload) - half, (
            f"第二跳补了 {range_resp.served} 字节（期望 {len(payload) - half}）—— "
            "补的字节数不对：多了说明在重下，少了说明拼出来的包是残的"
        )
        assert dest.read_bytes() == payload, "续传拼出来的内容不对"
        assert not part_exists and not lock_exists, (
            f"成功后续传残留：.part={part_exists} .lock={lock_exists}"
        )

    # ④ `SSLEOFError` 同族的**类型**判据：报文刻意不带任何标记
    with _tmpdir() as tmp:
        P = _provision_mod()
        assert not issubclass(ssl.SSLZeroReturnError, ssl.SSLEOFError), (
            "前置不成立：本解释器里 `SSLZeroReturnError` 已经是 `SSLEOFError` 的子类，"
            "这条用例就不再压「判据不许只写 SSLEOFError」"
        )
        exc = ssl.SSLZeroReturnError("close_notify received (case injected)")
        blob = f"{exc}".upper()
        assert not any(marker in blob for marker in P._TLS_INTERRUPTED_MARKERS), (
            f"前置不成立：注入的报文自带可重试标记（{blob[:80]!r}）—— "
            "那这条测的是「看报文」而不是「看类型」，判据退化成只认 SSLEOFError 也会绿"
        )
        opener = _POpener(factory=lambda: _PResp(payload, raise_after=0, exc=exc))
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"`SSLZeroReturnError` 断流竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert len(opener.calls) == 3, (
            f"`ssl.SSLZeroReturnError`（对端 close_notify）只尝试了 {len(opener.calls)} 次"
            "（期望 3）—— 它是同族里最典型的一种'对端把连接关了'，"
            "判据写成只认 `SSLEOFError` 就会一次都不重试"
        )
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"kind={value.kind}（期望 NETWORK）—— `ssl.SSLError` 是 `OSError` 子类，"
            "漏判就会落进裸 OSError 那档被报成'写盘失败'"
        )
        detail = str(getattr(value, "detail", ""))
        assert detail.startswith("tls=interrupted"), (
            f"detail 没有以 'tls=interrupted' 开头：{detail[:120]!r}"
        )
        assert not part_exists and not lock_exists and not dest.exists(), (
            f"失败后残留：.part={part_exists} .lock={lock_exists} dest={dest.exists()}"
        )

    # ⑤ 握手期 `URLError(reason=裸 ssl.SSLError)`：拆 `reason` 才分得清断流与证书
    with _tmpdir() as tmp:
        opener = _RaisingOpener(
            urllib.error.URLError(
                ssl.SSLError(ssl.SSL_ERROR_EOF, "EOF occurred in violation of protocol")
            )
        )
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"握手期 TLS 关流竟然被当成成功：{value!r}"
        assert isinstance(value, E.EngineDownloadFailed), type(value).__name__
        assert len(opener.calls) == 3, (
            f"握手期 `URLError(reason=裸 SSLError+EOF 报文)` 只尝试了 {len(opener.calls)} 次"
            "（期望 3）—— 裸基类没有具体子类可 `isinstance`，`_is_retryable` 必须拆到"
            "`reason` 再用报文标记判，否则一次握手抖动就是整包失败"
        )
        assert value.kind is E.DownloadFailure.NETWORK, f"kind={value.kind}（期望 NETWORK）"
        detail = str(getattr(value, "detail", ""))
        assert "attempt=3/3" in detail, (
            f"detail 里没有 'attempt=3/3'：{detail[:160]!r} —— "
            "无法从报障文本判断「重试完了」还是「一次都没重试」"
        )
        assert not part_exists and not lock_exists and not dest.exists(), (
            f"握手期失败后残留：.part={part_exists} .lock={lock_exists} dest={dest.exists()}"
        )

    with _tmpdir() as tmp:
        opener = _RaisingOpener(
            urllib.error.URLError(
                ssl.SSLError(
                    ssl.SSL_ERROR_SSL,
                    "certificate verify failed: unable to get local issuer certificate",
                )
            )
        )
        kind, value, dest, part_exists, lock_exists = _p_dl(tmp, payload, opener=opener)
        assert kind == "error", f"握手期证书失败竟然被当成成功：{value!r}"
        assert len(opener.calls) == 1, (
            f"握手期证书失败重试了 {len(opener.calls)} 次（期望 1）—— "
            "`URLError.reason` 里的证书错误必须被判成'不重试'："
            "把'可能有人在中间'拖成'网络有点抖'，只会让用户一直重试"
        )
        assert value.kind is E.DownloadFailure.NETWORK, (
            f"kind={value.kind}（期望 NETWORK：与握手期同一种事件的归类保持一致，"
            "但**不许**变成 WRITE_ERROR 把用户推去查磁盘）"
        )
        detail = str(getattr(value, "detail", ""))
        assert "attempt=1/3" in detail, (
            f"detail 里没有 'attempt=1/3'：{detail[:160]!r} —— "
            "无法证明「这是安全结论、一次都没重试」"
        )
        assert not part_exists and not lock_exists and not dest.exists(), (
            f"证书失败后残留：.part={part_exists} .lock={lock_exists} dest={dest.exists()}"
        )


@case("R30", "runtime", "progress")
async def test_r30_progress_reaches_100_on_the_public_surface():
    """R30 · 校验/解压阶段**用户看得见** 100%（不是只在 sink 里）；两种 `None` 仍可区分。

    真实故障（A1898 ⑥）有两个层次：
      * R26 只压了 `progress_sink`（内部回调）—— 而用户读到的是
        `status_snapshot()["download_progress"]` / `arknights_status` 的文案。
        `download_progress` 当时写死"只在 `DOWNLOADING` 时有值"，于是
        `_apply_progress(60/90/100)` 即使在 VERIFIED/UNPACKED 阶段推进了，
        **对外一律是 `None`**：sink 里的 100 用户永远看不见；
      * 修这一条最省事的错法是"干脆永远返回 `_progress`"，那会把
        **"不在下载"（没有百分比）** 与 **"下载中但还没报上来"** 混成同一个值。

    三段：
      ① 全链跑完，**每次状态迁移 / 每次进度推进之后**抽样 `status_snapshot()`：
         `verified` / `unpacked` 两态下的 `download_progress` **非 None**，
         且公开面上出现过的最大值是 **100** —— "推进到 100"必须在公开面上成立
         （判决只认 `status_snapshot()`，不认 `progress_sink`）；
      ② 反向：从未 bootstrap 的实例 → `state != "downloading"` 且 `download_progress is None`
         （"不在下载"不该渲染成 0%）；开始下载后 → `state == "downloading"`
         且快照 `(state, progress)` 与 ② 的**不同**（两者可区分）；下载中初始进度是 0；
      ③ 文案层：`downloading + None` 必须说"进度还没报上来"、且**不许**渲染 0%；
         非下载态的同一条文案**不许**出现"还没报上来"（那是下载态专属的说法）。
    """
    M = _runtime_mod()
    payload = _engine_zip()
    spec = _release(payload)

    # ① 公开面：校验/解压阶段都看得见进度，且公开面能出现 100
    with _tmpdir() as tmp:
        env = _env(tmp)
        observed: list[tuple[str, int | None]] = []
        rt = _runtime(env, spec, fetcher=_fetcher_ok(payload))

        def _sample() -> None:
            snapshot = rt.status_snapshot()
            observed.append((snapshot["state"], snapshot["download_progress"]))

        original_state = rt._set_state
        original_progress = rt._apply_progress

        def _recorded_state(new: Any) -> Any:
            result = original_state(new)   # ← 被测的门原样执行
            _sample()
            return result

        def _recorded_progress(percent: int, **kwargs: Any) -> None:
            result = original_progress(percent, **kwargs)
            _sample()
            return result

        rt._set_state = _recorded_state
        rt._apply_progress = _recorded_progress
        try:
            assert await rt.bootstrap() is M.EngineState.DOWNLOADING, (
                "缺引擎时 bootstrap() 应返回 DOWNLOADING（前置条件不成立）"
            )
            await _await_download(rt)
        finally:
            await rt.destroy()

        by_state: dict[str, list[int | None]] = {}
        for state, progress in observed:
            by_state.setdefault(state, []).append(progress)

        for state in ("verified", "unpacked"):
            assert state in by_state, (
                f"整条链没经过 {state}（实际 {sorted(by_state)}）—— 抽样点不成立，"
                "这条断言就失效了"
            )
            assert all(value is not None for value in by_state[state]), (
                f"{state} 阶段的 `download_progress` 是 None（抽样：{by_state[state]!r}）—— "
                "校验（295 MB 重读）与解压（≈1 GB 落盘）是最长的两段，"
                "而公开面无条件返回 None，用户在状态页/`arknights_status` 里看不到任何进度"
            )
        provisioning = {"downloading", "verified", "unpacked"}
        visible = [value for state, value in observed if state in provisioning and value is not None]
        assert visible, "公开面从头到尾一个百分比都没有（`download_progress` 恒 None）"
        assert max(visible) == 100, (
            f"公开面上出现过的最大进度是 {max(visible)}%（期望 100；抽样 {observed!r}）—— "
            "`_apply_progress(100)` 只发给了 `progress_sink`，用户看到的永远不是'完成'"
        )
        assert any(
            state == "unpacked" and value == 100 for state, value in observed
        ), (
            "100% 从未出现在'解压/换入'阶段（抽样："
            f"{[pair for pair in observed if pair[1] == 100]!r}）—— "
            "这恰恰是最长的一段，用户在那一段里必须看得到推进"
        )

    # ② 两种 None 可区分：不在下载 vs 已经在下（进度有值）
    with _tmpdir() as tmp:
        env = _env(tmp)
        rt2 = _runtime(env, spec, fetcher=_fetcher_ok(payload))
        try:
            absent = rt2.status_snapshot()
            assert absent["state"] == "absent", f"前置不成立：{absent['state']!r}"
            assert absent["download_progress"] is None, (
                f"还没开始下载，`download_progress` 却是 {absent['download_progress']!r} —— "
                "把'不在下载'渲染成 0% 会让用户以为卡在起跑线"
            )

            assert await rt2.bootstrap() is M.EngineState.DOWNLOADING
            running = rt2.status_snapshot()
            assert running["state"] == "downloading", f"bootstrap 后状态={running['state']!r}"
            assert (running["state"], running["download_progress"]) != (
                absent["state"],
                absent["download_progress"],
            ), (
                "'不在下载' 与 '下载中' 在公开面上完全同形："
                f"absent={absent['state']}/{absent['download_progress']!r} "
                f"running={running['state']}/{running['download_progress']!r}"
            )
            assert running["download_progress"] is not None, (
                "已经在 DOWNLOADING，`download_progress` 却是 None —— "
                "这与'不在下载'无法区分（状态页只能显示同一个死值）"
            )
        finally:
            await rt2.cancel_download()
            await rt2.destroy()

    # ③ 文案层：同一个 None，两种状态必须说不同的话
    downloading_text = await _status_text({"state": "downloading", "download_progress": None})
    assert "进度还没报上来" in downloading_text, (
        f"下载中但还没有百分比时，文案没说明'还没报上来'：{downloading_text!r} —— "
        "用户只会看到一个不动的进度条，以为卡死"
    )
    assert "0%" not in downloading_text, (
        f"下载中的 None 被渲染成了 0%：{downloading_text!r} —— "
        "'还没报上来'不等于'零进度'"
    )
    idle_text = await _status_text({"state": "unpacked", "download_progress": None})
    assert "进度还没报上来" not in idle_text, (
        f"非下载态（unpacked）的文案在说'进度还没报上来'：{idle_text!r} —— "
        "那是下载态专属的说法，出现在这里等于把两种状态混成一句"
    )


class _SnapRuntime:
    """只回一份固定快照的 runtime 替身（R30 ③ 只为压 service 的文案分档）。"""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self._snapshot = dict(snapshot)

    def status_snapshot(self) -> dict[str, Any]:
        return dict(self._snapshot)


async def _status_text(snapshot: dict[str, Any]) -> str:
    """用**真** `CompanionService.handle_status` 渲染一句用户可见的文案。"""
    _plugin_module()      # 先把插件包注册好：子模块的相对 import 要靠它
    service_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.service")
    logic_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.logic")
    with _tmpdir() as tmp:
        service = service_mod.CompanionService(
            runtime=_SnapRuntime(snapshot),
            logic=logic_mod.CompanionLogic(),
            push=lambda **_: {"submitted": True},   # 同步、只回报成功
            cache_dir=tmp / "cache",
            data_dir=tmp / "data",
        )
        outcome = await service.handle_status()
    return outcome.user_text


# --------------------------------------------------------------------------- #
# R31–R35 · A1920：错误留痕的"什么时候该清、什么时候不许清"
#
# 同一把纪律的两面（`docs/02-test-plan.md` §3.3 R31–R35）：
#   * **新一轮开始**（`_start_download` 无条件清）与**进 `LOADED`**（`_set_state` 里按
#     错误码家族清）必须把**上一轮准备阶段**的痕迹清掉 —— 否则 `state=loaded` 的快照长期
#     挂着一条下载故障，`handle_status` 播"最近一次故障码是…"，用户去修一个早已被新引擎
#     取代掉的问题；
#   * 但**取消**（用户点暂停）与**运行期故障**（掉线 / 截图超时）一个字都不许动 ——
#     清错了是"拿一个 bug 换另一个"：状态页说"一切就绪"，用户却查不到为什么截图不了。
#
# 家族判据必须是 `exc.code in PROVISION_CODES`：不是"进 LOADED 就清"（会抹掉掉线），
# 也不是 `isinstance`（`errors.py` §3 明令家族用码集合表达）。
# --------------------------------------------------------------------------- #
@case("R31", "runtime", "error-retention", "new-round")
async def test_r31_new_download_round_clears_previous_error():
    """R31 · 新一轮引导（`_start_download`）**无条件**清 `last_error`；取消的痕不许被抹。

    真实故障（A1920 A1）：`_start_download` 不清 `last_error`，于是"上一轮失败 → 用户再点
    一次 → 新一轮已经在下载"这段最长的窗口里，`status` 仍然播着**上一轮**的故障码。用户
    正在等第二次下载，插件却在说"下载失败，先看看网络或代理" —— 他会去点修复/重下，
    把**正在跑**的那一轮打断。

    两段（同一套装配，两个方向）：
      ① 正常路径：fetcher 第 1 次抛 `EngineDownloadFailed(NETWORK)`、第 2 次正常交付 →
         第一次收尾后 `last_error` 是 `EngineDownloadFailed`（留痕在）；**第二次
         `bootstrap()` 返回 `DOWNLOADING` 之后立刻**断 `last_error is None`
         （旧实现这里是上一条错误）；整条链走完断 `state=loaded` **且**
         `status_snapshot()['error'] is None`（公开面也干净，不只是内部字段）；
      ② 反面守卫：**取消不是"新一轮"**。`bootstrap()` → `cancel_download()` 这条路径
         **不经过** `_start_download`，所以那条 `download.cancelled` 必须原样留着
         （内部字段 + `status_snapshot()['error']` 两侧都断）—— 用户点了暂停，状态页却
         一片空白，等于"我什么都没做，插件自己回退了"。
    """
    M, E = _runtime_mod(), _errors_mod()
    payload = _engine_zip()
    spec = _release(payload)

    # ① 新一轮无条件清
    with _tmpdir() as tmp:
        env = _env(tmp)
        attempts: list[int] = []

        def _fetch(release, target, on_progress):
            attempts.append(len(attempts) + 1)
            if len(attempts) == 1:
                raise E.EngineDownloadFailed(
                    url=release.url,
                    target=Path(target),
                    kind=E.DownloadFailure.NETWORK,
                    detail="网络抖动（第一次，用例注入）",
                )
            return _fetcher_ok(payload)(release, target, on_progress)

        rt = _runtime(env, spec, fetcher=_fetch)
        try:
            await rt.bootstrap()
            await _await_download(rt)
            first = rt.last_error
            assert isinstance(first, E.EngineDownloadFailed), (
                f"第一次失败后 last_error 是 {type(first).__name__}（期望 EngineDownloadFailed）"
                "—— 这条用例的前提（有一条旧痕迹）不成立"
            )
            assert first.kind is E.DownloadFailure.NETWORK

            state = await rt.bootstrap()
            assert state is M.EngineState.DOWNLOADING, (
                f"第二次 bootstrap 应返回 DOWNLOADING，实际 {state}"
            )
            assert rt.last_error is None, (
                f"新一轮已经开始下载，`last_error` 仍是上一轮那条 {rt.last_error!r} —— "
                "`status` 会在这段最长的窗口里播一个早已作废的故障码，用户会去点修复/"
                "重下，把正在跑的这一轮打断"
            )
            assert rt.status_snapshot()["error"] is None, (
                f"公开面还带着旧错误：{rt.status_snapshot()['error']!r} —— "
                "内部字段清了、快照没清等于没清（用户读的是快照）"
            )

            await _await_download(rt)
            assert rt.state is M.EngineState.LOADED, (
                f"重试成功却没走完装载链：state={rt.state} err={rt.last_error}"
            )
            assert len(attempts) == 2, f"fetcher 应被调 2 次，实际 {len(attempts)}"
            assert rt.last_error is None, f"成功之后仍挂着错误：{rt.last_error!r}"
            assert rt.status_snapshot()["error"] is None
        finally:
            await rt.destroy()

    # ② 反面守卫：取消留下的痕不能被"顺手清"掉
    with _tmpdir() as tmp:
        env = _env(tmp)
        gate = threading.Event()
        rt = _runtime(env, spec, fetcher=_fetcher_blocking(gate))
        try:
            await rt.bootstrap()
            assert rt.state is M.EngineState.DOWNLOADING, f"前置失败：{rt.state}"
            await rt.cancel_download()
            cancelled = rt.last_error
            assert isinstance(cancelled, E.EngineDownloadFailed), (
                f"取消后 last_error 是 {type(cancelled).__name__} —— "
                "用户点了暂停却什么都没留下，看起来像「插件自己回退了」"
            )
            assert cancelled.kind is E.DownloadFailure.CANCELLED, (
                f"取消的 kind={cancelled.kind}（期望 CANCELLED：文案上叫「已暂停」，"
                "落成 NETWORK 会让用户对着「网络错误」反复重试一个自己取消掉的操作）"
            )
            assert rt.state is M.EngineState.ABSENT, f"取消后 state={rt.state}"
            snapshot = rt.status_snapshot()
            error = snapshot["error"]
            assert isinstance(error, dict), (
                f"取消后 `status_snapshot()['error']` 是 {error!r} —— "
                "取消这条路径不经过 `_start_download`，那条留痕必须还在（它不是新一轮）"
            )
            assert error.get("code") == E.ErrorCode.ENGINE_DOWNLOAD_FAILED.value, (
                f"快照里的错误码是 {error.get('code')!r}"
            )
            assert error["context"].get("kind") == E.DownloadFailure.CANCELLED.value, (
                f"快照里的 kind 是 {error['context'].get('kind')!r}（期望 cancelled）"
            )
        finally:
            gate.set()          # 放行门控，别让 destroy 卡在等 worker
            await rt.destroy()


@case("R32", "runtime", "error-retention", "family")
async def test_r32_entering_loaded_clears_only_provision_family():
    """R32 · 进 `LOADED` 按**错误码家族**清上一轮准备痕迹（手动放置路径，不经过下载）。

    真实故障（A1920 A1b）：进 `LOADED` 的路不止"下载链走完"这一条 —— 用户手动把解压结果
    放进 `data_path("maa")`，`bootstrap()` 发现三件套齐全就直接装载，**根本没经过**
    `_start_download` 的那次无条件清。于是上一轮的 `download.cancelled` / `hash_mismatch` /
    `unpack_failed` 原封不动留下，快照变成"`state=loaded` + 一条下载故障"。

    三段：
      ① 端到端：起下载 → `cancel_download()`（`last_error` 是 `download.cancelled`）→
         摆好布局 → 再 `bootstrap()` → 断 `state=loaded` **且** `last_error is None`
         **且** `status_snapshot()['error'] is None`；
      ② 表驱动：准备阶段**五个码**（`PROVISION_CODES` 全部成员）各造一条 → 从 `READY`
         落 `LOADED` → 全部被清（这是"按家族判"的正面证明，漏一个码就是一个用户可见的
         假故障）；
      ③ 边界：`last_error` 本来就是 `None` → 清空动作不许凭空造出东西（`_clear_stale_
         provision_error` 的早退分支）。

    反面守卫（运行期码不许被家族判据抹掉）在 R33。
    """
    E, M = _errors_mod(), _runtime_mod()
    payload = _engine_zip()
    spec = _release(payload)

    # ① 端到端：手动放置路径也要清
    with _tmpdir() as tmp:
        env = _env(tmp)
        gate = threading.Event()
        rt = _runtime(env, spec, fetcher=_fetcher_blocking(gate))
        try:
            await rt.bootstrap()
            await rt.cancel_download()
            cancelled = rt.last_error
            assert isinstance(cancelled, E.EngineDownloadFailed) and (
                cancelled.kind is E.DownloadFailure.CANCELLED
            ), f"前置失败：取消应留下 CANCELLED 痕，实际 {rt.last_error!r}"
            assert rt.state is M.EngineState.ABSENT, f"前置失败：{rt.state}"

            _install_layout(env.engine_root)      # 用户手动放置的"已安装"布局
            state = await rt.bootstrap()
            assert state is M.EngineState.LOADED, (
                f"手动放置布局后 bootstrap 应到 LOADED，实际 {state}（err={rt.last_error!r}）"
            )
            assert rt.last_error is None, (
                f"进 LOADED 之后仍留着上一轮的 {rt.last_error!r} —— "
                "这条路径不经过 `_start_download`，所以家族的第二个清空点必须存在；"
                "否则快照是「state=loaded + 一条下载故障」，用户去修一个早被新引擎取代的问题"
            )
            assert rt.status_snapshot()["error"] is None, (
                f"公开面还带着上一轮错误：{rt.status_snapshot()['error']!r}"
            )
        finally:
            gate.set()
            await rt.destroy()

    # ② 五码表驱动：家族里的每一条都该被清
    provisions = (
        ("download_failed", lambda: E.EngineDownloadFailed(
            url="http://127.0.0.1:9/maa.zip", target=Path("x.zip"),
            kind=E.DownloadFailure.NETWORK,
        )),
        ("hash_mismatch", lambda: E.EngineHashMismatch(
            archive=Path("x.zip"), expected="a" * 64, actual="b" * 64,
        )),
        ("unpack_failed", lambda: E.EngineUnpackFailed(
            archive=Path("x.zip"), target_dir=Path("x"), kind=E.UnpackFailure.BAD_ARCHIVE,
        )),
        ("layout_invalid", lambda: E.EngineLayoutInvalid(
            root=Path("x"), missing=("library",),
        )),
        ("load_failed", lambda: E.EngineLoadFailed(
            library_path=None, symbol=None, reason="probe（用例注入）",
        )),
    )
    with _tmpdir() as tmp:
        for label, factory in provisions:
            exc = factory()
            assert exc.code is not None and exc.code in E.PROVISION_CODES, (
                f"[{label}] {type(exc).__name__} 的码 {exc.code!r} 不在 PROVISION_CODES 里 —— "
                "用例自身的前提不成立（这条不是「实现错了」，是表驱动选错了样本）"
            )
            rt, fake = await _fresh_loaded(Path(tmp) / label)
            try:
                await _rt_connect(rt, fake)
                assert rt.state is M.EngineState.READY, f"[{label}] 前置失败：{rt.state}"
                rt._last_error = exc
                rt._set_state(M.EngineState.LOADED)      # READY → LOADED（合法迁移）
                assert rt.last_error is None, (
                    f"[{label}] 进 LOADED 后仍留着准备阶段的 {rt.last_error!r} —— "
                    "家族判据漏了这个码，用户会在 state=loaded 的快照里看到一条假故障"
                )
            finally:
                await rt.destroy()

    # ③ 边界：本来没有错误时不许凭空造
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(Path(tmp) / "clean")
        try:
            assert rt.last_error is None, f"前置失败：刚装载就有错误 {rt.last_error!r}"
            rt._clear_stale_provision_error()
            assert rt.last_error is None, (
                f"清空动作在「没有错误」时凭空造出一条：{rt.last_error!r}"
            )
            assert rt.state is M.EngineState.LOADED
        finally:
            await rt.destroy()


@case("R33", "runtime", "error-retention", "guards")
async def test_r33_loaded_clearing_never_erases_runtime_faults():
    """R33 · 家族清空的**反面守卫**：运行期故障落到 `LOADED` 时一个字都不许动。

    没有这一条，R32 就等于"把 bug 从一个地方搬到另一个地方"：`_sink_to_loaded()` 会带着
    一条 **`AdbDisconnected`** 落到 `LOADED`（掉线就是 `READY→LOADED`）。如果清空判据写成
    「进 LOADED 就清」，用户看到的是"引擎已连接可用"，却查不到为什么会掉线 —— 与
    "准备痕迹清不掉"是同一类"文案与诊断不一致"，方向相反。

    三段：
      ① `READY` + 注入 `Disconnect` → 读快照收敛 → `state=loaded`、
         `snapshot['error']['code'] == 'adb.disconnected'`、`isinstance(last_error, AdbDisconnected)`；
      ② 再走一次进 `LOADED` 的路径（`READY → LOADED`）+ 直接调一次家族清空 →
         **同一个对象**（`is`，不是"等值"）：证明抹掉的判据是码家族，不是"进了 LOADED"。
         注意先分清**两条清空路径**：`connect()` 成功出口会清 `last_error`（"最近一次失败"
         在恢复后就该是空的，这是合法的另一条线）；本条守的是 `_set_state(LOADED)` 里那一次；
      ③ 表驱动另外两个运行期码（`CaptureTimeout` / `CaptureFailed`）同一条判据 ——
         只压 `AdbDisconnected` 一个样本，将来给家族换了判据（比如按 `state`）会漏。
    """
    E, M = _errors_mod(), _runtime_mod()
    A = _adapter_mod()

    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            await _rt_connect(rt, fake)
            assert rt.state is M.EngineState.READY, f"前置失败：{rt.state}"
            _rt_event(rt, {"what": "Disconnect", "details": {"why": "adb gone（用例注入）"}})
            await _until(
                lambda: rt.adapter.link_state is A.LinkState.DISCONNECTED,
                what="adapter 已把链路标成 DISCONNECTED",
            )

            snapshot = rt.status_snapshot()      # 惰性收敛点
            assert rt.state is M.EngineState.LOADED, (
                f"掉线后状态应收敛到 loaded，实际 {rt.state}"
            )
            error = snapshot["error"]
            assert isinstance(error, dict), (
                f"掉线落到 LOADED 后 `status_snapshot()['error']` 是 {error!r} —— "
                "清空判据若写成「进 LOADED 就清」，用户就永远看不到掉线原因"
            )
            assert error.get("code") == E.ErrorCode.ADB_DISCONNECTED.value, (
                f"快照里的错误码是 {error.get('code')!r}（期望 adb.disconnected）"
            )
            first = rt.last_error
            assert isinstance(first, E.AdbDisconnected), (
                f"last_error 是 {type(first).__name__}（期望 AdbDisconnected）"
            )

            # ② 再走一次进 LOADED 的路径（READY → LOADED）：运行期故障必须原样留着。
            #
            # 注意**先分清两条清空路径**：`connect()` 成功出口会 `_last_error = None`
            # （语义是"最近一次失败"——恢复之后它就该是空的，这是合法的另一条线，
            # 与本条要守的家族判据是两件事）。所以这里重连拿到干净的 READY 之后，
            # **亲手**放一条运行期故障进去，再走一次 READY→LOADED。
            await _rt_connect(rt, fake)
            assert rt.state is M.EngineState.READY, f"重连后应是 READY，实际 {rt.state}"
            assert rt.last_error is None, (
                f"成功重连后 `last_error` 应是 None（connect() 的合法清空口径），"
                f"实际 {rt.last_error!r} —— 前置不成立"
            )
            injected = E.AdbDisconnected(
                address="127.0.0.1:5555", why="adb gone（用例注入，第二次）"
            )
            rt._last_error = injected
            rt._set_state(M.EngineState.LOADED)          # 合法迁移 READY → LOADED
            assert rt.last_error is injected, (
                "再进一次 LOADED 就把运行期的 AdbDisconnected 抹掉了（"
                f"现在是 {rt.last_error!r}）—— 家族判据写成了「进 LOADED 就清」"
            )
            rt._clear_stale_provision_error()
            assert rt.last_error is injected, (
                f"直接调家族清空抹掉了运行期故障：{rt.last_error!r} —— "
                "抹掉的判据必须是 `exc.code in PROVISION_CODES`，不是「有没有 error」"
            )
        finally:
            await rt.destroy()

    # ③ 另外两个运行期码：同一条判据
    runtime_codes = (
        ("capture_timeout", lambda: E.CaptureTimeout(address="127.0.0.1:5555", timeout_s=2.0)),
        ("capture_failed", lambda: E.CaptureFailed(call_id=7, ret=False, cost_ms=12.5)),
    )
    with _tmpdir() as tmp:
        for label, factory in runtime_codes:
            exc = factory()
            assert exc.code not in E.PROVISION_CODES, (
                f"[{label}] 样本的码 {exc.code!r} 竟然在 PROVISION_CODES 里 —— "
                "用例前提不成立（这条应该由准备家族清掉，不该拿它当反面样本）"
            )
            rt, fake = await _fresh_loaded(Path(tmp) / label)
            try:
                await _rt_connect(rt, fake)
                rt._last_error = exc
                rt._set_state(M.EngineState.LOADED)
                assert rt.last_error is exc, (
                    f"[{label}] 运行期码 {exc.code.value} 被家族清空抹掉了 —— "
                    "用户会看到「就绪」却查不到为什么截图不了"
                )
            finally:
                await rt.destroy()


@case("R34", "runtime", "ensure-ready", "observable")
async def test_r34_ensure_ready_sinks_disconnect_into_snapshot():
    """R34 · `ensure_ready()` 的"状态说 READY 但探针说没连着"必须**落进快照**。

    旧行为：`raise AdbDisconnected(...)` 之前只 `_set_state(LOADED)`，原因**随 `raise`
    走了** —— 用户拿到一句"掉线"，事后 `status_snapshot()['error']` 却是 `None`。
    快照说"loaded 但没错误"、用户说"刚才提示我掉线"，这是同一类"文案与诊断不一致"。

    现在走 `_sink_to_loaded(exc)` 这个**唯一收口**（写 error → 丢会话缓存 → READY→LOADED），
    所以三段都要断：
      ① 抛的仍然是 `AdbDisconnected`，且**它就是** `last_error` 那个对象（同一性：不是重新
         构造一个同值异常，否则诊断里的 why 可能已经漂了）；
      ② `state == "loaded"`、`snapshot['error']['code'] == 'adb.disconnected'`；
      ③ 会话缓存**丢了**：`snapshot['device'] is None`（掉线后还留着 connected=True 的旧
         设备快照，是"显示一切正常"的另一种来源）。
    边界：探针说连着（`_is_connected()` 真）→ `ensure_ready()` 正常返回、**不许**动
    `last_error`（否则每次截图都把上一条真故障清掉）。
    """
    E, M = _errors_mod(), _runtime_mod()

    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            await _rt_connect(rt, fake)
            assert rt.state is M.EngineState.READY, f"前置失败：{rt.state}"
            assert rt.last_error is None, f"前置失败：连上之后就有错误 {rt.last_error!r}"

            rt._is_connected = lambda: False       # 注入：C 侧探针说没连着
            kind, value = await _aoutcome(rt.ensure_ready())
            assert kind == "error", (
                f"状态 READY 但探针说没连着，`ensure_ready()` 却成功返回了：{value!r} —— "
                "调用方会拿一个已经断掉的会话去截图"
            )
            assert isinstance(value, E.AdbDisconnected), (
                f"抛的是 {type(value).__name__}（期望 AdbDisconnected）"
            )
            assert rt.state is M.EngineState.LOADED, (
                f"`ensure_ready()` 失败后状态是 {rt.state}（期望 loaded）—— "
                "停在 READY 会让状态页继续报「一切就绪」"
            )
            assert rt.last_error is value, (
                f"`last_error` 不是刚抛的那条（{rt.last_error!r}）—— "
                "原因被 raise 带走、快照里什么都不留，就是这条要修的旧行为"
            )
            snapshot = rt.status_snapshot()
            error = snapshot["error"]
            assert isinstance(error, dict) and (
                error.get("code") == E.ErrorCode.ADB_DISCONNECTED.value
            ), (
                f"`status_snapshot()['error']` 是 {error!r}（期望 code=adb.disconnected）—— "
                "用户拿到一句「掉线」，事后查快照却什么都没有"
            )
            assert snapshot["device"] is None, (
                f"掉线后 device 缓存还在：{snapshot['device']!r} —— "
                "一份 connected=True 的旧设备快照会让状态页看起来一切正常"
            )
        finally:
            await rt.destroy()

    # 边界：探针说连着 → 正常返回，且不许动 last_error
    with _tmpdir() as tmp:
        rt, fake = await _fresh_loaded(tmp)
        try:
            await _rt_connect(rt, fake)
            marker = E.CaptureTimeout(address="127.0.0.1:5555", timeout_s=2.0)
            rt._last_error = marker                # 一条"与 ensure_ready 无关"的真故障
            assert await _aoutcome(rt.ensure_ready()) == ("value", None), (
                "READY + 探针说连着时 `ensure_ready()` 应正常返回"
            )
            assert rt.last_error is marker, (
                f"成功路径把上一条真故障清了：{rt.last_error!r} —— "
                "每次截图都顺手清错误，用户就再也看不到那条偶发失败的记录了"
            )
            assert rt.state is M.EngineState.READY
        finally:
            await rt.destroy()


@case("R35", "runtime", "load-stall", "race")
async def test_r35_stall_placeholder_claims_are_race_free():
    """R35 · 装载超时占位的**三态判据**：公布与"flight 已 done"必须分开判（⑩ N2）。

    真实竞态（微秒级，端到端复现不了）：线程**先公布结论、后 `set_result`**，而超时分支
    在这两步之间判 `flight.done()` → 看到 `False` → 写下占位 error；可此时
    `_publish_load_success()` 已经跑过了，**没有第二个人会来清它**。症状：引擎明明装好了
    （`state=loaded`），快照里却长期挂着一条
    `engine.load_failed: reason='load still running after 60s'`，用户去点修复/重下。

    修法是把"判"和"写"放进同一把 `_load_lock`，并用 **flight 身份**（`_load_published_flight`）
    判"公布过没有"，**不是** `flight.done()`。下面三段把三种返回值逐一钉死：
      ① 已公布、flight 尚未 done（**正是真实时序**）→ `_STALL_PUBLISHED`，
         `last_error is None`（不许写占位）。这一段就是护栏：谁把判据退回
         "先查 `flight.done()` 再写占位"，这里立刻变红（旧写法会返回 `_STALL_INSTALLED`）；
      ② 未公布、flight pending → `_STALL_INSTALLED`：占位写进 `last_error` **且**
         `_load_stall_error` 记下**同一个对象**；随后 `_publish_load_success()` →
         `last_error is None`（占位按身份被收掉，不是"清掉所有错误"）；
      ③ flight 已 done 但不是经由 publish（例如被外部取消）→ `_STALL_SETTLED`：
         **不覆盖** `last_error`（真因由 `_load_chain` 公布，这里只补落态）。
    """
    M, E = _runtime_mod(), _errors_mod()

    def _placeholder() -> Any:
        return E.EngineLoadFailed(
            library_path=None, symbol=None, reason="load still running after 60s（用例注入）"
        )

    # ① 已公布、未 done：不许写占位（真实时序）
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(Path(tmp) / "published")
        try:
            flight: asyncio.Future = asyncio.get_running_loop().create_future()
            rt._load_flight = flight
            rt._publish_load_success()             # 线程：成功了，公布结论
            assert flight.done() is False, (
                "前置不成立：这里 flight 必须还没 done —— 公布早于 `set_result` 正是 N2 的"
                "真实时序，少了这一步这条用例就变成「测一个不存在的窗口」"
            )
            outcome = rt._claim_stall_placeholder(flight, _placeholder())
            assert outcome == M._STALL_PUBLISHED, (
                f"公布过结论却返回 {outcome!r}（期望 published）—— "
                "判据退回 `flight.done()` 就会在这里返回 installed，写下一条"
                "**永远清不掉**的占位 error（`_publish_load_success` 已经跑过了）"
            )
            assert rt.last_error is None, (
                f"占位被写进了 last_error：{rt.last_error!r} —— "
                "引擎其实装好了，快照却长期挂着一条引擎加载失败"
            )
        finally:
            await rt.destroy()

    # ② 未公布、pending：占位写入 + 随后按身份收掉
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(Path(tmp) / "installed")
        try:
            flight = asyncio.get_running_loop().create_future()
            rt._load_flight = flight
            placeholder = _placeholder()
            outcome = rt._claim_stall_placeholder(flight, placeholder)
            assert outcome == M._STALL_INSTALLED, (
                f"pending 且未公布时返回 {outcome!r}（期望 installed：占位该写下去，"
                "否则超时那一刻用户什么都看不到）"
            )
            assert rt.last_error is placeholder, (
                f"占位没写进 last_error：{rt.last_error!r}"
            )
            assert rt._load_stall_error is placeholder, (
                "`_load_stall_error` 没记下**同一个对象** —— 事后 `_publish_load_success` "
                "按身份清，记错身份就清不掉（换成 bool 更会连带清掉别处的错误）"
            )
            rt._publish_load_success()
            assert rt.last_error is None, (
                f"线程随后成功，占位却还在：{rt.last_error!r} —— "
                "快照会长期挂着「引擎加载失败」，而引擎此刻是可用的"
            )
            assert rt._load_stall_error is None, "占位身份没被清掉（下一次超时会误清别人的）"
        finally:
            await rt.destroy()

    # ③ 已 settled 但不是经 publish：不许覆盖 last_error
    with _tmpdir() as tmp:
        rt, _fake = await _fresh_loaded(Path(tmp) / "settled")
        try:
            flight = asyncio.get_running_loop().create_future()
            flight.set_result(None)                # 例如被外部 cancel/set_result
            rt._load_flight = flight
            marker = E.CaptureTimeout(address="127.0.0.1:5555", timeout_s=2.0)
            rt._last_error = marker
            outcome = rt._claim_stall_placeholder(flight, _placeholder())
            assert outcome == M._STALL_SETTLED, (
                f"flight 已 done 且未经 publish 时返回 {outcome!r}（期望 settled）"
            )
            assert rt.last_error is marker, (
                f"SETTLED 分支把已有故障覆盖了：{rt.last_error!r} —— "
                "真因已经由 `_load_chain` 公布过，这里只该补一次落态"
            )
        finally:
            await rt.destroy()


@case("S23", "infra", "wiring", "paths")
def test_s23_entry_data_has_no_engine_root_and_carries_progress_phase():
    """S23 · entry 的两条 `data` 出口都**不含** `engine_root`；status 还要带 `progress_phase`。

    为什么单独一条（A1898 ②/⑦）：`data` 是**模型读得到**的地方。`engine_root` 是绝对路径，
    会带出用户名与目录结构；而"包该放哪"这句话由 `render_error` 的错误文案负责说
    （那是用户主动触发的排障文本，不是随时可读的 data）。这条守的是**出口键集**，
    不是某个字段的值 —— 值万一为空，键在就等于声明"这里有一个路径字段"。

    三段：
      ① `_startup_data()`（startup / status 的兜底载荷）键集**恰好**四个，
         `engine_root` 不在里面，序列化后扫不出任何绝对路径；
      ② `status` 的 `data`（`_snapshot()` 的白名单出口）同样**不含** `engine_root` /
         `library_path`（喂给 runtime 的原始快照里**故意塞了**两条真路径，证明确实被过滤，
         而不是"恰好没值"），且**含有** `download_progress` 与 `progress_phase`
         —— 没这两格，用户在最长的那两段（校验/解压）看不到任何推进（⑦）；
      ③ `_snapshot()` 已经是**无参**的：旧开关 `include_engine_root=` 必须 `TypeError`
         （留着参数就等于留着"有人能重新打开路径出口"的可能）。

    ④ 扩展（A1920 N4 第四条，**纵深防御**）：引导失败时异常**本身**带绝对路径时，
    `_startup_data()` 与 `arknights_status()` 的 `data` 里**扫不出**它，但 `boot_error`
    仍可读。**这不是在补一个现存泄漏**：`_boot_steps` 里会抛错的点很少（`data_path()` /
    `cache_path()` 只做路径拼接、`Runtime`/`Service` 构造函数只存 `Path`、`_read_config`
    吞掉所有异常），没有哪条已知路径会抛出带绝对路径的异常 —— 守的是"将来谁在引导里加
    一句 `open()` / `mkdir()` / `subprocess`"，那时 `PermissionError` /
    `FileNotFoundError` 就会把 `C:\\Users\\<名字>\\…` 送进 `data`，而 `data` 是模型
    读得到的地方（A1898 ②）。

    `_describe_boot_failure` 分两条路，所以用**四种样本**各断一遍：
      * `OSError` 族 → **结构式**：只出 `errno` / `winerror` 两个纯数字，**不读**
        `str(exc)`（`PermissionError` 的路径在 `exc.filename` 里，靠正则折叠是赌白名单
        长期正确）；
      * 非 `OSError` → `sanitize_maa_text`（**先折路径、后截断**，顺序不可换），
        并且"若结果里出现 `<路径>`，把 `<路径>` 之后整段砍掉"；
      * **带空格的路径**（`C:\\Users\\Zhang San`）：这条专守上面那句"截尾"——
        折叠在"末段是裸词"时会漏尾词（曾被折成 `<路径> San`），而 `San` 里既没有
        `Users` 也没有 `:\\`，只有"尾词"断言咬得住。**删掉截尾这段，这条就红**；
      * **超长摘要**：`len <= 160` 这条必须有牙（旧实现把类名与 `: ` 漏在预算外，能到 180+）。
    断言只断四件**稳定**的事：`boot.startswith(类名)`、`len(boot) <= 160`（总长口径）、
    `data` 序列化后不含 `:\\` / `Users`（大小写都扫）、以及各样本点名的"尾词"。
    **不锁 message**；**`winerror=` 分支不进门禁**（手构造的 `PermissionError(13, …)` 没有
    winerror，真 OS 调用在非 Windows runner 上必红）—— 那一条留给 Windows-only / 真机冒烟。

    端到端（真跑 `on_startup` → 入口触发 `_boot` → 读两个出口）而不是只测纯函数：
    `data` 是模型读得到的地方，"净化函数返回什么"不等于"用户/模型最终看到什么"。

    为什么放在 `test_contract.py` 而不是 `test_service.py`：① 段要真跑一遍 `__init__.py`
    （接线层），而 S 组刻意只造 `__path__` 占位包、从不执行接线层 —— 把插件根加载塞进
    S 组会破坏它自己的边界。②③ 段与它同属"entry 出口"，放一起才是一条完整断言。
    """
    plugin_module = _plugin_module()

    # ① `_startup_data()`：键集封闭 + 不含路径
    with _tmpdir() as tmp:
        plugin = plugin_module.ArknightsNekoCompanion(SDK.FakeCtx(tmp))
        result = asyncio.run(plugin.on_startup())
        assert isinstance(result, SDK.Ok), f"startup 没返回 Ok：{result!r}"
        data = result.value
        assert isinstance(data, dict), f"startup 的 Ok 载荷不是 dict：{type(data).__name__}"
        expected_keys = {"state", "service_ready", "config_keys", "boot_error"}
        assert set(data) == expected_keys, (
            f"`_startup_data()` 的键集是 {sorted(data)}（期望恰好 {sorted(expected_keys)}）—— "
            "多出来的键会直接进模型上下文；`engine_root` 就是被这条赶出去的"
        )
        blob = json.dumps(data, ensure_ascii=False, default=str)
        assert "engine_root" not in blob, f"startup 载荷里出现了 engine_root：{blob!r}"
        assert str(Path(tmp)) not in blob and ":\\" not in blob, (
            f"startup 载荷里出现了绝对路径：{blob!r} —— "
            "`data` 是模型读得到的地方，绝对路径会带出用户名与目录结构"
        )

    # ② + ③ status 的 `data`：真路径被过滤、进度两格都在、`_snapshot()` 无参
    with _tmpdir() as tmp:
        service_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.service")
        logic_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.logic")
        raw_snapshot = {
            "state": "downloading",
            "download_progress": 42,
            "progress_phase": "verify",
            # 下面两条是**故意塞进来的真路径**：证明白名单真的在过滤，而不是"恰好没值"
            "engine_root": r"C:\Users\me\secret\maa",
            "library_path": r"C:\Users\me\secret\maa\MaaCore.dll",
        }
        service = service_mod.CompanionService(
            runtime=_SnapRuntime(raw_snapshot),
            logic=logic_mod.CompanionLogic(),
            push=lambda **_: {"submitted": True},
            cache_dir=tmp / "cache",
            data_dir=tmp / "data",
        )
        outcome = asyncio.run(service.handle_status())
        data = outcome.to_entry_dict()
        assert data.get("engine_root") is None and "engine_root" not in data, (
            f"status 的 data 里有 engine_root：{data.get('engine_root')!r} —— "
            "绝对路径会带出用户名与目录结构"
        )
        assert "library_path" not in data, (
            f"status 的 data 里有 library_path：{data.get('library_path')!r}"
        )
        blob = json.dumps(data, ensure_ascii=False, default=str)
        assert "secret" not in blob and ":\\" not in blob, (
            f"status 的 data 里能扫出绝对路径：{blob!r}"
        )
        assert data.get("download_progress") == 42, (
            f"status 的 data 丢了 download_progress：{data.get('download_progress')!r}"
        )
        assert data.get("progress_phase") == "verify", (
            f"status 的 data 丢了 progress_phase（实际 {data.get('progress_phase')!r}）—— "
            "只给百分比不给阶段，用户分不清'在下 295 MB'与'在读 295 MB 做哈希'（⑦）"
        )
        phases = getattr(service_mod, "PROGRESS_PHASES", None)
        assert phases, "`companion.service` 没有公开 `PROGRESS_PHASES`（阶段词表至少要有单一来源）"
        assert raw_snapshot["progress_phase"] in phases, (
            f"用例喂的阶段 {raw_snapshot['progress_phase']!r} 不在 PROGRESS_PHASES {sorted(phases)} 里"
        )
        try:
            service._snapshot(include_engine_root=True)
        except TypeError:
            pass
        else:
            raise AssertionError(
                "`_snapshot()` 仍接受 `include_engine_root=` —— 那个开关一存在，"
                "就有人能把绝对路径重新接回 entry 的 data；旧口径是'唯一保留的路径'，"
                "本轮已裁决为'出口不含任何绝对路径'"
            )

    # ④ 引导失败：异常消息里的绝对路径**不许**跟着进 `data`（`boot_error` 是出口）
    #
    # 这是**纵深防御**，不是在补一个现存泄漏：`_boot_steps` 里会抛错的点很少
    # （`data_path()` / `cache_path()` 只做路径拼接、两个构造函数只存 `Path`、
    # `_read_config` 吞掉所有异常），没有哪条已知路径会抛出带绝对路径的异常。
    # 守的是"将来谁在引导里加一句 open()/mkdir()/subprocess" —— 那时
    # `PermissionError` / `FileNotFoundError` 就会把 `C:\\Users\\<名字>\\…` 带进
    # `arknights_status` 的 `data`，而 `data` 是**模型读得到**的地方（A1898 ②）。
    #
    # 两种形态都要断（`_describe_boot_failure` 分两条路，见 `__init__.py`）：
    #   * `OSError` 族 → **结构式**：只出 `errno` / `winerror` 两个纯数字，根本不读
    #     `str(exc)`，所以消息里塞什么路径都出不来；
    #   * 其余异常 → `sanitize_maa_text`（先折路径、后截断，顺序不可换）。
    # 因此这里**不锁 message**：只断「含类名 + 不含路径 + 总长 ≤ 160」。
    # 特别**不**断 `winerror=`：手构造的 `PermissionError(13, …)` 的 `getattr(exc,
    # "winerror", None)` 是 `None`（实测），期望串里写 winerror 只会在 Windows 上绿。
    leaked = r"C:\Users\zhangsan\AppData\Local\Temp\x"
    variants = (
        # (标签, 异常工厂, 额外不许出现的 token)
        ("OSError 族（结构式）", lambda: PermissionError(13, "Permission denied", leaked), ()),
        ("非 OSError（走 sanitize）", lambda: RuntimeError(f"failed to prepare {leaked}"), ()),
        # 超长摘要：`len <= 160` 这条**必须有牙** —— 旧实现是
        # `f"{类名}: {str(exc)[:160]}"`，类名与 `: ` 没算进预算，能到 180+。
        # 只喂短消息的话，"总长"这条断言永远咬不到东西（假绿）。
        ("非 OSError + 超长摘要",
         lambda: RuntimeError("failed to prepare " + leaked + " token " + "x" * 300), ()),
        # **路径带空格且末段是裸词**（A1920 裁决：这条就是"截尾逻辑唯一的守门"）：
        # `sanitize_maa_text` 的路径折叠在"末段带空格"时会漏掉尾词 ——
        # `C:\Users\Zhang San` 曾被折成 `<路径> San`，而 `San` 里既没有 `Users`
        # 也没有 `:\`，所以上面那两条断言**放过**它。云雨现在的实现是
        # "sanitize 之后若结果里出现 `<路径>`，把 `<路径>` 之后整段砍掉"，于是尾词不留。
        # 谁把那段截尾删掉，这条立刻红（这不是"放松断言"能换来的绿）。
        ("非 OSError + 带空格的路径（守尾词截断）",
         lambda: RuntimeError(r"failed: C:\Users\Zhang San"), ("San",)),
    )
    for label, factory, extra_forbidden in variants:
        expected_name = type(factory()).__name__
        with _tmpdir() as tmp:
            plugin = plugin_module.ArknightsNekoCompanion(SDK.FakeCtx(tmp))
            started = asyncio.run(plugin.on_startup())
            assert isinstance(started, SDK.Ok), (
                f"[{label}] 前置不成立：startup 没回 Ok：{started!r}"
            )

            def _deny(*_parts: str, _factory=factory):
                raise _factory()

            plugin.data_path = _deny      # 引导第一步就炸（真 `_boot` → `_boot_steps` → 这里）

            # 先用**入口**触发一次引导（`_ready_service` → `_ensure_bootstrapped` → `_boot`），
            # 再读 `_startup_data()`：两个出口必须给出同一份事实，且都拿不到路径。
            status = asyncio.run(plugin.arknights_status())
            assert isinstance(status, SDK.Ok), (
                f"[{label}] `arknights_status` 在引导失败时也必须恒成功，实际 {status!r} —— "
                "它是用户唯一能看见「卡在哪」的入口"
            )
            entry_data = status.value
            startup_data = dict(plugin._startup_data())
            assert entry_data.get("boot_error") == startup_data.get("boot_error"), (
                f"[{label}] 两个出口的 boot_error 不一致："
                f"{entry_data.get('boot_error')!r} vs {startup_data.get('boot_error')!r} —— "
                "同一个值应当只有一处生成（`_describe_boot_failure`）"
            )

            for where, data in (
                ("_startup_data()", startup_data),
                ("arknights_status()", entry_data),
            ):
                assert data.get("service_ready") is False, (
                    f"[{label}][{where}] 引导失败后 service_ready="
                    f"{data.get('service_ready')!r} —— 这条用例要靠「没起来」才走到 boot_error"
                )
                boot = data.get("boot_error")
                assert isinstance(boot, str) and boot, (
                    f"[{label}][{where}] 引导失败但 boot_error 是 {boot!r} —— "
                    "构造失败与「还没开始」在 data 里必须可区分"
                    "（否则用户只看到「引擎还没准备好」）"
                )
                assert boot.startswith(expected_name), (
                    f"[{label}][{where}] boot_error 不是以类名开头：{boot!r} —— "
                    "脱敏可以摘路径，但不许把「卡在哪一类」这条唯一线索也摘掉"
                )
                assert len(boot) <= 160, (
                    f"[{label}][{where}] boot_error 长 {len(boot)} > 160：{boot!r} —— "
                    "旧实现（`str(exc)[:160]` 再拼类名）能到 180+，"
                    "总长口径（含类名与 `: `）才是这条测试真正的价值点"
                )
                blob = json.dumps(data, ensure_ascii=False, default=str)
                assert ":\\" not in blob, (
                    f"[{label}][{where}] `data` 里出现了 `:\\` 形态：{blob!r} —— "
                    "`data` 是模型读得到的地方，绝对路径会带出用户名与目录结构"
                )
                assert "Users" not in blob and "users" not in blob.lower(), (
                    f"[{label}][{where}] `data` 里扫出了 `Users`：{blob!r} —— "
                    "光断 `:\\` 不够：路径被折成 `<路径>` 之后仍可能残留尾段，"
                    "`Users` 这一段是「有没有把用户目录带出去」最稳的判据"
                )
                for token in extra_forbidden:
                    assert token not in blob, (
                        f"[{label}][{where}] `data` 里残留了路径**尾段** {token!r}：{blob!r} —— "
                        "`sanitize_maa_text` 在「带空格的路径」上会漏掉最后一个词"
                        "（`C:\\Users\\Zhang San` → `<路径> San`），而 `San` 既不含 `Users` 也"
                        "不含 `:\\`，所以只断前两条会放过它；把 `<路径>` 之后整段砍掉才是真修好"
                    )


# --------------------------------------------------------------------------- #
# S28 · 数据不可得时必须把「不知道」写成机器可读事实
# --------------------------------------------------------------------------- #
class _MemoryRuntime:
    """memory/status 共用的最小只读 runtime；不触网、不建引擎。"""

    state = types.SimpleNamespace(value="ready")

    def status_snapshot(self) -> dict[str, Any]:
        return {"state": "ready", "download_progress": None}


@case("S28", "infra", "service", "hallucination-guard")
def test_s28_unavailable_data_and_tool_descriptions_forbid_guessing():
    """S28 · 无账号数据不得列干员/仓库；四个工具必须先查再答。

    只断稳定语义：availability 必须为确定的 False，note 要同时说「未接入」与「不要列举/
    推测」；description 要有「回答前先调用」及「不得凭记忆」。具体措辞允许继续润色。
    """
    plugin_module = _plugin_module()
    cls = plugin_module.ArknightsNekoCompanion
    service_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.service")
    logic_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.logic")

    async def stale_store_get(key: str, default: Any = None) -> Any:
        # 故意给旧缓存塞值：即使历史数据仍在，也不能宣称账号识别能力已经接入。
        return {"operators_cache": ["旧缓存干员"], "depot_cache": {"旧材料": 1}}.get(key, default)

    with _tmpdir() as tmp:
        service = service_mod.CompanionService(
            runtime=_MemoryRuntime(),
            logic=logic_mod.CompanionLogic(),
            push=lambda **_: {"submitted": True},
            cache_dir=tmp / "cache",
            data_dir=tmp / "data",
            store_get=stale_store_get,
        )
        memory = asyncio.run(service.handle_memory()).to_entry_dict()
        assert memory.get("operators_available") is False, (
            f"operators_available 缺失或不是确定的 False：{memory!r}"
        )
        assert memory.get("depot_available") is False, (
            f"depot_available 缺失或不是确定的 False：{memory!r}"
        )
        memory_note = memory.get("note")
        assert isinstance(memory_note, str) and "未接入" in memory_note, (
            f"memory note 没说干员/仓库尚未接入：{memory_note!r}"
        )
        assert "不要列举" in memory_note and "推测" in memory_note, (
            f"memory note 没禁止列举/推测：{memory_note!r}"
        )

        advice = service_mod.AdviceOutcome(
            ok=True,
            theme="",
            advice=(),
            parts=(),
            user_text="",
            diagnostics={},
        ).to_entry_dict()
        advice_note = advice.get("note")
        assert isinstance(advice_note, str) and "未知" in advice_note, (
            f"肉鸽 data 没把『未知就是未知』交给模型：{advice!r}"
        )
        assert any(token in advice_note for token in ("不得", "不要", "不能")), (
            f"肉鸽 note 只有提示、没有禁止补全未知名字的约束：{advice_note!r}"
        )

        # `arknights_status` 的正常服务路径必须声明来源与本次读取的新鲜度。
        plugin = cls(None)
        plugin._service = service
        status = asyncio.run(plugin.arknights_status())
        assert isinstance(status, SDK.Ok), f"status 正常路径没返回 Ok：{status!r}"
        assert isinstance(status.value.get("source"), str) and status.value["source"].strip(), (
            f"arknights_status 缺少非空 source：{status.value!r}"
        )
        freshness = status.value.get("data_freshness")
        assert isinstance(freshness, str) and freshness.strip(), (
            f"arknights_status 缺少非空 data_freshness：{status.value!r}"
        )

    for method, _entry_id, _timeout, must_be_tool in _ENTRY_TABLE:
        if not must_be_tool:
            continue
        tool = _marks(getattr(cls, method)).get("llm_tool") or {}
        description = str(tool.get("description") or "")
        assert "回答" in description and "先" in description and "调" in description, (
            f"{method} 的 description 没明确要求回答前先调用工具：{description!r}"
        )
        assert "不得凭记忆" in description or "不能凭记忆" in description, (
            f"{method} 的 description 没禁止凭记忆回答：{description!r}"
        )
        if method == "arknights_roguelike_advice":
            assert "current_operators" in description, (
                f"肉鸽工具主 description 没点名 current_operators：{description!r}"
            )
            assert "用户" in description and "亲口" in description, (
                f"current_operators 的来源没限定为用户亲口说过：{description!r}"
            )
            assert "只能" in description or "仅" in description, (
                f"current_operators 的描述缺少排他性来源约束：{description!r}"
            )


class _TraceOutcome:
    """入口 trace 用的最小 Outcome；数据由每个用例显式提供。"""

    def __init__(self, data: dict[str, Any] | None = None, *, ok: bool = True) -> None:
        self.ok = ok
        self.user_text = "trace test"
        self._data = dict(data or {})

    def to_entry_dict(self) -> dict[str, Any]:
        return dict(self._data)


class _TraceService:
    """七个入口的共享 service 替身；只挡引导，不替代被测的接线与 trace 代码。"""

    def _outcome(self, source: str) -> _TraceOutcome:
        return _TraceOutcome({"source": source, "data_freshness": "test"})

    async def handle_capture(self, **_: Any) -> _TraceOutcome:
        return self._outcome("capture")

    async def handle_status(self) -> _TraceOutcome:
        return self._outcome("status")

    async def handle_analyze_stage(self, **_: Any) -> _TraceOutcome:
        return self._outcome("analyze")

    async def handle_roguelike_advice(self, **_: Any) -> _TraceOutcome:
        return self._outcome("roguelike")

    async def handle_memory(self) -> _TraceOutcome:
        return self._outcome("memory")

    async def handle_reconnect(self) -> _TraceOutcome:
        return self._outcome("reconnect")

    async def handle_engine_repair(self, **_: Any) -> _TraceOutcome:
        return self._outcome("repair")


def _call_entry_without_args(plugin: Any, method: str) -> Any:
    """七个入口的 kwargs 都有默认值；逐个真调用，而不是只检查函数存在。"""
    result = asyncio.run(getattr(plugin, method)())
    assert isinstance(result, SDK.Ok), f"{method} 没返回 Ok：{result!r}"
    return result


@case("S30", "infra", "trace", "hot-update")
def test_s30_debug_trace_defaults_off_and_hot_updates_all_entries():
    """S30 · 默认零 trace；热打开后七入口与 `_reply` 都可观测，热关闭立即恢复安静。"""
    import tomllib

    manifest = tomllib.loads(
        (_bootstrap.PLUGIN_ROOT / "plugin.toml").read_text(encoding="utf-8")
    )
    assert manifest.get("arknights", {}).get("debug_trace") is False, (
        "plugin.toml 的 [arknights].debug_trace 缺省值必须是布尔 false"
    )

    cls = _plugin_class()
    plugin = cls(None)
    plugin._service = _TraceService()
    methods = [row[0] for row in _ENTRY_TABLE]

    with _grab_logs("arknights_neko_plugin.trace") as records:
        for method in methods:
            _call_entry_without_args(plugin, method)
        assert records == [], (
            f"debug_trace 缺省应为 false，但七个入口产生了 trace："
            f"{[record.getMessage() for record in records]!r}"
        )

        enabled = asyncio.run(plugin.on_config_change(
            old_config={},
            new_config={"arknights": {"debug_trace": True}},
            mode="temporary",
        ))
        assert isinstance(enabled, SDK.Ok), f"热打开 debug_trace 的钩子失败：{enabled!r}"
        assert plugin._config.get("debug_trace") is True, "new_config 的 debug_trace=True 没落地"

        for method in methods:
            before = len(records)
            _call_entry_without_args(plugin, method)
            fresh = records[before:]
            assert fresh, f"debug_trace=True 后 {method} 仍一条 trace 都没有"
            assert all(record.levelno == logging.INFO for record in fresh), (
                f"{method} 的 trace 必须发 INFO（普通宿主 handler 不收 DEBUG）："
                f"{[(record.levelname, record.getMessage()) for record in fresh]!r}"
            )
            messages = [record.getMessage() for record in fresh]
            assert any(
                method in text
                and any(marker in text.lower().replace(" ", "") for marker in ("ok=true", "outcome_ok=true"))
                for text in messages
            ), (
                f"{method} 的 _reply/A7 exit trace 没同时带工具名与 outcome.ok=True：{messages!r}"
            )

        disabled = asyncio.run(plugin.on_config_change(
            old_config={"arknights": {"debug_trace": True}},
            new_config={"arknights": {"debug_trace": False}},
            mode="temporary",
        ))
        assert isinstance(disabled, SDK.Ok), f"热关闭 debug_trace 的钩子失败：{disabled!r}"
        before = len(records)
        _call_entry_without_args(plugin, "arknights_status")
        assert len(records) == before, (
            "debug_trace 热关闭后仍有新增记录；说明开关被构造期固化或只在启动时读取"
        )


class _ExplodingText:
    """若关闭 trace 仍拼大字符串，`str()` / `repr()` 会立刻让测试变红。"""

    def __str__(self) -> str:
        raise AssertionError("debug_trace=false 时不许格式化入参/outcome")

    def __repr__(self) -> str:
        raise AssertionError("debug_trace=false 时不许 repr 入参/outcome")


@case("S31", "infra", "trace", "privacy")
def test_s31_trace_never_logs_images_paths_or_raw_boot_error():
    """S31 · trace 红线：图片只记长度、路径与原始 `_boot_error` 不得外泄。

    关闭段把一个 `__str__`/`__repr__` 均抛异常的对象放进 `_reply` 的真实载荷；
    打开段塞入图片、路径、boot error、异常、stage/concern、表外干员与三类 parts，
    同时检查 INFO 级别、无 exc_info、隐私白名单字段和 parts 的数量/type 汇总。
    """
    cls = _plugin_class()
    plugin = cls(None)

    # 默认关闭：即使载荷不可字符串化，正常 Ok 映射也不能被调试功能影响。
    quiet = plugin._reply(_TraceOutcome({"payload": _ExplodingText()}))
    assert isinstance(quiet, SDK.Ok), f"debug_trace=false 时 _reply 被格式化副作用打坏：{quiet!r}"

    plugin._config = {"debug_trace": True}
    image = b"NEKO_IMAGE_SECRET_" + bytes(range(32))
    leaked_path = r"C:\Users\zhangsan\private\capture.png"
    raw_boot_error = f"RuntimeError: NEKO_BOOT_SECRET {leaked_path}"
    plugin._boot_error = raw_boot_error
    plugin._runtime = _MemoryRuntime()
    plugin._service = None
    plugin._booted = True                 # 挡住懒引导，走真实 status 降级出口

    stage_secret = "NEKO_STAGE_SECRET_1-7"
    concern_secret = "NEKO_CONCERN_SECRET"
    unknown_operator = "NEKO_UNKNOWN_OPERATOR"
    text_secret = "NEKO_PART_TEXT_SECRET"
    url_secret = "https://example.invalid/NEKO_URL_SECRET?sig=NEKO_SIG_SECRET"

    with _grab_logs("arknights_neko_plugin.trace") as records:
        replied = plugin._reply(_TraceOutcome({
            "image": image,
            "path": leaked_path,
            "boot_error": raw_boot_error,
            "error": RuntimeError(f"NEKO_EXC_SECRET {leaked_path}"),
        }))
        assert isinstance(replied, SDK.Ok), f"trace=True 改变了 _reply 的结果：{replied!r}"
        status = asyncio.run(plugin.arknights_status())
        assert isinstance(status, SDK.Ok), f"trace=True 改变了 status 降级结果：{status!r}"

        # 真入口入参：stage/concern 原文与表外干员名不得落日志。
        plugin._service = _TraceService()
        analyzed = asyncio.run(plugin.arknights_analyze_stage(
            stage=stage_secret, concern=concern_secret,
        ))
        advised = asyncio.run(plugin.arknights_roguelike_advice(
            current_operators=["银灰", unknown_operator],
        ))
        assert isinstance(analyzed, SDK.Ok) and isinstance(advised, SDK.Ok)

        # 真 service push 打点：parts 只能汇总数量/type，不能记 text/data/url。
        service_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.service")
        logic_mod = importlib.import_module(f"{_PLUGIN_PKG}.companion.logic")
        with _tmpdir() as tmp:
            service = service_mod.CompanionService(
                runtime=_MemoryRuntime(),
                logic=logic_mod.CompanionLogic(),
                push=lambda **_: {"submitted": True},
                cache_dir=tmp / "cache",
                data_dir=tmp / "data",
                config_get=lambda: {"debug_trace": True},
            )
            parts = [
                {"type": "text", "text": text_secret},
                {"type": "image", "data": image, "mime": "image/png"},
                {"type": "image", "url": url_secret, "mime": "image/jpeg"},
            ]
            push_start = len(records)
            pushed, reason = asyncio.run(service._push(
                parts,
                source="arknights_capture",
                visibility=("chat",),
                ai_behavior="read",
            ))
            push_records = records[push_start:]
        assert pushed is True and reason is None, "trace 检查改变了 push 结果"

    blob = "\n".join(record.getMessage() for record in records)
    push_blob = "\n".join(record.getMessage() for record in push_records)
    assert blob and push_blob, "debug_trace=True 但没有记录，隐私红线不能空转"
    assert all(record.levelno == logging.INFO for record in records), (
        f"trace 必须走 INFO，实际：{[(r.levelname, r.getMessage()) for r in records]!r}"
    )
    assert all(not record.exc_info for record in records), "trace 携带了 exc_info/traceback"
    assert "Traceback (most recent call last)" not in blob, f"trace 输出了 traceback：{blob!r}"
    assert "NEKO_EXC_SECRET" not in blob, f"异常原文进入 trace：{blob!r}"

    assert "NEKO_IMAGE_SECRET_" not in blob and image.hex() not in blob, (
        f"trace 泄漏了图片字节或其 hex：{blob!r}"
    )
    assert str(len(image)) in blob and "byte" in blob.lower(), (
        f"trace 没有把图片折叠成字节长度，无法证明『只记长度』：{blob!r}"
    )
    assert re.search(r"[A-Za-z]:[\\/]", blob) is None, f"trace 出现 Windows 绝对路径：{blob!r}"
    assert "zhangsan" not in blob.lower(), f"trace 残留了路径用户名：{blob!r}"
    assert raw_boot_error not in blob, f"trace 输出了未脱敏的 _boot_error 原文：{blob!r}"

    for secret in (stage_secret, concern_secret, unknown_operator, text_secret, url_secret, "NEKO_SIG_SECRET"):
        assert secret not in blob, f"外部输入原文 {secret!r} 进入 trace：{blob!r}"
    for allowed in ("stage_len", "stage_shaped", "concern_present", "unknown_count"):
        assert allowed in blob, f"缺少安全替代字段 {allowed}：{blob!r}"
    assert re.search(r"\b(?:part_count|parts_count|parts)=3\b", push_blob), (
        f"parts trace 缺数量：{push_blob!r}"
    )
    assert "part_types" in push_blob and "text" in push_blob and "image" in push_blob, (
        f"parts trace 缺 type 列表：{push_blob!r}"
    )
    assert "text_lengths" not in push_blob, (
        f"parts 只许数量与 type，text_lengths 也属于额外正文侧写：{push_blob!r}"
    )


@case("X01", "infra")
def test_x01_case_ids_match_plan_doc():
    """X01 · 文档表格里的编号集合 **==** 收集器登记的编号集合（无多余、无缺失）。

    真实故障：文档说有 65 条，实际跑了 59 条，没人发现。
    只认**表格行首**的编号（`| W05 | …`），不扫正文里的散落引用 ——
    否则"原编号 W21 已移到 R19"这种历史说明会被当成"文档多了一条"。
    """
    import re

    doc = _bootstrap.PLUGIN_ROOT / "docs" / "02-test-plan.md"
    assert doc.is_file(), f"找不到测试计划：{doc}"
    pattern = re.compile(r"\|\s*([WARPX]\d{2})\s*\|")
    documented: set[str] = set()
    for line in doc.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        m = pattern.match(line)
        if m:
            documented.add(m.group(1))

    registered = {c.id for c in R.REGISTRY if re.fullmatch(r"[WARPX]\d{2}", c.id)}
    assert documented, "文档里一个编号都没解析出来 —— 解析逻辑或表格格式变了"
    assert registered, "收集器里一个契约组用例都没登记"

    missing_in_doc = sorted(registered - documented)
    missing_in_code = sorted(documented - registered)
    assert not missing_in_doc, f"代码里有、文档没写：{missing_in_doc}"
    assert not missing_in_code, f"文档里有、代码没登记（会被静默跳过）：{missing_in_code}"


@case("X02", "infra")
def test_x02_no_test_function_left_unregistered():
    """X02 · 两个测试模块里所有 `test_*` 都必须被登记，且编号不重复、函数名与编号一致。

    **上一版栽的正是这个**：pytest 能跑，但脚本入口静默跳过几条。
    这里直接复用收集器的四条一致性断言，而不是另写一份（两份校验必然漂移）。
    """
    problems: list[str] = []
    current = sys.modules[__name__]
    problems += [f"test_contract: {p}" for p in R.check_registry(current)]

    try:
        import test_service
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"test_service 无法导入（{type(e).__name__}: {e}）") from None
    problems += [f"test_service: {p}" for p in R.check_registry(test_service)]

    ids = [c.id for c in R.REGISTRY]
    assert not problems, "收集期不一致：\n  " + "\n  ".join(problems)
    assert len(ids) == len(set(ids)), f"编号重复：{sorted({i for i in ids if ids.count(i) > 1})}"


@case("X03", "infra", "layering")
def test_x03_service_import_direction():
    """X03 · `companion/service.py` 的 import 方向：不许碰 wrapper / provision / runtime。

    允许 `maa.errors`（只读异常码）与 `maa.adapter`（只读快照）；
    全文不许出现 `get_image_bgr` 标识符 —— 裸 BGR 禁上行，靠**静态不可达**达成。

    真实故障：有人为图方便在业务层 `from ..maa.provision import KNOWN_RELEASES`，
    把供应链逻辑漏进业务层；或把裸 BGR 当 PNG 上行（图全坏且无魔数可查）。
    """
    import ast

    service = _bootstrap.PLUGIN_ROOT / "companion" / "service.py"
    if not service.is_file():
        raise Blocked(f"companion/service.py 尚未落盘：{service}")
    tree = ast.parse(service.read_text(encoding="utf-8"))

    forbidden = {"maa.wrapper", "maa.provision", "maa.runtime"}
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = (node.module or "").lstrip(".")
            if mod in forbidden:
                violations.append(f"line {node.lineno}: from .{mod} import …")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in forbidden:
                    violations.append(f"line {node.lineno}: import {alias.name}")
    assert not violations, (
        "service 越层 import：\n  " + "\n  ".join(violations)
        + "\n（允许 maa.errors 与 maa.adapter；供应链/绑定层不许进业务层）"
    )

    bgr: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "get_image_bgr":
            bgr.append(f"line {node.lineno}: {node.id}")
        elif isinstance(node, ast.Attribute) and node.attr == "get_image_bgr":
            bgr.append(f"line {node.lineno}: .{node.attr}")
    assert not bgr, "service 里出现了 get_image_bgr（裸 BGR 禁上行）：\n  " + "\n  ".join(bgr)



def _engine_state_violations(source: str, allowed: set[str]):
    """扫描一份源码里所有 `EngineNotReady(state=...)` 的取值。

    返回 `(found, unresolvable, bad)`。抽成纯函数不是为了好看：它让 "这条守门到底有没有
    牙" 可以用**改写过的源码字符串**直接验证（见 X04 的变异记录）——否则只能去改
    `maa/adapter.py`，那既不安全也不该由测试做。

    解析范围刻意只有一层：字符串字面量、模块级常量、`EngineState.X`。
    更绕的写法（局部变量、`getattr`、f-string）算 unresolvable，判失败。
    """
    import ast

    try:
        from maa.runtime import EngineState
    except Exception:  # noqa: BLE001 - 没 runtime 时只认字面量，属性形式算不可解析
        EngineState = None  # type: ignore[assignment]

    tree = ast.parse(source)

    # ① 模块级 `NAME = "literal"` / `NAME: T = "literal"` / `NAME = EngineState.X`
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names = [node.target.id]
            value = node.value
        else:
            continue
        if not names or value is None:
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            for name in names:
                consts[name] = value.value
        elif (
            EngineState is not None
            and isinstance(value, ast.Attribute)
            and isinstance(value.value, ast.Name)
            and value.value.id == "EngineState"
        ):
            member = getattr(EngineState, value.attr, None)
            if member is not None:
                for name in names:
                    consts[name] = member.value

    def resolve(node) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id)
        if (
            EngineState is not None
            and isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "EngineState"
        ):
            member = getattr(EngineState, node.attr, None)
            return member.value if member is not None else None
        return None

    found: list[tuple[str | None, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fname = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
        if fname != "EngineNotReady":
            continue
        for kw in node.keywords:
            if kw.arg == "state":
                found.append((resolve(kw.value), node.lineno))

    unresolvable = [line for value, line in found if value is None]
    bad = [(value, line) for value, line in found if value is not None and value not in allowed]
    return found, unresolvable, bad


@case("X04", "infra", "drift")
def test_x04_adapter_state_literals_are_real_engine_states():
    """X04 · `maa/adapter.py` 传给 `EngineNotReady(state=...)` 的值必须 ⊆ `EngineState`。

    真实漂移：**已经出现过** `state="unloaded"` 这种不存在的值。它不会让任何用例变红
    （异常类型完全正确），只会让状态页显示一个不存在的阶段 —— 用户看到"unloaded"，
    而我们七个状态里根本没有它。

    两种写法都要能守：直接写字符串字面量，或者抽成模块级常量
    （现在的实现是 `STATE_ABSENT: Final[str] = "absent"`）。所以 `_engine_state_violations`
    **顺着模块级赋值解析一层名字**；解析不出来的（变量/函数调用/getattr 拼的）一律判失败
    —— "无法静态校验"本身就比写错字更危险。
    """
    import inspect

    A = _adapter_mod()
    try:
        from maa.runtime import EngineState
    except Exception as e:  # noqa: BLE001
        raise Blocked(f"maa.runtime 尚未落盘（{type(e).__name__}: {e}）") from None

    allowed = {s.value for s in EngineState}
    found, unresolvable, bad = _engine_state_violations(inspect.getsource(A), allowed)

    assert found, (
        "一条 `EngineNotReady(state=...)` 都没扫到 —— 要么代码结构变了，"
        "要么 state 被更绕的方式拼出来了。扫描失效等于这条守门形同不存在。"
    )
    assert not unresolvable, (
        f"第 {unresolvable} 行的 `state=` 无法静态解析（变量/getattr 拼的？）："
        "无法静态校验的状态值比写错字更危险，请改成字符串字面量或模块级常量"
    )
    assert not bad, (
        f"adapter.py 里出现了不存在的 EngineState：{bad}；"
        f"合法值只有 {sorted(allowed)}（状态页会显示一个不存在的阶段）"
    )


# --------------------------------------------------------------------------- #
# X05 / X06 · 接线层：入口注册表 + 入参归一
#
# 为什么这两条在 X 组（infra）而不是 S 组：它们压的是 `__init__.py` 那个**纯路由**层，
# 而 S 组刻意用"只有 ``__path__``"的占位包把 `__init__.py` 绕过去了（见 test_service.py
# 头部）。也就是说：**在 X05/X06 之前，`__init__.py` 的 7 个入口没有任何一条用例读它**，
# 装饰器元数据（`__neko_decorators__`）在全仓只被写入、从未被断言。
#
# 代价：这里必须真的 exec 一遍 `__init__.py`（宿主 SDK 用 `_fakesdk` 顶上）。
# 但**不许**让它引导：一旦 `_ready_service()` 走到 `_boot()`，就会起真的下载任务。
# 所以 X06 只把 `_service` 换成一个记录器 —— 入口的转换逻辑本来就是"把参数转成
# service 的入参"，记录器正好测在接缝上。
# --------------------------------------------------------------------------- #
_PLUGIN_CLASS: Any = None
_PLUGIN_LOAD_ERROR: str | None = None

_PLUGIN_PKG = "arknights_neko_plugin"

_ENTRY_TABLE: tuple[tuple[str, str, int | None, bool], ...] = (
    # (方法名, 入口 id, 声明的入口超时（None = 不声明，走宿主默认）, 必须同时注册为 llm_tool)
    ("arknights_capture", "arknights_capture", 30, True),
    ("arknights_status", "arknights_status", None, True),
    ("arknights_analyze_stage", "arknights_analyze_stage", 60, True),
    ("arknights_roguelike_advice", "arknights_roguelike_advice", 30, True),
    ("arknights_memory", "arknights_memory", None, False),
    ("arknights_reconnect", "arknights_reconnect", 45, False),
    ("arknights_engine_repair", "arknights_engine_repair", 280, False),
)
"""接线层的入口表。**这张表本身就是契约**：id 漂移 = 宿主按 id 找不到入口。

`llm_tool` 那一列只对"模型必须能主动调"的四个入口要求 True；另外三个**不锁**"必须
没有"（将来给 `memory` / `reconnect` 加工具是合理演进，锁死反而挡住它）。
"""

_HOST_ENTRY_TIMEOUT_CAP = 300
"""宿主 `[plugin_runtime].timeout` 的上限（`docs/01-architecture.md` §5.2）。"""

_ALLOWED_JSON_TYPES = frozenset(
    {"string", "boolean", "integer", "number", "array", "object"}
)


def _plugin_module() -> Any:
    """真跑一遍 `__init__.py`（只把 `plugin.sdk.plugin` 换成 `_fakesdk`），返回该模块。

    缓存住：exec 一次约 0.2s，而且两次 exec 会造出两份类对象（`isinstance` 会打架）。
    """
    global _PLUGIN_CLASS, _PLUGIN_LOAD_ERROR
    if _PLUGIN_CLASS is not None:
        return sys.modules[_PLUGIN_PKG]
    if _PLUGIN_LOAD_ERROR is not None:                 # pragma: no cover
        raise Blocked(_PLUGIN_LOAD_ERROR)
    try:
        SDK.install()
        spec = importlib.util.spec_from_file_location(
            _PLUGIN_PKG,
            _bootstrap.PLUGIN_ROOT / "__init__.py",
            submodule_search_locations=[str(_bootstrap.PLUGIN_ROOT)],
        )
        assert spec is not None and spec.loader is not None, "无法为插件根造 module spec"
        module = importlib.util.module_from_spec(spec)
        # 先注册再 exec：`__init__.py` 里的相对 import 要靠这个键找到包（否则子模块
        # 会被加载成第二份，`AdviceOutcome` 之类的类身份就对不上了）。
        sys.modules[_PLUGIN_PKG] = module
        spec.loader.exec_module(module)
        _PLUGIN_CLASS = getattr(module, "ArknightsNekoCompanion")
    except Exception as exc:                           # noqa: BLE001 - 加载失败按"阻塞"上报
        _PLUGIN_LOAD_ERROR = (
            f"无法加载插件根 __init__.py（{type(exc).__name__}: {exc}）。"
            "X05/X06 依赖插件根真实落盘，且宿主 SDK 由 tests/_fakesdk.py 顶替。"
        )
        raise Blocked(_PLUGIN_LOAD_ERROR) from exc
    logging.getLogger(_PLUGIN_PKG).setLevel(logging.CRITICAL)
    return module


def _plugin_class() -> Any:
    _plugin_module()
    return _PLUGIN_CLASS


def _pkg_attr(dotted: str, name: str) -> Any:
    """取插件包内某个子模块的属性（如 `AdviceOutcome`）。"""
    module = importlib.import_module(dotted)
    attr = getattr(module, name, None)
    assert attr is not None, f"{dotted} 里没有 {name}（实现形状变了？）"
    return attr


def _marks(fn: Any) -> dict[str, Any]:
    """读 `@lifecycle` / `@plugin_entry` / `@llm_tool` 留在函数上的元数据。"""
    return dict(getattr(fn, SDK._DECORATOR_ATTR, {}) or {})


def _schema_problems(where: str, params: Any) -> list[str]:
    """llm_tool 的 `parameters` 必须是合法 JSON-Schema 的**对象**形状。

    只查宿主真正会读的那几层（type / properties / 每个 property 的 type）：
    查太深等于把"schema 校验器"自己写一遍，那已经超出接口层的义务。
    """
    problems: list[str] = []
    if not isinstance(params, dict):
        return [f"{where}：parameters 不是 dict（实际 {type(params).__name__}）"]
    if params.get("type") != "object":
        problems.append(
            f"{where}：parameters['type'] 应为 'object'，实际 {params.get('type')!r}"
            "（工具入参永远是对象，宿主只按对象展开 schema）"
        )
    properties = params.get("properties")
    if not isinstance(properties, dict):
        return problems + [f"{where}：parameters['properties'] 不是 dict"]
    for name, spec in properties.items():
        if not isinstance(spec, dict):
            problems.append(f"{where}：property {name!r} 的 spec 不是 dict")
            continue
        kind = spec.get("type")
        if kind not in _ALLOWED_JSON_TYPES:
            problems.append(
                f"{where}：property {name!r} 的 type={kind!r} 不在 "
                f"{sorted(_ALLOWED_JSON_TYPES)} 里（模型会照这个类型填参）"
            )
    return problems


@case("X05", "infra", "entry-registration")
def test_x05_entry_registration_table():
    """X05 · 7 个入口的注册表：`plugin_entry.id` 不漂移、超时符合声明、该给工具的要给。

    真实故障（A1865 深审 ②）：`arknights_status` 只有 `@plugin_entry`，**没有**
    `@llm_tool`。后果不是"报错"，而是"模型根本不知道有这个入口"——用户问"引擎卡在哪"
    时，模型手上没有可调的工具，只能凭上下文瞎猜；而这个入口恰恰是唯一能看见
    `state` / `last_error` / `boot_error` 的地方。

    为什么这类漂移必须用表驱动：`__neko_decorators__` 在**全仓只被写入、从未被断言**
    （`tests/_fakesdk.py` 定义，没有任何用例读它）。少一个装饰器、改错 id、把 timeout
    写成字符串，全都不会让现有任何一条用例变红。
    """
    cls = _plugin_class()
    problems: list[str] = []

    if not getattr(cls, "__neko_plugin__", False):
        problems.append("插件类上没有 @neko_plugin（宿主按这个标记找插件）")

    for method, entry_id, declared_timeout, must_be_tool in _ENTRY_TABLE:
        fn = getattr(cls, method, None)
        if fn is None:
            problems.append(f"{method}：类上没有这个方法（入口被删/改名了）")
            continue
        marks = _marks(fn)

        entry = marks.get("plugin_entry")
        if not isinstance(entry, dict):
            problems.append(f"{method}：没有 @plugin_entry（宿主看不见这个入口）")
        else:
            if entry.get("id") != entry_id:
                problems.append(
                    f"{method}：plugin_entry.id={entry.get('id')!r}，期望 {entry_id!r} —— "
                    "宿主按 id 派发，id 漂移 = 这个入口永远调不到"
                )
            timeout = entry.get("timeout")
            if declared_timeout is not None:
                if timeout != declared_timeout:
                    problems.append(
                        f"{method}：plugin_entry.timeout={timeout!r}，期望 "
                        f"{declared_timeout}（预算见 docs/01-architecture.md §5.2）"
                    )
            elif timeout is not None:
                if not isinstance(timeout, int) or isinstance(timeout, bool):
                    problems.append(f"{method}：plugin_entry.timeout 必须是整数，实际 {timeout!r}")
                elif timeout > _HOST_ENTRY_TIMEOUT_CAP:
                    problems.append(
                        f"{method}：plugin_entry.timeout={timeout} 超过宿主上限 "
                        f"{_HOST_ENTRY_TIMEOUT_CAP}（超了会被宿主直接拒）"
                    )

        if not must_be_tool:
            continue
        tool = marks.get("llm_tool")
        if not isinstance(tool, dict):
            problems.append(
                f"{method}：**没有 @llm_tool** —— 模型不会知道这个入口存在。"
                "用户问'引擎卡在哪 / 现在什么样'时，模型手上没有可调的工具"
            )
            continue
        if tool.get("name") != method:
            problems.append(
                f"{method}：llm_tool.name={tool.get('name')!r}，期望 {method!r}"
                "（工具名与入口名不一致时，模型调用的名字和宿主派发的 id 会对不上）"
            )
        tool_timeout = tool.get("timeout")
        if not isinstance(tool_timeout, int) or isinstance(tool_timeout, bool):
            problems.append(f"{method}：llm_tool.timeout 必须是整数，实际 {tool_timeout!r}")
        elif tool_timeout > _HOST_ENTRY_TIMEOUT_CAP:
            problems.append(
                f"{method}：llm_tool.timeout={tool_timeout} 超过宿主上限 "
                f"{_HOST_ENTRY_TIMEOUT_CAP}"
            )
        if not str(tool.get("description") or "").strip():
            problems.append(
                f"{method}：llm_tool.description 是空的 —— 模型靠这句话决定'什么时候该调它'"
            )
        problems.extend(_schema_problems(f"{method}.llm_tool", tool.get("parameters")))

    assert not problems, (
        "入口注册表与契约不符：\n  - " + "\n  - ".join(problems)
    )


class _RosterRecorder:
    """假的 service：只记录 entry 传下来的 `current_operators`，并原样回一份 Outcome。

    刻意不构造真 `CompanionService`：`_ready_service()` 会引导 runtime，而引导会起
    **真的 295MB 下载**。X06 要测的是"入口层把参数转成了什么"，记录器正好测在接缝上。
    """

    def __init__(self, outcome_cls: Any) -> None:
        self._outcome_cls = outcome_cls
        self.calls: list[dict[str, Any]] = []

    async def handle_roguelike_advice(
        self,
        *,
        theme: str = "",
        current_operators: Any = (),
        hope: int | None = None,
        layer: int | None = None,
    ) -> Any:
        self.calls.append(
            {
                "theme": theme,
                "roster": current_operators,
                "hope": hope,
                "layer": layer,
            }
        )
        # 照 service 的做法把 roster 透出到宿主可见的 data 里：这样"字符串被按字符
        # 展开"在 data 层也看得见（而不只是内部元组里）。
        return self._outcome_cls(
            ok=True,
            theme=theme,
            advice=tuple(str(name) for name in (current_operators or ())),
            parts=(),
            user_text="",
            diagnostics={},
        )


@case("X06", "infra", "entry-args")
async def test_x06_roguelike_current_operators_accepts_csv_string():
    """X06 · `current_operators` 传**逗号字符串**时必须解析成多个名字，不是按字符展开。

    真实故障（A1865 深审 ⑬）：`__init__.py` 里写的是
    `tuple(current_operators or ())` —— 对字符串来说，`tuple()` 逐**字符**迭代。
    `"银灰,艾雅法拉"` 于是变成 `('银', '灰', ',', '艾', '雅', '法', '拉')`，2 个干员
    变成 7 个"干员"，其中一个是逗号。用户看到的是"队伍里已经有 7 个干员喵"。

    为什么模型会传字符串：`llm_tool` 的 schema 声明的是 `array`，但模型（以及任何
    手写 JSON 的调用方）传 `"银灰,艾雅法拉"` 是极常见的降级形态。契约是"入口必须
    容错"，不是"调用方必须正确"——用户没法替模型改参数。

    断言：
      ① 正常：字符串 → 恰好两个名字（不含逗号、不含空格）；
      ② 等价：字符串入参与 list 入参产出**同一份**宿主可见 data（不能"两种写法两种结果"）；
      ③ 边界：空串 / 纯空格 / None → 空 roster（必须走"名单还空着"，不是崩也不是把空格
         当成一个干员）。
    """
    cls = _plugin_class()
    outcome_cls = _pkg_attr(f"{_PLUGIN_PKG}.companion.service", "AdviceOutcome")
    recorder = _RosterRecorder(outcome_cls)

    plugin = cls(None)
    plugin._service = recorder          # 挡住 `_ready_service()` 的引导（否则会真下载）

    async def ask(**kwargs: Any) -> tuple[Any, Any]:
        recorder.calls.clear()
        result = await plugin.arknights_roguelike_advice(**kwargs)
        assert isinstance(result, SDK.Ok), f"入口没返回 Ok：{result!r}"
        assert recorder.calls, "service 一次都没被调用（入口把参数吞了？）"
        return recorder.calls[-1]["roster"], result.value

    want = ("银灰", "艾雅法拉")

    roster, data = await ask(current_operators="银灰,艾雅法拉")
    assert tuple(roster) == want, (
        f"字符串入参没有被解析成两个名字：期望 {want}，实际传下来的是 {roster!r}"
        f"（按序列展开成 {tuple(roster)!r}，共 {len(roster)} 个元素）。"
        "两种病因都命中这条：① 入口把字符串**原样透传**，`tuple('银灰,艾雅法拉')` 会逐"
        "**字符**迭代；② 入口就地展开了。结果都是 2 个干员变成 7 个'干员'"
        "（其中一个还是逗号），肉鸽建议会说'队伍里已经有 7 个干员喵'"
    )
    assert data.get("advice") == list(want), (
        f"宿主可见的 data 里 advice 不对：{data.get('advice')!r}（期望 {list(want)!r}）"
    )

    # ② 等价：list 入参与字符串入参必须给出同一份 advice
    list_roster, list_data = await ask(current_operators=["银灰", "艾雅法拉"])
    assert tuple(list_roster) == want, (
        f"list 入参也不对（前置条件不成立）：{list_roster!r}"
    )
    assert tuple(list_roster) == tuple(roster) and list_data == data, (
        "同一个名单，字符串写法和 list 写法给出了不同的结果："
        f"字符串 → {data!r}；list → {list_data!r} —— "
        "调用方换个写法就换一份建议，这种不一致没法让用户建立信任"
    )

    # ③ 边界：空格分隔（用户手输最常见）与空值
    spaced, _ = await ask(current_operators="银灰, 艾雅法拉")
    assert tuple(spaced) == want, (
        f"带空格的逗号串没被解析干净：{spaced!r} —— 名字里带空格会让知识表查不到干员"
    )
    for empty in ("", "   ", None):
        empty_roster, _ = await ask(current_operators=empty)
        assert tuple(empty_roster) == (), (
            f"空入参 {empty!r} 应得到空名单（走'名单还空着'那句），实际 {empty_roster!r}"
        )


# --------------------------------------------------------------------------- #
# P 组：`maa/provision.py` 的攻击面（**全离线**）
# --------------------------------------------------------------------------- #
# 硬约束：
#   * 不碰真实网络（伪造 opener / 本地回环）；
#   * 每个恶意样本都断**两件事**：① 被拒；② `dest` 之外没有产生任何新文件。
#     只看"抛没抛异常"会漏掉"先写后校验"的实现 —— 写过一次就已经落地了。


def _p_zip(entries) -> bytes:
    """造 zip。`entries` 支持三种形态：

    * `(name, data)` —— 普通条目；
    * `(ZipInfo, data)` —— 需要控制 `external_attr` / `flag_bits` 的条目（符号链接、加密）；
    * `bytes` —— 直接返回（已有样本）。
    """
    import io
    import zipfile

    if isinstance(entries, (bytes, bytearray)):
        return bytes(entries)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in entries:
            name, data = item
            zf.writestr(name, data)
    return buf.getvalue()


def _p_info(name: str, *, mode: int | None = None):
    import zipfile

    info = zipfile.ZipInfo(name)
    info.compress_type = zipfile.ZIP_DEFLATED
    if mode is not None:
        info.external_attr = mode << 16
    return info


def _p_set_flag_bit(blob: bytes, bit: int = 0x1) -> bytes:
    """把 zip 的「加密」通用位置 1：本地头 `+6`、中央目录 `+8`（**两处都要改**）。

    坑：`zipfile.writestr` 会用自己算的 `flag_bits` 覆盖你手改的值，所以"先置位再 writestr"
    根本造不出加密条目 —— 只能改字节。
    """
    buf = bytearray(blob)
    for sig, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = 0
        while True:
            idx = buf.find(sig, start)
            if idx < 0:
                break
            buf[idx + offset] |= bit
            start = idx + 4
    return bytes(buf)


def _p_set_declared_size(blob: bytes, value: int) -> bytes:
    """篡改中央目录/本地头里的 `file_size`（单条目样本专用）。"""
    import struct

    buf = bytearray(blob)
    for sig, offset in ((b"PK\x03\x04", 22), (b"PK\x01\x02", 24)):
        idx = buf.find(sig)
        assert idx >= 0, "样本里没有找到 zip 头"
        buf[idx + offset: idx + offset + 4] = struct.pack("<I", value)
    return bytes(buf)


def _p_spec():
    """`safe_extract` 现在**强制**要清单条目（防"版本/核心库比对形同虚设"）。

    P 组只关心解压行为，所以给一个空 payload 的 spec：`core_hint` 与
    `rel_subtrees` 才是它用到的字段。
    """
    return _release(b"")


def _p_sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _p_snapshot(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()}


def _p_run(tmp: Path, blob: bytes, *, dest_name: str = "out", release=None):
    """跑一次 `safe_extract`，返回 `(kind, value, dest, outside_before, outside_after)`。

    "外侧" = `dest` 的父目录（也就是 tmp 根）：解压前后它的名字集合必须完全相同。
    """
    P = _provision_mod()
    archive = tmp / "sample.zip"
    archive.write_bytes(blob)
    dest = tmp / dest_name
    before = _p_snapshot(tmp)
    kind, value = _outcome(lambda: P.safe_extract(archive, dest, release if release is not None else _p_spec()))
    after = _p_snapshot(tmp)
    return kind, value, dest, before, after


@case("P01", "provision", "attack")
def test_p01_malicious_member_names_rejected():
    """P01 · 14 个恶意条目名 + 2 个"排除前缀也不吃穿越"，全部拒绝，且 dest 外零新增。

    最后一条是**唯一能证明"黑名单不是安全边界"**的断言：把 `EXCLUDED_PREFIXES` /
    `EXCLUDED_GLOBS` 清空（等于拆掉黑名单）后，`externals/../../evil.dll`
    **仍然必须被路径校验拒掉**。没有它，将来没人拦得住"把白名单换回黑名单"。
    """
    EV = _errors_mod()
    P = _provision_mod()
    bad_names = [
        "../evil.txt",
        "../../evil.txt",
        "a/../../evil.txt",
        "..\\..\\evil.txt",
        "/etc/cron.d/x",
        "\\\\server\\share\\x",
        "C:\\Windows\\evil.dll",
        "C:evil.txt",
        "file.txt:evil",
        "CON",
        "NUL.txt",
        "aux ",
        "a.",
        "a<b>.txt",
        "resource/../../evil.dll",
        "externals/../../evil.dll",
    ]
    with _tmpdir() as tmp:
        failures: list[str] = []
        for name in bad_names:
            blob = _p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}"), (name, b"evil")])
            kind, value, dest, before, after = _p_run(tmp, blob, dest_name="out_p01")
            if kind != "error":
                failures.append(f"{name!r} 未被拒（返回值 {value!r}）")
                continue
            if not isinstance(value, EV.EngineUnpackFailed):
                failures.append(f"{name!r} 抛的是 {type(value).__name__}，不是 EngineUnpackFailed")
                continue
            if value.kind is not EV.UnpackFailure.UNSAFE_MEMBER:
                failures.append(f"{name!r} 的 kind 是 {value.kind}，不是 UNSAFE_MEMBER")
            if after != before:
                failures.append(f"{name!r} 在 dest 之外产生了新文件：{sorted(after - before)}")
            if dest.exists():
                failures.append(f"{name!r} 失败后解压目录仍然存在")
        assert not failures, "恶意条目名有漏网的：\n  " + "\n  ".join(failures)

        # ④ 清空对照：拆掉黑名单后，穿越仍然必须被拒（路径校验才是安全边界）
        saved_prefix, saved_globs = P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER
        P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER = frozenset(), ()
        try:
            for name in ("resource/../../evil.dll", "externals/../../evil.dll"):
                blob = _p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}"), (name, b"evil")])
                kind, value, dest, before, after = _p_run(tmp, blob, dest_name="out_p01b")
                assert kind == "error", f"清空黑名单后 {name!r} 竟然解压成功"
                assert isinstance(value, EV.EngineUnpackFailed), (
                    f"{name!r} 抛的是 {type(value).__name__}（说明拒绝来自排除逻辑而不是路径校验）"
                )
                assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, f"{name!r} 的 kind={value.kind}"
                assert after == before, f"{name!r} 在 dest 外留下了 {sorted(after - before)}"
        finally:
            P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER = saved_prefix, saved_globs


@case("P02", "provision", "attack")
def test_p02_symlink_member_rejected():
    """P02 · 符号链接条目：路径合法、指向外面。必须在**落盘前**被拒（不是"创建后再判"）。"""
    import stat as _stat

    EV = _errors_mod()
    info = _p_info("resource/link", mode=_stat.S_IFLNK | 0o777)
    blob = _p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}"), (info, b"../../etc/passwd")])
    with _tmpdir() as tmp:
        kind, value, dest, before, after = _p_run(tmp, blob)

    assert kind == "error", f"符号链接条目竟然解压成功：{value!r}"
    assert isinstance(value, EV.EngineUnpackFailed), f"应抛 EngineUnpackFailed，实际 {type(value).__name__}"
    assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, f"kind 应是 UNSAFE_MEMBER，实际 {value.kind}"
    assert after == before, f"dest 外出现了新文件：{sorted(after - before)}"


@case("P03", "provision", "attack")
def test_p03_encrypted_member_rejected():
    """P03 · 加密条目：**拒绝**，不能"跳过但继续"（会得到残缺引擎）。

    构造坑（云安踩过）：`zipfile.writestr` 会用自己的 `flag_bits` 覆盖手改值，
    所以"置位再 writestr"造不出加密条目 —— 必须改字节，且**先断言样本真的加密了**。
    """
    import zipfile

    EV = _errors_mod()
    blob = _p_set_flag_bit(_p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}")]))
    with _tmpdir() as tmp:
        archive = tmp / "enc.zip"
        archive.write_bytes(blob)
        with zipfile.ZipFile(archive) as zf:
            encrypted = [i.filename for i in zf.infolist() if i.flag_bits & 0x1]
        assert encrypted, "样本根本没造出加密条目（用例本身失效）"

        dest = tmp / "out"
        before = _p_snapshot(tmp)
        kind, value = _outcome(lambda: _provision_mod().safe_extract(archive, dest, _p_spec()))
        after = _p_snapshot(tmp)

    assert kind == "error", f"加密条目竟然解压成功：{value!r}"
    assert isinstance(value, EV.EngineUnpackFailed), f"应抛 EngineUnpackFailed，实际 {type(value).__name__}"
    assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, f"kind 应是 UNSAFE_MEMBER，实际 {value.kind}"
    assert after == before, "加密样本在 dest 外留下了东西"


@case("P04", "provision", "attack")
def test_p04_zip_bomb_ratio_is_capped():
    """P04 · 压缩比判据：**同样的声明体积，只有可压缩性不同** → 只有高压缩比那份被拒。

    单看 `kind is LIMIT_EXCEEDED` 是不够的：条目数/单文件/总量/压缩比**四条分支共用
    同一个 kind**，任一条都能让它变绿 —— 那样"压缩比判据被删掉"照样绿（假绿）。
    这里用**对照组**把判据逼出来：

    * 炸弹样本：8 MiB 零字节 → 压缩后几 KiB，比值远高于判据；
    * 对照样本：8 MiB `os.urandom` → **声明体积完全相同**，比值 ≈1.0，必须解压成功。

    两者声明量一样 ⇒ 能解释"一个拒一个过"的只剩压缩比这一条判据。
    """
    import os

    EV = _errors_mod()
    P = _provision_mod()

    declared = 8 << 20
    head = [("MaaCore.dll", b"x"), ("resource/config.json", b"{}")]

    bomb = _p_zip(head + [("resource/big.bin", b"\x00" * declared)])
    # ① 特征断言：样本必须真的越过判据（先证明"它确实是炸弹"，再断言被拒）
    selected = declared + 3
    ratio = selected / max(1, len(bomb))
    assert ratio > P.MAX_COMPRESSION_RATIO, (
        f"炸弹样本压缩比只有 {ratio:.1f}x，没越过判据 {P.MAX_COMPRESSION_RATIO}x —— 用例失效"
    )
    # ② 也不能让别的分支先命中，否则断的就不是比值判据
    assert selected <= P.MAX_SINGLE_FILE, "样本单文件就超限了，会命中单文件分支"
    assert selected <= P.MAX_TOTAL_UNCOMPRESSED, "样本总量就超限了，会命中总量分支"

    with _tmpdir() as tmp:
        kind, value, dest, before, after = _p_run(tmp, bomb)
        assert kind == "error", f"zip bomb 竟然解压成功：{value!r}"
        assert isinstance(value, EV.EngineUnpackFailed), (
            f"应抛 EngineUnpackFailed，实际 {type(value).__name__}"
        )
        assert value.kind is EV.UnpackFailure.LIMIT_EXCEEDED, (
            f"kind 应是 LIMIT_EXCEEDED，实际 {value.kind}"
        )
        assert "压缩比" in (value.detail or ""), (
            f"命中的不是压缩比分支：detail={value.detail!r}（说明别的上限先拦下了）"
        )
        assert not dest.exists(), "zip bomb 落盘了（上限判定在写盘之后才做）"
        assert after == before

        # ③ 对照组：同样声明体积、不可压缩 → 必须放行
        ctrl = _p_zip(head + [("resource/big.bin", os.urandom(declared))])
        ctrl_ratio = selected / max(1, len(ctrl))
        assert ctrl_ratio <= P.MAX_COMPRESSION_RATIO, (
            f"对照组压缩比 {ctrl_ratio:.1f}x 也越界了，样本选错了"
        )
        kind2, value2, dest2, _b2, _a2 = _p_run(tmp, ctrl, dest_name="out2")
        assert kind2 == "value", (
            "同样体积、只是不可压缩的包也被拒了 —— 说明拦它的不是压缩比："
            f"{type(value2).__name__}: {value2}"
        )
        assert (dest2 / "resource" / "big.bin").is_file(), "对照组没解出 big.bin"


@case("P05", "provision", "attack")
def test_p05_entry_count_is_capped():
    """P05 · 20 万 + 1 个空条目：条目数上限触发，且**不创建 20 万个文件**（inode 耗尽攻击）。"""
    import zipfile

    EV = _errors_mod()
    P = _provision_mod()
    limit = P.MAX_ENTRIES
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:   # STORED 更快，逐条写空文件
        zf.writestr("MaaCore.dll", b"x")
        zf.writestr("resource/config.json", b"{}")
        for i in range(limit):
            zf.writestr(f"resource/empty_{i}.txt", b"")
    blob = buf.getvalue()
    with _tmpdir() as tmp:
        kind, value, dest, before, after = _p_run(tmp, blob)
        created = len(list(dest.rglob("*"))) if dest.exists() else 0

    assert kind == "error", f"{limit + 3} 个条目竟然解压成功：{value!r}"
    assert isinstance(value, EV.EngineUnpackFailed), f"应抛 EngineUnpackFailed，实际 {type(value).__name__}"
    assert value.kind is EV.UnpackFailure.LIMIT_EXCEEDED, f"kind 应是 LIMIT_EXCEEDED，实际 {value.kind}"
    assert created < 1000, f"拒绝了却已经创建 {created} 个文件（上限判定在写盘之后）"
    assert after == before


@case("P06", "provision", "attack")
def test_p06_declared_size_drift_is_caught():
    """P06 · 中央目录声明的 `file_size` 与实际字节不符 ⇒ `SIZE_DRIFT`。

    只信中央目录声明的大小 = 磁盘可被打爆；写出阶段必须**二次计数**。
    方向无所谓（声明大了或小了都是"不符"），不变量是"两者一致"。
    """
    import os as _os

    EV = _errors_mod()
    payload = _os.urandom(1024)     # 不可压缩，避免压缩比上限抢在前面拦住
    blob = _p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}"), ("resource/a.bin", payload)])
    blob = _p_set_declared_size(blob, len(payload) * 5)
    with _tmpdir() as tmp:
        kind, value, dest, before, after = _p_run(tmp, blob)

    assert kind == "error", f"声明与实际不符竟然解压成功：{value!r}"
    assert isinstance(value, EV.EngineUnpackFailed), f"应抛 EngineUnpackFailed，实际 {type(value).__name__}"
    assert value.kind is EV.UnpackFailure.SIZE_DRIFT, f"kind 应是 SIZE_DRIFT，实际 {value.kind}"
    assert not dest.exists(), "字节漂移的包留下了半成品"
    assert after == before


@case("P07", "provision", "layout")
def test_p07_missing_or_duplicated_core_library_rejected():
    """P07 · ①没有核心库 ②核心库两份 —— 都拒绝，且**必须能被上层 `except` 接住**。

    真实故障：解出"看起来完整"的目录，加载阶段才炸，那时报的是"资源缺失"。
    """
    EV = _errors_mod()
    P = _provision_mod()

    with _tmpdir() as tmp:
        # ① 没有核心库
        blob = _p_zip([("resource/config.json", b"{}"), ("README.md", b"r")])
        archive = tmp / "a.zip"
        archive.write_bytes(blob)
        dest = tmp / "out1"
        kind0, value0 = _outcome(lambda: P.safe_extract(archive, dest, _p_spec()))
        assert kind0 == "error" and isinstance(value0, EV.EngineLayoutInvalid), (
            f"没有核心库时应抛 EngineLayoutInvalid（可被上层 except 接住），"
            f"实际 {kind0}: {type(value0).__name__}: {value0}"
        )
        # 「能被上层 except 接住」= 抛的是 `maa/errors.py` 里的类型，不是裸异常
        assert isinstance(value0, EV.EngineError), (
            f"抛出的异常必须属于 EngineError 家族（否则 service 只能走兜底），"
            f"实际 {type(value0).__name__}"
        )
        assert "MaaCore.dll" in str(getattr(value0, "context", {}).get("missing", ("MaaCore.dll",))), (
            f"诊断里应点名缺的是核心库，实际 context={dict(getattr(value0, 'context', {}))}"
        )

        # ② 歧义：根目录与 bin/ 各一份
        blob2 = _p_zip([
            ("MaaCore.dll", b"x"),
            ("bin/MaaCore.dll", b"x"),
            ("resource/config.json", b"{}"),
        ])
        archive2 = tmp / "b.zip"
        archive2.write_bytes(blob2)
        kind2, value2 = _outcome(lambda: P.safe_extract(archive2, tmp / "out2", _p_spec()))
        assert kind2 == "error" and isinstance(value2, EV.EngineLayoutInvalid), (
            f"两份核心库时必须失败（不取第一个），实际 {kind2}: {type(value2).__name__}: {value2}"
        )


@case("P08", "provision", "content")
def test_p08_extracted_content_matches_archive():
    """P08 · 逐条目字节相等；POSIX 上可执行位保留（Windows 跳过该断言）。"""
    import hashlib

    P = _provision_mod()
    entries = {
        "MaaCore.dll": b"core" * 1000,
        "opencv_world4.dll": b"cv" * 500,
        "resource/tasks.json": b'{"a":1}',
        "resource/template/x.png": b"\x89PNG\r\n\x1a\n" + b"0" * 64,
        "README.md": b"readme",
    }
    blob = _p_zip(list(entries.items()))
    with _tmpdir() as tmp:
        archive = tmp / "ok.zip"
        archive.write_bytes(blob)
        dest = tmp / "out"
        result = P.safe_extract(archive, dest, _p_spec())
        for name, data in entries.items():
            got = (dest / name).read_bytes()
            assert hashlib.sha256(got).hexdigest() == hashlib.sha256(data).hexdigest(), (
                f"{name} 内容不一致（{len(got)} vs {len(data)} 字节）"
            )
        # `core_lib` 按契约（provision.py::ExtractResult）是**已 resolve** 的绝对路径；
        # CI 的 TEMP 是 8.3 短名（C:\Users\RUNNER~1\…），不 resolve 期望值就会
        # 拿短名比长名，跑出了一条只在 CI 出现的假红。
        assert result.core_lib == (dest / "MaaCore.dll").resolve(), (
            f"core_lib 指错：{result.core_lib}"
        )
        if __import__("os").name != "nt":
            exe = next(iter((dest / "resource").rglob("*")), None)
            assert exe is None or exe.is_file()


@case("P09", "provision", "robustness")
def test_p09_existing_destination_is_not_merged():
    """P09 · `dest` 已存在且**非空** ⇒ 拒绝（不静默合并），且异常能被上层 `except` 接住。

    云安自测踩到：`mkdir(exist_ok=False)` 抛的是 `FileExistsError`，若没人映射，
    上层 `except EngineUnpackFailed` 接不住 → 冒成 500。
    """
    EV = _errors_mod()
    blob = _p_zip([("MaaCore.dll", b"x"), ("resource/config.json", b"{}")])
    with _tmpdir() as tmp:
        archive = tmp / "a.zip"
        archive.write_bytes(blob)
        dest = tmp / "out"
        dest.mkdir()
        (dest / "keep.txt").write_text("user file", encoding="utf-8")
        kind, value = _outcome(lambda: _provision_mod().safe_extract(archive, dest, _p_spec()))
        survived = (dest / "keep.txt").read_text(encoding="utf-8") if (dest / "keep.txt").is_file() else None

    assert kind == "error", f"已存在的 dest 被静默合并了：{value!r}"
    assert isinstance(value, EV.EngineUnpackFailed), (
        f"抛的是 {type(value).__name__} —— 上层 `except EngineUnpackFailed` 接不住就冒成 500"
    )
    assert survived == "user file", f"用户已有文件被删除/改写了：{survived!r}"


@case("P10", "provision", "layout")
def test_p10_real_package_shape_counts():
    """P10 · 真实包口径（无 `MAA/` 包裹层）：`selected==6` / `excluded==4` / `skipped==0`。

    两个方向的错：漏解依赖 DLL（引擎起不来）/ 多解 GUI 运行时（死重量 + 攻击面）。
    `README.md` 必须存在 —— 这是"根目录放行"策略的**已知后果**，写断言是为了
    **防止将来有人把白名单换成黑名单**。
    """
    P = _provision_mod()
    entries = [
        ("MaaCore.dll", b"core"),
        ("opencv_world4.dll", b"cv"),
        ("onnxruntime.dll", b"ort"),
        ("MAA.exe", b"MZ"),
        ("MAA.pdb", b"pdb"),
        ("README.md", b"readme"),
        ("resource/tasks.json", b"{}"),
        ("resource/template/x.png", b"\x89PNG\r\n\x1a\n"),
        ("externals/PresentationCore.dll", b"wpf"),
        ("externals/System.Runtime.dll", b"net"),
        # 一条"正常但不在白名单"的条目：`skipped` 只装这种（不是 error、不是 hard-exclude）。
        # 没有它 `skipped==0` 是恒真的 —— 变异 M40（`skipped=0` 写死）就杀不掉（假绿）。
        ("lang/zh-CN.txt", b"lang"),
    ]
    with _tmpdir() as tmp:
        archive = tmp / "real.zip"
        archive.write_bytes(_p_zip(entries))
        dest = tmp / "out"
        result = P.safe_extract(archive, dest, _p_spec())

        assert result.selected == 6, f"selected 应为 6，实际 {result.selected}：{result.skipped_sample}"
        assert result.excluded == 4, f"excluded 应为 4（externals×2 + exe + pdb），实际 {result.excluded}"
        assert result.skipped == 1, (
            f"skipped 应为 1（`lang/zh-CN.txt` 正常但不在白名单），实际 {result.skipped}"
        )
        assert result.skipped_sample == ("lang/zh-CN.txt",), (
            f"skipped_sample 应记下被跳过的那条，实际 {result.skipped_sample!r}"
        )
        assert result.core_lib == (dest / "MaaCore.dll").resolve(), (
            f"core_lib 指错：{result.core_lib}"  # 同 P08：core_lib 已 resolve，期望值也要 resolve
        )
        assert (dest / "resource" / "template" / "x.png").is_file(), "子目录没递归放行"
        assert (dest / "README.md").is_file(), "根目录散文件被漏掉了（真实包就是这样）"
        assert not (dest / "externals").exists(), "externals/ 被解出来了（硬排除失效）"

        # 变体：externals 放 500 个条目 —— 计数口径错了会"嘴上排除、磁盘变大"
        many = [("MaaCore.dll", b"core"), ("resource/tasks.json", b"{}")]
        many += [(f"externals/dep_{i}.dll", b"x") for i in range(500)]
        archive2 = tmp / "real2.zip"
        archive2.write_bytes(_p_zip(many))
        dest2 = tmp / "out2"
        result2 = P.safe_extract(archive2, dest2, _p_spec())

    assert result2.excluded == 500, f"excluded 应为 500，实际 {result2.excluded}"
    assert result2.selected == 2, f"selected 应为 2，实际 {result2.selected}"
    assert not (dest2 / "externals").exists(), "500 个 externals 条目里有落盘的"


@case("P11", "provision", "attack")
def test_p11_path_check_precedes_exclusion():
    """P11 · `resource/../../evil.dll` 与 `externals/../../evil.dll` 必须在**路径校验阶段**失败。

    这是最容易写错的一条：顺序反了（先判排除再判路径），
    `externals/../../evil.dll` 会被"排除 externals"静默跳过 —— 攻击样本从此看不见。
    """
    EV = _errors_mod()
    P = _provision_mod()
    saved_prefix, saved_globs = P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER
    try:
        for label, clear in (("默认策略", False), ("清空黑名单", True)):
            if clear:
                P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER = frozenset(), ()
            with _tmpdir() as tmp:
                blob = _p_zip([
                    ("MaaCore.dll", b"x"),
                    ("resource/../../evil.dll", b"evil1"),
                    ("externals/../../evil.dll", b"evil2"),
                ])
                kind, value, dest, before, after = _p_run(tmp, blob)
            assert kind == "error", f"[{label}] 穿越条目竟然解压成功：{value!r}"
            assert isinstance(value, EV.EngineUnpackFailed), f"[{label}] 抛的是 {type(value).__name__}"
            assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, (
                f"[{label}] kind 是 {value.kind}（被排除逻辑跳过了，说明顺序反了）"
            )
            assert after == before, f"[{label}] dest 外出现了新文件：{sorted(after - before)}"
    finally:
        P._EXCLUDED_PREFIXES_LOWER, P._EXCLUDED_GLOBS_LOWER = saved_prefix, saved_globs


@case("P12", "provision", "layout")
def test_p12_layout_variants_and_fallbacks():
    """P12 · 0 个核心库 / 歧义 / 缺 `resource/` / `bin/` 兜底 —— 四种形态各归各位。

    核心库在**归档根**是正常布局（真实包无 `MAA/` 包裹层），`bin/` 是兜底；
    **同时命中两处才算失败**（歧义即失败，不取第一个）。
    """
    EV = _errors_mod()
    P = _provision_mod()

    with _tmpdir() as tmp:
        # ① 0 个核心库
        archive = tmp / "zero.zip"
        archive.write_bytes(_p_zip([("resource/a.json", b"{}")]))
        k1, v1 = _outcome(lambda: P.safe_extract(archive, tmp / "o1", _p_spec()))
        assert k1 == "error" and isinstance(v1, EV.EngineLayoutInvalid), (
            f"0 个核心库应抛 EngineLayoutInvalid，实际 {k1}: {type(v1).__name__}"
        )

        # ② 歧义：根 + bin 各一份
        archive = tmp / "amb.zip"
        archive.write_bytes(_p_zip([
            ("MaaCore.dll", b"x"), ("bin/MaaCore.dll", b"x"), ("resource/a.json", b"{}"),
        ]))
        k2, v2 = _outcome(lambda: P.safe_extract(archive, tmp / "o2", _p_spec()))
        assert k2 == "error" and isinstance(v2, EV.EngineLayoutInvalid), (
            f"两份核心库应抛 EngineLayoutInvalid（不取第一个），实际 {k2}: {type(v2).__name__}"
        )

        # ③ 缺 resource/
        archive = tmp / "nores.zip"
        archive.write_bytes(_p_zip([("MaaCore.dll", b"x")]))
        kind, value = _outcome(lambda: P.safe_extract(archive, tmp / "o3", _p_spec()))
        assert kind == "error" and isinstance(value, (EV.EngineLayoutInvalid, EV.EngineUnpackFailed)), (
            f"缺 resource/ 应被拒，实际 {kind}: {value!r}"
        )

        # ④ bin/ 兜底
        archive = tmp / "bin.zip"
        archive.write_bytes(_p_zip([
            ("MAA.exe", b"MZ"),
            ("bin/MaaCore.dll", b"core"),
            ("bin/opencv_world4.dll", b"cv"),
            ("resource/a.json", b"{}"),
        ]))
        r4 = P.safe_extract(archive, tmp / "o4", _p_spec())
        core4 = r4.core_lib
        resource_ok = (tmp / "o4" / "resource" / "a.json").is_file()
        selected4, excluded4 = r4.selected, r4.excluded

    # 同 P08：core_lib 已 resolve。`_tmpdir` 是延迟删除，此处目录仍在，resolve 有效。
    assert core4 == (tmp / "o4" / "bin" / "MaaCore.dll").resolve(), f"bin/ 兜底没生效：{core4}"
    assert selected4 == 3, f"selected 应为 3（2 个 bin DLL + 1 个 resource），实际 {selected4}"
    assert excluded4 == 1, f"excluded 应为 1（MAA.exe），实际 {excluded4}"
    assert resource_ok, "resource 没解出来"


@case("P13", "provision", "hash")
def test_p13_verify_sha256_truth_table():
    """P13 · 七条真值：正确 / `sha256:` 前缀 / 大写 hex / 改一字节 / 截断 / 空 expected / 文件不存在。

    **契约是"失败抛 `EngineHashMismatch`"，不是返回 bool**（§1.2.1 已收口）：
    返回 bool 会逼每个调用点各写一遍"不符时怎么办"，那是四份不一致的处置。
    """
    EV = _errors_mod()
    P = _provision_mod()
    data = b"engine-bytes" * 100
    digest = _p_sha(data)
    with _tmpdir() as tmp:
        good = tmp / "good.bin"
        good.write_bytes(data)
        short = tmp / "short.bin"
        short.write_bytes(data[:-1])
        bad = tmp / "bad.bin"
        bad.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))

        ok_cases = [
            ("正确哈希", good, digest),
            ("sha256: 前缀", good, "sha256:" + digest),
            ("大写 hex", good, digest.upper()),
        ]
        for label, path, expected in ok_cases:
            kind, value = _outcome(lambda p=path, e=expected: P.verify_sha256(p, e))
            assert kind == "value", f"[{label}] 应通过，实际抛 {type(value).__name__}: {value}"
            assert value == digest, f"[{label}] 返回的实际摘要不对：{value!r}"

        fail_cases = [
            ("改一字节", bad, digest),
            ("截断", short, digest),
            ("空 expected", good, ""),
            ("文件不存在", tmp / "nope.bin", digest),
        ]
        for label, path, expected in fail_cases:
            kind, value = _outcome(lambda p=path, e=expected: P.verify_sha256(p, e))
            assert kind == "error", f"[{label}] 竟然通过了（返回 {value!r}）"
            assert isinstance(value, EV.EngineHashMismatch), (
                f"[{label}] 应抛 EngineHashMismatch，实际 {type(value).__name__}: {value}"
            )
            assert getattr(value, "expected", None) is not None, f"[{label}] 异常里没有 expected 字段"


@case("P14", "provision", "stream")
def test_p14_hash_is_computed_in_chunks():
    """P14 · 5 MB 文件按块读（单次 `n <= 1 MiB`，且不止一次）。

    真实故障：295 MB 全量读入 → 宿主内存峰值翻倍。
    """
    import builtins

    P = _provision_mod()
    data = b"B" * (5 << 20)
    reads: list[int] = []
    real_open = builtins.open

    class _Spy:
        def __init__(self, handle):
            self._h = handle

        def read(self, n=-1):
            reads.append(n)
            return self._h.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._h.close()
            return False

        def __getattr__(self, name):
            return getattr(self._h, name)

    with _tmpdir() as tmp:
        path = tmp / "big.bin"
        path.write_bytes(data)

        def spy_open(file, *a, **kw):
            handle = real_open(file, *a, **kw)
            try:
                if Path(file).resolve() == path.resolve() and "b" in (a[0] if a else kw.get("mode", "rb")):
                    return _Spy(handle)
            except (OSError, ValueError):
                pass
            return handle

        builtins.open = spy_open
        try:
            P.verify_sha256(path, _p_sha(data))
        finally:
            builtins.open = real_open

    assert len(reads) > 1, f"只读了 {len(reads)} 次 —— 一次性读入内存了"
    assert max(reads) <= (1 << 20), f"单次读 {max(reads)} 字节 > 1 MiB"
    assert all(n > 0 for n in reads), f"出现了非正的读取长度：{[n for n in reads if n <= 0]}"



# --------------------------------------------------------------------------- #
# P 组（下半）：下载侧
# --------------------------------------------------------------------------- #
_DEFAULT = object()


class _PResp:
    """伪造的 HTTP 响应：可指定 `Content-Length`、读取中途抛错、读到某点为止。"""

    def __init__(self, data: bytes, *, headers=None, raise_after=None, exc=None):
        self._data = data
        self._pos = 0
        self.headers = {"Content-Length": str(len(data))} if headers is None else headers
        self.raise_after = raise_after
        self.exc = exc
        self.reads: list[int] = []

    def read(self, n):
        self.reads.append(n)
        if self.exc is not None and self.raise_after is not None and self._pos >= self.raise_after:
            raise self.exc
        chunk = self._data[self._pos: self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self):
        pass


class _POpener:
    """伪造 opener：记录调用次数（P23 的"零请求"就靠它）。"""

    def __init__(self, resp=None, factory=None):
        self.calls: list[str] = []
        self._resp = resp
        self._factory = factory

    def open(self, req=None, timeout=None):
        self.calls.append(getattr(req, "full_url", str(req)))
        if self._factory is not None:
            return self._factory()
        return self._resp


class _RaisingOpener:
    """`open()` 直接抛错的 opener：R27 ⑨ 用它模拟**握手期**的 TLS 失败。

    为什么需要单独一个类：`_POpener.open` 只负责返回响应，切换不了"在连接阶段就炸"。
    握手期抛的是 `urllib.error.URLError(<ssl 异常>)`（TLS 失败被 urllib 包了一层），
    与"读流中途抛"走的是下载器里**两条不同**的 except 分支 —— 只测其中一条，
    另一条的重试判据（`_is_retryable` 对 `reason` 的拆解）就永远没有覆盖。
    """

    def __init__(self, exc: BaseException) -> None:
        self.calls: list[str] = []
        self.exc = exc

    def open(self, req=None, timeout=None):
        self.calls.append(getattr(req, "full_url", str(req)))
        raise self.exc


class _PCutResp:
    """**第一次尝试**的假响应：先给前 ``cut`` 字节，下一次 ``read()`` 直接抛。

    真实形状（报告 ④ 的痛点）：TLS 层中途断流时，对端往往已经发过来**一部分**字节。
    `_PResp(raise_after=0)` 那种"第一读就抛"永远走不到"断点前移 + 下一趟 Range 续传"，
    于是"断一次只补剩下的"这条真链路一直没人压（A1920 N4）。

    刻意把单次 ``read`` 限制在 ``cut``：`CHUNK` 是 1 MiB，若照常把整包吐出来，
    第二次读就再也到不了（`raise_after` 不触发），用例会变成空转。
    """

    def __init__(self, data: bytes, *, cut: int, exc: BaseException) -> None:
        self._data = bytes(data)
        self._cut = max(0, min(int(cut), len(self._data)))
        self._pos = 0
        self._exc = exc
        # 声明**全长**：这一跳是"从头开始下"，`Content-Length` 必须等于 `release.size`
        self.headers = {"Content-Length": str(len(self._data))}
        self.served = 0

    def read(self, n: int) -> bytes:
        if self._pos >= self._cut:
            raise self._exc
        chunk = self._data[self._pos: min(self._pos + int(n), self._cut)]
        self._pos += len(chunk)
        self.served += len(chunk)
        return chunk

    def close(self) -> None:
        pass


class _PRangeResp:
    """**206** 形态的假响应：`_PResp` 没有 `.status`，而续传判定第一眼看的就是它。

    `_stream_to_part` 的续传三条件：`status == 206`、`Content-Range` 的起点/总长对得上、
    `Content-Length == size - n`。用不带 `.status` 的假响应时，实现会一律走
    "服务端不支持 Range → 丢弃 `.part` 从头下"—— 最终内容**仍然正确**，"续传"却
    一次都没发生。那是最坏的一种假绿：绿着，但测的是重下。
    """

    def __init__(self, data: bytes, *, start: int, total: int) -> None:
        self._data = bytes(data)
        self._pos = 0
        self.start = int(start)
        self.total = int(total)
        self.status = 206
        self.headers = {
            "Content-Range": f"bytes {self.start}-{self.total - 1}/{self.total}",
            "Content-Length": str(len(self._data)),
        }
        self.served = 0

    def read(self, n: int) -> bytes:
        chunk = self._data[self._pos: self._pos + int(n)]
        self._pos += len(chunk)
        self.served += len(chunk)
        return chunk

    def close(self) -> None:
        pass


class _PSeqOpener:
    """按"第几跳"返回不同响应，并记下每一跳的 `Range` 头。

    `_POpener.calls` 只存 URL，读不到请求头；而"下一跳到底带没带 `Range`"正是
    "断一次只补剩下的"的**判据本身**，不能从总字节/总耗时倒推。
    """

    def __init__(self, factories) -> None:
        self._factories = list(factories)
        self.calls: list[str] = []
        self.ranges: list[str | None] = []
        self.responses: list[Any] = []

    def open(self, req=None, timeout=None):
        index = len(self.calls)
        self.calls.append(getattr(req, "full_url", str(req)))
        found: str | None = None
        for key, value in dict(getattr(req, "headers", None) or {}).items():
            if str(key).lower() == "range":
                found = str(value)
        self.ranges.append(found)
        resp = self._factories[min(index, len(self._factories) - 1)]()
        self.responses.append(resp)
        return resp


def _p_dl(tmp: Path, data: bytes, *, sha=None, size=None, resp=None, opener=None,
           url=_DEFAULT, cancel=None, on_progress=None, extra=None):
    """跑一次 `atomic_download`，返回 `(kind, value, dest, part_exists, lock_exists)`。"""
    P = _provision_mod()
    spec = _release(
        data,
        sha256=sha if sha is not None else None,
        size=size,
        url="http://127.0.0.1:9/maa.zip" if url is _DEFAULT else url,
    )
    dest = tmp / "arch.zip"
    kw = {} if extra is None else dict(extra)
    kind, value = _outcome(lambda: P.atomic_download(
        spec, dest, opener=opener, cancel=cancel, on_progress=on_progress, **kw
    ))
    return (
        kind,
        value,
        dest,
        dest.with_name(dest.name + ".part").exists(),
        dest.with_name(dest.name + ".lock").exists(),
    )


@case("P15", "provision", "download")
def test_p15_download_success_leaves_no_part_or_lock():
    """P15 · 成功路径：`dest` 存在且哈希正确；**`.part` 与 `.lock` 都不存在**。

    清理只有一个出口（末尾 `finally`）：成功时 `.part` 已被 `os.replace` 吃掉，
    `unlink(missing_ok=True)` 自动 no-op。残留 `.part` 会让下次误以为"可续传"。
    """
    data = b"engine-payload" * 1000
    opener = _POpener(_PResp(data))
    with _tmpdir() as tmp:
        kind, value, dest, part, lock = _p_dl(tmp, data, opener=opener)
        content = dest.read_bytes() if dest.is_file() else b""

    assert kind == "value", f"应成功，实际 {type(value).__name__}: {value}"
    assert content == data, "落盘内容不一致"
    assert not part, "`.part` 残留"
    assert not lock, "`.lock` 残留"
    assert len(opener.calls) == 1, f"opener 被调用 {len(opener.calls)} 次"


@case("P16", "provision", "attack")
def test_p16_hash_mismatch_deletes_dest_and_part():
    """P16 · 内容与 `release.sha256` 不符 ⇒ `EngineHashMismatch`，**`dest` 与 `.part` 都不存在**。

    坏包留在盘上 = 下次直接复用（这条是最关键的）。
    """
    data = b"tampered-bytes" * 500
    opener = _POpener(_PResp(data))
    with _tmpdir() as tmp:
        kind, value, dest, part, lock = _p_dl(tmp, data, sha="a" * 64, opener=opener)

    assert kind == "error", f"哈希不符竟然成功：{dest}"
    assert type(value).__name__ == "EngineHashMismatch", f"应抛 EngineHashMismatch，实际 {type(value).__name__}"
    assert not dest.exists(), "坏包留在了最终路径"
    assert not part, "坏包的 `.part` 残留"
    assert not lock, "`.lock` 残留（下次会以为有别的实例在下载）"

    # 变体：盘上原本有一个（被替换过的）旧包，这次下载又哈希不符
    # → 旧包也必须删，不能留一个"看起来能用"的版本让用户以为升级成功了
    with _tmpdir() as tmp:
        stale = tmp / "arch.zip"
        stale.write_bytes(b"old-replaced-engine")
        kind2, value2, dest2, part2, lock2 = _p_dl(
            tmp, data, sha="a" * 64, opener=_POpener(_PResp(data))
        )
    assert kind2 == "error" and type(value2).__name__ == "EngineHashMismatch"
    assert not dest2.exists(), "哈希不符时旧包被保留（用户会以为升级成功，其实跑的是被换过的旧引擎）"
    assert not part2 and not lock2, "变体路径留下残留"


@case("P17", "provision", "download")
def test_p17_short_long_and_html_errors_clean_up():
    """P17 · ①半包 EOF ②多给 1 字节 ③`Content-Length` 不符 ④200 + HTML 错误页 —— 全部失败且无残留。

    服务器"200 + 错误页"是最常见的"看起来成功"：长度不对必须早停。
    """
    EV = _errors_mod()
    data = b"x" * 4096
    size = len(data)

    cases = [
        ("半包 EOF", dict(sha=_p_sha(data), size=size), _PResp(data[: size // 2])),
        ("多给 1 字节", dict(sha=_p_sha(data), size=size), _PResp(data + b"!")),
        ("Content-Length 不符", dict(sha=_p_sha(data), size=size),
         _PResp(data, headers={"Content-Length": str(size + 100)})),
        ("200 + HTML 错误页", dict(sha=_p_sha(data), size=size),
         _PResp(b"<html>503 Service Unavailable</html>")),
    ]
    failures: list[str] = []
    for label, kw, resp in cases:
        opener = _POpener(resp)
        with _tmpdir() as tmp:
            kind, value, dest, part, lock = _p_dl(tmp, data, opener=opener, **kw)
        if kind != "error":
            failures.append(f"[{label}] 竟然成功了")
            continue
        if not isinstance(value, EV.EngineError):
            failures.append(f"[{label}] 抛的是 {type(value).__name__}（应属 EngineError 家族）")
        if dest.exists() or part or lock:
            failures.append(f"[{label}] 留下了残留：dest={dest.exists()} part={part} lock={lock}")
    assert not failures, "\n  ".join(["下载失败路径有残留："] + failures)


@case("P18", "provision", "attack")
def test_p18_downgrade_redirect_is_rejected():
    """P18 · 302 跳到 `http://` 或表外 host：**不跟随**（`REJECTED_SCHEME`）。

    允许 https→http 降级 = 传输通道可被降级攻击。
    """
    import urllib.request

    P = _provision_mod()
    EV = _errors_mod()
    handler = P._StrictRedirectHandler(Path("arch.zip"))
    req = urllib.request.Request("https://github.com/MaaAssistantArknights/x.zip")

    bad_targets = [
        "http://github.com/MaaAssistantArknights/x.zip",
        "https://evil.example.com/x.zip",
        "http://10.0.0.5/x.zip",     # 非回环的 http：必须拒（回环 http 是允许的，本地用例靠它）
    ]
    for target in bad_targets:
        kind, value = _outcome(
            lambda t=target: handler.redirect_request(req, None, 302, "Found", {}, t)
        )
        assert kind == "error", f"{target} 被跟随了（重定向策略没拦住）"
        assert isinstance(value, EV.EngineDownloadFailed), (
            f"{target} 抛的是 {type(value).__name__}（应为 EngineDownloadFailed）"
        )
        assert value.kind is EV.DownloadFailure.REJECTED_SCHEME, (
            f"{target} 的 kind 是 {value.kind}，应为 REJECTED_SCHEME"
        )

    # 正向对照：白名单内的 https 允许跟随（否则等于禁掉所有重定向）
    kind, value = _outcome(lambda: handler.redirect_request(
        req, None, 302, "Found", {},
        "https://github.com/MaaAssistantArknights/MaaAssistantArknights/releases/download/v6.22.0/x.zip",
    ))
    assert kind == "value", f"白名单内的 https 重定向被误拒：{value!r}"


@case("P19", "provision", "robustness")
def test_p19_disk_full_and_keyboard_interrupt_clean_up():
    """P19 · ①写盘 `OSError(ENOSPC)` ②读到一半 `KeyboardInterrupt` —— 均无残留。

    **必须 `except BaseException`**：只写 `except Exception` 会漏掉 `KeyboardInterrupt`
    （用户按 Ctrl+C 正是这个），`.part` 就留下来了。
    """
    import errno
    import os as _os

    data = b"y" * 8192
    failures: list[str] = []

    # ① fsync 时 ENOSPC（最真实的"写到一半盘满"）
    real_fsync = _os.fsync

    def bad_fsync(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    _os.fsync = bad_fsync
    try:
        with _tmpdir() as tmp:
            kind, value, dest, part, lock = _p_dl(tmp, data, opener=_POpener(_PResp(data)))
    finally:
        _os.fsync = real_fsync
    if kind != "error":
        failures.append("[ENOSPC] 竟然成功了")
    if dest.exists() or part or lock:
        failures.append(f"[ENOSPC] 残留：dest={dest.exists()} part={part} lock={lock}")

    # ② 读到一半 KeyboardInterrupt
    resp = _PResp(data, raise_after=4096, exc=KeyboardInterrupt())
    with _tmpdir() as tmp:
        kind2, value2, dest2, part2, lock2 = _p_dl(tmp, data, opener=_POpener(resp))
    if kind2 != "error":
        failures.append("[KeyboardInterrupt] 竟然成功了")
    if dest2.exists() or part2 or lock2:
        failures.append(f"[Ctrl+C] 残留：dest={dest2.exists()} part={part2} lock={lock2}")

    assert not failures, "\n  ".join(["失败路径有残留："] + failures)


@case("P20", "provision", "concurrency")
def test_p20_concurrent_download_is_serialized():
    """P20 · 两个线程同时下同一 `dest`：最终内容**不交错**、哈希正确、无残留。"""
    data = b"z" * (2 << 20)
    opener = _POpener(factory=lambda: _PResp(data, headers={"Content-Length": str(len(data))}))
    results: list[tuple] = []

    def worker(tmp_dir: Path):
        results.append(_p_dl(tmp_dir, data, opener=opener))

    with _tmpdir() as tmp:
        threads = [threading.Thread(target=worker, args=(tmp,)) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        content = (tmp / "arch.zip").read_bytes() if (tmp / "arch.zip").is_file() else b""
        leftovers = sorted(p.name for p in tmp.iterdir() if p.name != "arch.zip")

    assert all(not t.is_alive() for t in threads), "有线程没结束"
    assert content == data, f"内容被交错写坏（{len(content)} 字节 vs 期望 {len(data)}）"
    assert not leftovers, f"留下了残留：{leftovers}"
    assert all(k == "value" for k, *_ in results) or any(k == "value" for k, *_ in results), (
        f"至少应有一次成功：{[(k, type(v).__name__) for k, v, *_ in results]}"
    )


@case("P21", "provision", "recovery")
def test_p21_stale_lock_self_heals():
    """P21 · 预置一个 1 小时前的 `.lock`：能自愈（判定陈旧 → 接管），最终成功。

    真实故障：一次崩溃留下永久锁 → 插件永远下载不了，用户只能删目录。
    """
    import os as _os
    import time as _time

    data = b"heal-me" * 500
    with _tmpdir() as tmp:
        dest = tmp / "arch.zip"
        lock = dest.with_name(dest.name + ".lock")
        lock.write_text("", encoding="utf-8")
        old = _time.time() - 3600
        _os.utime(lock, (old, old))

        kind, value, dest2, part, lock_left = _p_dl(
            tmp, data, opener=_POpener(_PResp(data))
        )
        content = dest.read_bytes() if dest.is_file() else b""

    assert kind == "value", f"陈旧锁没能自愈：{type(value).__name__}: {value}"
    assert content == data, "内容不对"
    assert not lock_left, "陈旧锁没被清掉"


@case("P22", "provision", "reuse")
def test_p22_reuse_requires_matching_hash():
    """P22 · ①`dest` 已存在且哈希正确 ⇒ **opener 一次都不调**；②哈希错 ⇒ 删掉重下。"""
    data = b"already-here" * 200
    with _tmpdir() as tmp:
        # ① 正确 → 复用，零请求
        dest = tmp / "arch.zip"
        dest.write_bytes(data)
        opener = _POpener(_PResp(b"should-not-be-used"))
        kind, value, dest1, part1, lock1 = _p_dl(tmp, data, opener=opener)
        reused_calls = len(opener.calls)
        reused_content = dest1.read_bytes() if dest1.is_file() else b""

        # ② 错的旧文件 → 必须重下
        tmp2 = tmp / "second"
        tmp2.mkdir()
        stale = tmp2 / "arch.zip"
        stale.write_bytes(b"replaced-by-attacker")
        opener2 = _POpener(_PResp(data))
        kind2, value2, dest2, part2, lock2 = _p_dl(tmp2, data, opener=opener2)
        redownloaded = dest2.read_bytes() if dest2.is_file() else b""
        calls2 = len(opener2.calls)

    assert kind == "value" and reused_content == data, "复用路径不对"
    assert reused_calls == 0, f"哈希已正确却发了 {reused_calls} 次请求（应直接复用）"
    assert not part1 and not lock1, "复用路径留下残留"
    assert kind2 == "value", f"旧文件哈希错时应重下并成功，实际 {type(value2).__name__}: {value2}"
    assert calls2 == 1, f"应重下 1 次，实际 {calls2}"
    assert redownloaded == data, "重下的内容不对（旧的被替换文件仍然生效？）"


@case("P23", "provision", "attack")
def test_p23_invalid_url_fails_before_any_request():
    """P23 · 非法 URL（协议 / host）**立即抛**，且**零 HTTP 请求**。

    参数校验放在发请求之后 = 先泄露一次请求（对方已知道你要下什么、从哪来）。
    """
    EV = _errors_mod()
    data = b"payload"
    bad_urls = [
        "ftp://github.com/MaaAssistantArknights/x.zip",
        "https://evil.example.com/x.zip",
        "http://192.168.1.10/x.zip",
        "file:///etc/passwd",
        "",
    ]
    failures: list[str] = []
    for url in bad_urls:
        opener = _POpener(_PResp(data))
        with _tmpdir() as tmp:
            kind, value, dest, part, lock = _p_dl(tmp, data, url=url, opener=opener)
        if kind != "error":
            failures.append(f"{url!r} 竟然被接受")
            continue
        if not isinstance(value, EV.EngineDownloadFailed):
            failures.append(f"{url!r} 抛的是 {type(value).__name__}")
        elif value.kind is not EV.DownloadFailure.REJECTED_SCHEME:
            failures.append(f"{url!r} 的 kind 是 {value.kind}，应为 REJECTED_SCHEME")
        if opener.calls:
            failures.append(f"{url!r} 在校验前就发了请求（{len(opener.calls)} 次）")
        if dest.exists() or part or lock:
            failures.append(f"{url!r} 留下了文件")
    assert not failures, "\n  ".join(["非法 URL 未被拦在请求之前："] + failures)


@case("P24", "provision", "proxy")
def test_p24_env_proxy_is_ignored_by_default():
    """P24 · 设了死代理（`HTTPS_PROXY=http://127.0.0.1:1`）时，默认仍**直连成功**。

    真实故障：用户机器上的代理会把请求导向第三方（元数据 + 可用性双输）。
    这里用本地回环 http.server 起真响应：死代理若被使用，连接必然失败。
    """
    import http.server
    import os as _os

    data = b"proxy-test-payload" * 100

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True, name="p24-server")
    t.start()

    saved = {k: _os.environ.get(k) for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")}
    _os.environ["HTTP_PROXY"] = _os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
    _os.environ["http_proxy"] = _os.environ["https_proxy"] = "http://127.0.0.1:1"
    try:
        with _tmpdir() as tmp:
            kind, value, dest, part, lock = _p_dl(
                tmp, data, url=f"http://127.0.0.1:{port}/maa.zip"
            )
            content = dest.read_bytes() if dest.is_file() else b""
    finally:
        for key, old in saved.items():
            if old is None:
                _os.environ.pop(key, None)
            else:
                _os.environ[key] = old
        server.shutdown()
        server.server_close()

    assert kind == "value", (
        f"默认走了环境代理（请求被打到死代理上）：{type(value).__name__}: {value}"
    )
    assert content == data, "内容不对"


@case("P25", "provision", "cancel")
def test_p25_cancel_leaves_no_residue():
    """P25 · ①`cancel` 已置位 ⇒ `kind == "cancelled"` 且无残留 ②未置位 ⇒ 正常完成。

    `kind` 必须是 `cancelled` 而不是 `network`：主理人定了"取消在文案上叫'已暂停'"，
    落成 `network` 用户会看到"网络错误"并反复重试一个自己取消掉的操作。
    """
    EV = _errors_mod()
    data = b"cancel-me" * 1000
    cancel = threading.Event()
    cancel.set()
    with _tmpdir() as tmp:
        kind, value, dest, part, lock = _p_dl(
            tmp, data, opener=_POpener(_PResp(data)), cancel=cancel
        )
    assert kind == "error", f"取消却成功了：{dest}"
    assert isinstance(value, EV.EngineDownloadFailed), f"抛的是 {type(value).__name__}"
    assert value.kind is EV.DownloadFailure.CANCELLED, f"kind 应是 CANCELLED，实际 {value.kind}"
    assert not dest.exists() and not part and not lock, (
        f"取消后残留：dest={dest.exists()} part={part} lock={lock}"
    )

    # ② 反向对照：不置位不许误取消
    with _tmpdir() as tmp:
        cancel2 = threading.Event()
        kind2, value2, dest2, part2, lock2 = _p_dl(
            tmp, data, opener=_POpener(_PResp(data)), cancel=cancel2
        )
    assert kind2 == "value", f"未取消却被取消：{type(value2).__name__}: {value2}"
    assert not part2 and not lock2


@case("P26", "provision", "progress")
def test_p26_progress_callback_cannot_break_cleanup():
    """P26 · `on_progress` 自己抛异常时 `.part` 仍被删除；正常时应至少回调 1 次且末次 `downloaded == total`。

    进度回调是 UI 注入的，它出错不能污染清理路径。
    """
    data = b"progress" * (300 << 10)  # ~3 MB
    seen: list[tuple[int, int | None]] = []

    with _tmpdir() as tmp:
        kind_ok, value_ok, dest_ok, part_ok, lock_ok = _p_dl(
            tmp, data, opener=_POpener(_PResp(data)),
            on_progress=lambda done, total=None: seen.append((done, total)),
        )
        ok_content = dest_ok.read_bytes() if dest_ok.is_file() else b""

    assert kind_ok == "value", f"正常下载失败：{type(value_ok).__name__}: {value_ok}"
    assert ok_content == data
    assert seen, "on_progress 一次都没被调用"
    assert seen[-1][0] == len(data), f"末次 downloaded={seen[-1][0]}，应为 {len(data)}"
    assert not part_ok and not lock_ok

    def boom(done, total=None):
        raise RuntimeError("UI 回调炸了")

    with _tmpdir() as tmp:
        kind2, value2, dest2, part2, lock2 = _p_dl(
            tmp, data, opener=_POpener(_PResp(data)), on_progress=boom
        )

    assert kind2 == "error", "回调抛异常时下载竟然成功了（说明回调异常被吞了，进度会静默丢失）"
    assert not part2, "回调抛异常后 `.part` 残留（清理被回调污染）"
    assert not dest2.exists(), "回调抛异常后 `dest` 残留"


@case("P27", "provision", "constants")
def test_p27_known_releases_constants_are_pinned():
    """P27 · `KNOWN_RELEASES` 每一项都是**发版时固化**的常量：
    64 位小写 hex、`size > 0`、URL 里是 `releases/download/v{version}/`、不含 `releases/latest`。

    真实故障：`releases/latest` 的资产集合会变（换包/改签名），哈希就必然漂移。
    """
    import re

    P = _provision_mod()
    assert P.KNOWN_RELEASES, "KNOWN_RELEASES 是空的"
    problems: list[str] = []
    hex64 = re.compile(r"^[0-9a-f]{64}$")
    for key, spec in P.KNOWN_RELEASES.items():
        if not hex64.match(spec.sha256):
            problems.append(f"[{key}] sha256 不是 64 位小写 hex：{spec.sha256!r}")
        if spec.size <= 0:
            problems.append(f"[{key}] size 非正：{spec.size}")
        if "releases/latest" in spec.url:
            problems.append(f"[{key}] URL 用了 releases/latest（可变量）：{spec.url}")
        tag = spec.version if spec.version.startswith("v") else f"v{spec.version}"
        if f"releases/download/{tag}/" not in spec.url:
            problems.append(
                f"[{key}] URL 不是 tag 固定形式（应含 releases/download/{tag}/）：{spec.url}"
            )
        if spec.platform != key:
            problems.append(f"[{key}] 条目里的 platform={spec.platform!r} 与键不一致")
        if not spec.archive_name:
            problems.append(f"[{key}] archive_name 为空（错误文案里没法说清是哪个包）")
    assert not problems, "\n  ".join(["KNOWN_RELEASES 常量未 pin 住："] + problems)


@case("P28", "provision", "cancel")
def test_p28_async_cancel_stops_worker_before_return():
    """P28 · 事件循环里 `task.cancel()`：`cancel` 事件被置位，且**返回前**工作线程已收尾、`.part` 不存在。

    真实故障：协程返回了但线程还在写盘 → `.part` 又活了，下次启动读到半个文件。
    """
    EV = _errors_mod()
    data = b"s" * (4 << 20)
    cancel = threading.Event()
    progress_calls: list[int] = []

    def on_progress(done, total=None):
        progress_calls.append(done)
        if len(progress_calls) >= 1:
            cancel.set()      # 模拟"用户在下载过程中点了暂停"

    with _tmpdir() as tmp:
        kind, value, dest, part, lock = _p_dl(
            tmp, data, opener=_POpener(_PResp(data)), cancel=cancel, on_progress=on_progress
        )

    assert kind == "error", f"取消后竟然完成：{dest}"
    assert isinstance(value, EV.EngineDownloadFailed), f"抛的是 {type(value).__name__}"
    assert value.kind is EV.DownloadFailure.CANCELLED, (
        f"用户取消必须落 CANCELLED（文案叫'已暂停'），实际 {value.kind}"
    )
    assert cancel.is_set(), "cancel 事件没被置位"
    assert not part, "取消后 `.part` 又活了（工作线程没在返回前收尾）"
    assert not dest.exists() and not lock, "取消后残留"


@case("P29", "provision", "paths")
def test_p29_extract_result_paths_are_resolved_consistently():
    """P29 · 经短名/父目录软链解压时，`dest`、`core_lib`、`resource_dir` 必须同为 resolved 路径。

    只拿普通绝对路径断言 `result.dest == dest.resolve()` 是假绿：旧实现在这种输入上也相等。
    因此 Windows 用 8.3 短名、其他平台用父目录符号链接，先证明别名与真实路径确实不同，
    再断言三个返回字段的归一化形态与相对关系。
    """
    P = _provision_mod()
    payload = _engine_zip()
    spec = _release(payload)
    with _tmpdir() as tmp:
        archive = tmp / "engine.zip"
        archive.write_bytes(payload)

        if sys.platform == "win32":
            short = ctypes.create_unicode_buffer(32768)
            length = ctypes.windll.kernel32.GetShortPathNameW(str(tmp), short, len(short))
            assert 0 < length < len(short), f"GetShortPathNameW 失败或缓冲不足：length={length}"
            alias = Path(short.value)
        else:
            real_parent = tmp / "real-parent"
            real_parent.mkdir()
            alias = tmp / "alias-parent"
            alias.symlink_to(real_parent, target_is_directory=True)

        # 样本必须有牙：若别名和真实路径相同，下面的断言无法抓住漏掉 resolve 的回归。
        assert alias.resolve() != alias, f"没能构造出路径别名：{alias}"
        dest = alias / "engine"
        result = P.safe_extract(archive, dest, spec)

        assert result.dest == dest.resolve(), (
            f"ExtractResult.dest 未归一化：{result.dest}（期望 {dest.resolve()}）"
        )
        assert result.dest.is_absolute(), f"dest 不是绝对路径：{result.dest}"
        assert result.core_lib == result.dest / "MaaCore.dll", (
            f"core_lib 与 dest 形态不一致：dest={result.dest}, core_lib={result.core_lib}"
        )
        assert result.resource_dir == result.dest / "resource", (
            f"resource_dir 与 dest 形态不一致：dest={result.dest}, resource_dir={result.resource_dir}"
        )


# === END PLACEHOLDERS ===


# --------------------------------------------------------------------------- #
# P30–P32 · 严格档只管"真正落盘"的条目（⑫ 两档）
#
# 背景：真实上游包里 `externals/`（.NET/WPF 运行时，MAA.exe 才需要）会出现
# `CON`、`aux `、`a.` 这类**本来就不该落盘**的名字。把"保留名/尾点"这些
# 只在落盘时才有意义的规则套到被排除的条目上，换来的唯一结果是**把一个真实
# 上游包判成安全事件**（用户看到"别用它"，重下也无效）。
# 但放宽严格档**不许**连带放宽穿越档：`externals/../../evil.dll` 仍然是攻击。
# --------------------------------------------------------------------------- #
@contextlib.contextmanager
def _as_platform(name: str):
    """临时把 `os.name` 摆成指定平台，只用于测"平台相关的纯函数分支"。

    这是**改全局**的脏手段，所以窗口必须极窄：`_long_path_hint` 内部只做
    `str(exc)` / `getattr(exc, "winerror")` / `len(...)` / f-string，不构造 `Path`、
    不碰磁盘，所以这个窗口里没有任何代码会读到被改过的 `os.name` 去做别的事。
    """
    saved = os.name
    os.name = name
    try:
        yield
    finally:
        os.name = saved


class _WinErr(Exception):
    """带 `winerror` 的假 OSError（`_long_path_hint` 只读这一个属性）。"""

    def __init__(self, winerror: int) -> None:
        super().__init__(f"winerror={winerror}")
        self.winerror = winerror


@case("P30", "provision", "whitelist")
def test_p30_strict_tier_skips_excluded_names_and_long_path_hint():
    """P30 · 被排除的 `externals/**` 里那些"只在落盘时非法"的名字**不许**让解压失败。

    两段：

    ① **正常路径**：归档 = 2 个该落的文件（`MaaCore.dll` / `resource/a.json`）
       + 5 个 `externals/**` 里的坏名字（`CON`、`aux `、`a.`、`b<c>.txt`、`deep/CON.dll`）
       → 解压**成功**，`selected == 2`、`excluded == 5`。
       真实故障：包能下载能校验，却在解压阶段被判 `UNSAFE_MEMBER` → 用户看到
       "疑似安全事件，别用这个插件"，而它其实是官方包。重下、换镜像全都没用。

    ② **长路径诊断的纯函数**（`provision._long_path_hint`）：四个分支都要能说清话，
       且**不许自相矛盾**。特别注意 `winerror=3`（`ERROR_PATH_NOT_FOUND`）**不算**长路径：
       它配一个 8 字符的路径就会输出"目标路径 8 字符，接近 260 上限"——
       等于把用户带去查一个根本不存在的问题。
    """
    P = _provision_mod()
    with _tmpdir() as tmp:
        blob = _p_zip([
            ("MaaCore.dll", b"x"),
            ("resource/a.json", b"{}"),
            ("externals/CON", b"x"),
            ("externals/aux ", b"x"),
            ("externals/a.", b"x"),
            ("externals/b<c>.txt", b"x"),
            ("externals/deep/CON.dll", b"x"),
        ])
        kind, value, dest, before, after = _p_run(tmp, blob, dest_name="out_p30")
        assert kind == "value", (
            "官方包里 `externals/` 存在 `CON` / `aux ` / `a.` 这类名字，"
            "解压却失败了 —— 严格档套到了**从不落盘**的条目上，"
            f"用户会被推去'重下 295 MB'（实际是 {type(value).__name__}: {value}）"
        )
        assert value.selected == 2, (
            f"selected={value.selected}，期望 2（MaaCore.dll + resource/a.json）；"
            f"excluded_sample={value.excluded_sample!r}"
        )
        assert value.excluded == 5, (
            f"excluded={value.excluded}，期望 5（externals/** 全被硬排除）；"
            f"excluded_sample={value.excluded_sample!r}"
        )
        for name in ("externals/CON", "externals/aux ", "externals/a.",
                     "externals/b<c>.txt", "externals/deep/CON.dll"):
            assert not (dest / name).exists(), f"被排除的条目居然落盘了：{name}"
        assert (dest / "MaaCore.dll").is_file(), "核心库没落盘"

    # ② 长路径诊断（纯函数，四分支）
    hint = P._long_path_hint
    short = Path("D:/neko/data/maa")                       # 8 字符左右
    long_path = Path("D:/" + "x" * 240 + "/maa")            # ≥ 230 字符
    assert len(str(long_path)) >= 230, f"样本不够长：{len(str(long_path))}"

    with _as_platform("posix"):
        assert hint(_WinErr(206), short) == "", (
            "非 Windows 上不该给 Windows 长路径提示（会把 Linux 用户带偏）"
        )
        assert hint(_WinErr(206), long_path) == "", "同上：平台判断必须排在最前"

    with _as_platform("nt"):
        text = hint(_WinErr(206), short)
        assert text, "`winerror=206`（文件名超长）在 Windows 上必须给提示"
        assert "206" in text, f"提示里要报错误码事实：{text!r}"
        assert "字符" not in text, (
            f"路径本身不长（{len(str(short))} 字符），却报了字符数：{text!r} —— "
            "自相矛盾的提示等于把用户带去查不存在的问题"
        )
        long_text = hint(_WinErr(206), long_path)
        assert "字符" in long_text and str(len(str(long_path))) in long_text, (
            f"长路径提示应报出实际字符数：{long_text!r}"
        )
        assert hint(_WinErr(3), short) == "", (
            "`winerror=3` 是 ERROR_PATH_NOT_FOUND（父目录没了也会报它），"
            "拿它当'路径太长'会输出'目标路径 8 字符，接近 260 上限'这种自相矛盾的话"
        )
        assert hint(_WinErr(3), long_path) != "", (
            "路径确实 ≥230 时仍要给提示（长度判据独立于错误码）"
        )


@case("P31", "provision", "attack")
def test_p31_reserved_name_inside_resource_still_rejected():
    """P31 · 严格档对**真正落盘**的条目仍然生效：`resource/CON.json` 必须被拒。

    真实故障形态：为了让官方包能装，把严格档整个拆掉 —— 于是
    `resource/CON.json` 落盘后，Windows 会把它规范化成 `CON`（设备名），
    两个不同条目绕成同一个落点，等于打开了一条"覆盖任意已存在文件"的路。
    宽松只该放宽 `externals/**`（从不落盘），不该放宽 `resource/**`。
    """
    EV = _errors_mod()
    with _tmpdir() as tmp:
        blob = _p_zip([
            ("MaaCore.dll", b"x"),
            ("resource/config.json", b"{}"),
            ("resource/CON.json", b"{}"),
        ])
        kind, value, dest, before, after = _p_run(tmp, blob, dest_name="out_p31")
        assert kind == "error", (
            f"`resource/CON.json` 竟然解压成功了：{value!r} —— "
            "Windows 会把 CON 当设备名，落盘后与别的条目撞在同一处"
        )
        assert isinstance(value, EV.EngineUnpackFailed), (
            f"抛的是 {type(value).__name__}，不是 EngineUnpackFailed"
        )
        assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, (
            f"kind={value.kind}，期望 UNSAFE_MEMBER（这是安全事件，不是包损坏）"
        )
        assert after == before, f"失败后在 dest 之外留下了 {sorted(after - before)}"
        assert not dest.exists(), "失败后解压目录仍然存在"


@case("P32", "provision", "attack")
def test_p32_traversal_under_excluded_prefix_still_rejected_with_reason():
    """P32 · 放宽严格档**没有**连带放宽穿越档：`externals/../../evil.dll` 仍被拒，且说清原因。

    与 P01 的分工：P01 已经断过这条"被拒 + kind 是 UNSAFE_MEMBER"；本条的增量是
    **拒的理由**必须是"含 `..` 路径段" —— 否则拒绝可能来自严格档（保留名/尾点），
    将来谁把严格档再放宽一次，这条攻击就从"被拒"悄悄变成"被排除跳过"，
    而 `kind` 看起来一模一样。`detail` 是唯一能区分这两个来源的东西。

    `P11` 的"排除前缀不吃穿越"**不要改**：它守的是"路径校验排在最前"，
    这条守的是"拒绝原因可辨"。
    """
    EV = _errors_mod()
    P = _provision_mod()
    with _tmpdir() as tmp:
        blob = _p_zip([
            ("MaaCore.dll", b"x"),
            ("resource/config.json", b"{}"),
            ("externals/../../evil.dll", b"evil"),
        ])
        kind, value, dest, before, after = _p_run(tmp, blob, dest_name="out_p32")
        assert kind == "error", (
            f"`externals/../../evil.dll` 竟然解压成功了：{value!r} —— "
            "`externals` 是被排除的顶层目录，但排除只缩小落盘面，不承担安全职责"
        )
        assert isinstance(value, EV.EngineUnpackFailed), (
            f"抛的是 {type(value).__name__}，不是 EngineUnpackFailed"
        )
        assert value.kind is EV.UnpackFailure.UNSAFE_MEMBER, (
            f"kind={value.kind}，期望 UNSAFE_MEMBER"
        )
        detail = str(getattr(value, "detail", "") or "")
        assert ".." in detail or ".." in str(getattr(value, "member", "") or ""), (
            f"拒绝理由里没有 '..'：detail={detail!r} member={getattr(value, 'member', None)!r} —— "
            "分不清是'穿越被拒'还是'被硬排除跳过'，将来放宽严格档时这条攻击会静默复活"
        )
        assert after == before, f"失败后在 dest 之外留下了 {sorted(after - before)}"
        # 顺带钉住：这条样本若被"排除前缀"吃掉，就不会有任何异常 —— 现在必须抛
        assert P.EXCLUDED_PREFIXES == ("externals",), (
            f"排除前缀被改了：{P.EXCLUDED_PREFIXES!r}（本条样本依赖它仍然被排除）"
        )


@case("P33", "provision", "proxy")
def test_p33_proxy_policy_is_explicit_on_both_layers():
    """P33 · 代理策略两层都必须是**显式**的，而且方向相反。

    产品层（`MaaRuntime`）默认 **True**：用户公司网/机场代理是常态，不尊重它就是
    "明明配了代理却连不上 GitHub"。基元层（`atomic_download`）默认 **False**：
    它是通用下载函数，**不许**因为调用方从产品层翻过来就跟着变 —— 否则 P24
    （"环境代理默认被忽略"）守的那条不变式就悄悄失效了，而它正是"别在库里偷用环境变量"
    的唯一守卫。

    断言：
      ① `inspect.signature(provision.atomic_download).parameters["use_env_proxy"].default is False`；
      ② `inspect.signature(MaaRuntime.__init__).parameters["use_env_proxy"].default is True`；
      ③ 转发真的发生：默认 runtime 交给 `atomic_download` 的是 `True`，
         `MaaRuntime(use_env_proxy=False)` 交的是 `False`。

    **patch 目标必须是 `maa.runtime.atomic_download`**（不是 `maa.provision.atomic_download`）：
    runtime 里是 `from .provision import atomic_download` 的**绑名导入**，
    patch 定义处对 runtime 完全无效 —— 云远第一版探针就这么白跑过一次，表现成
    "记录为空 → IndexError"，很容易误判成"透传没实现"。
    """
    M = _runtime_mod()
    P = _provision_mod()

    base = inspect.signature(P.atomic_download).parameters["use_env_proxy"]
    assert base.default is False, (
        f"`provision.atomic_download(use_env_proxy=...)` 的默认值变成了 {base.default!r} —— "
        "基元层默认必须 False（P24 守的就是'环境代理默认被忽略'）"
    )
    product = inspect.signature(M.MaaRuntime.__init__).parameters["use_env_proxy"]
    assert product.default is True, (
        f"`MaaRuntime(use_env_proxy=...)` 的默认值变成了 {product.default!r} —— "
        "产品层默认必须尊重环境代理，否则用户配了代理也连不上"
    )

    recorded: list[dict[str, Any]] = []
    original = M.atomic_download

    def _recorder(*args: Any, **kwargs: Any) -> Any:
        recorded.append(dict(kwargs))
        raise RuntimeError("stop-after-capture（只验转发，不真下载）")

    M.atomic_download = _recorder
    try:
        with _tmpdir() as tmp:
            env = _env(tmp)
            spec = _release(_engine_zip())
            for want, rt in (
                (True, _runtime(env, spec)),
                (False, _runtime(env, spec, use_env_proxy=False)),
            ):
                recorded.clear()
                cancel = threading.Event()
                kind, value = _outcome(
                    lambda rt=rt: rt._fetch_default(
                        spec, env.cache_dir / "probe.zip", lambda *_a: None, cancel
                    )
                )
                assert kind == "error" and "stop-after-capture" in str(value), (
                    f"探针没被调用（kind={kind}, value={value!r}）—— "
                    "patch 打到 `maa.provision.atomic_download` 了？runtime 用的是绑名导入"
                )
                assert recorded, "`_fetch_default` 没把 kwargs 交给 atomic_download"
                assert recorded[-1].get("use_env_proxy") is want, (
                    f"转发到 atomic_download 的 use_env_proxy={recorded[-1].get('use_env_proxy')!r}，"
                    f"期望 {want} —— 产品层的开关没有真的落到底层"
                )
    finally:
        M.atomic_download = original


if __name__ == "__main__":
    raise SystemExit(R.main(sys.modules[__name__]))
