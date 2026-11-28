# 第四轮只读审查报告 · arknights_neko_plugin

- 审计基线：`c65b52d`（`fix(provision): normalize extracted destination paths`）
- 工作区：干净；**本轮只读，不改生产代码、不产生 commit**
- 当前测试：契约 **111/111**，业务 **16/16**，冒烟通过
- 真实 SDK 复核：使用本地 N.E.K.O 沙箱（`D:\neko-sandbox\repo`，提交 `9292466`）导入当前插件，
  **exec_module 成功**，收集到 **7 个 entry + 2 个 lifecycle + 3 个 llm_tool**（共 9 个 decorated 成员）
- 结论口径：`FACT` = 本机实测；`INFERENCE` = 读码可证但未在真实 MaaCore/真机上跑；
  `needs_validation` = 需要真实宿主/设备/引擎才能最终确认

## 0. 结论先行

基础接线和入口注册面没有发现新的阻断项：当前源码能被真实 SDK 导入，入口 ID 和 lifecycle 注册正确，
7 个 entry 均为 `async def`，3 个 `@llm_tool` 与 `@plugin_entry` 可以同时保留元数据。

但这一轮发现 **3 个高优先的用户路径缺陷**，都落在“离线测试全绿、真实首启/配置/健康检查才会遇到”的区域：

| 编号 | 缺陷 | 影响 | 证据等级 |
|---|---|---|---|
| H1 | 首启自动下载完成后**不会自动连接**；`arknights_engine_repair` 也不会补连接 | 新用户装完后停在 `loaded`，截图入口提示“等它走完/点修复”，但两条路都不会走到 `ready`；只有手动点 `arknights_reconnect` 才能用 | FACT（假 runtime 复现连接调用 0 次） |
| H2 | 没有 `config_change` lifecycle，配置只在启动时读一次 | 用户在设置页改 `adb_address` / 连接配置 / extras 后，入口仍使用旧配置；必须重启插件 | FACT（源码 + 宿主 SDK 对照） |
| H3 | `ensure_ready()` 发现 `is_connected()==false` 时只改 state，不记 `last_error`、不丢 device 缓存 | `status` 同时出现 `state=loaded` 与 `device.connected=true`，且没有当前故障码；用户看到自相矛盾的状态 | FACT（fake lib 复现） |

另有 1 条中高（H4：宿主关停预算）、6 条中优先和 4 条低优先/功能性缺口，详见下文。

## 1. 基线与指纹

| 文件 | 行数 | md5 |
|---|---:|---|
| `__init__.py` | 453 | `4d97785c156ddbf92042266bca59b8f6` |
| `maa/runtime.py` | 1856 | `3aa9a13ef6944d3fa842129d490c9e8e` |
| `maa/provision.py` | 1569 | `37b20b4b6e6f6fad428a80a53ef90ffe` |
| `companion/service.py` | 2196 | `4da9f86a8d86bf2e2426e0a791148049` |
| `tests/test_contract.py` | 6585 | `9bf5161ad379c03cdb363cd8a3a0aa4b` |
| `tests/test_service.py` | 1947 | `9de5304cdba133a8961e73d135fc4ae1` |

复跑命令与结果：

```text
python tests/test_contract.py   -> 通过 111 / 111，exit 0
python tests/test_service.py    -> 通过 16 / 16，exit 0
python tests/test_smoke.py      -> smoke ok，exit 0
python tests/_mut_matrix.py     -> 26 个变异，杀 22，存活 4（均为已登记的等价/已知变异）
```

真实 SDK 导入复核：

```text
module_path         = plugins.arknights_neko_plugin_review
exec_module         = OK
decorated members   = 9
  7 × plugin_entry  + startup + shutdown
llm_tool count      = 3
```

这证明 **“插件 import 失败 / 入口注册不上”不是当前代码的问题**；下文的缺陷都在运行时编排层。

## 2. 高优先缺陷

### H1【高】首启下载完成只到 `LOADED`，没有后续连接

**事实链：**

```text
__init__.py:354   await runtime.bootstrap()       # 缺引擎时立即返回 DOWNLOADING
__init__.py:358   if _state_value(runtime) == "loaded":
__init__.py:359       await self._connect_quietly(runtime)
```

`bootstrap()` 在首启缺引擎时只起后台任务并返回 `DOWNLOADING`，所以 `_boot()` 不会进入
`_connect_quietly()`。后台任务的收尾是：

```text
maa/runtime.py:741  self._set_state(EngineState.UNPACKED)
maa/runtime.py:745  await self._load_engine()      # 最终只到 LOADED
```

`_run_provision()` 没有调用 `connect()`，`__init__.py` 也没有注册“后台任务完成”回调。
全仓 `_connect_quietly` 只有这一处调用点。

**实测**（`D:\tmp\neko_auto_connect_probe.py`，用真实 `__init__._boot` + 假 runtime 模拟后台完成）：

```text
[boot] state immediately after _boot = downloading
[boot] connect calls immediately     = []
[boot] state after background        = loaded
[boot] connect calls after background= []
```

**用户可见后果：**

1. 首次安装（没有引擎）→ 下载 → 解包 → `loaded`；
2. 用户点截图，`ensure_ready()` 返回 `EngineNotReady(state="loaded", required=("connection",))`；
3. 对应文案是“引擎现在是「已装载、待连接」阶段……等它自己走完；或者点 `arknights_engine_repair` 推它一把”；
4. 但 `state=loaded` 不会自己走完，`arknights_engine_repair` 也不会连接（见 M2），
   最终只有用户**主动点 `arknights_reconnect`** 才可用。

当前测试 S11 只是**等价模拟** `_boot` 的“构造 service → 调 `bootstrap()`”两步，
没有模拟“后台任务完成后回到 `loaded`”这一段；因此这条缺陷在 111 条用例中完全不可见。

**建议修复：**

- 在 runtime 增加一个“引导完成”回调或等待点（不要让 `bootstrap()` 阻塞），
  在 `_run_provision()` 的 `_load_engine()` 成功后通知插件；
- 插件在 `_boot()` 中把 `_connect_quietly()` 作为后台协程订阅这个完成事件，
  而不是只在 `bootstrap()` 立即返回 `loaded` 时调用一次；
- 同一个完成回调也供 `arknights_engine_repair` 使用，保证“下载完成 = 自动尝试连接”。

---

### H2【高】配置热更新只更新宿主 ctx，不更新插件自己的 `_config`

宿主当前实现会在配置更新后调用 `config_change` lifecycle，但只有插件声明了 handler 才执行：

```text
D:\neko-sandbox\repo\plugin\core\host.py:748
# Trigger config_change lifecycle callbacks when present.
config_change_handler = lifecycle_events.get("config_change")
if config_change_handler:
    ...
```

当前插件只有：

```text
__init__.py:110  @lifecycle(id="startup")
__init__.py:123  @lifecycle(id="shutdown")
```

没有 `@lifecycle(id="config_change")`。而配置快照在启动时被一次性读入：

```text
__init__.py:324  self._config = await self._read_config()
__init__.py:348  config_get=lambda: self._config,
```

`CompanionService` 的配置端口和 `handle_reconnect()` 都读这份 `self._config`
（`companion/service.py:1461`），因此：

- 用户在设置页修改 `adb_address`；
- 宿主更新 `ctx._effective_config`；
- 插件仍拿旧地址调用 `runtime.connect()`；
- 只有重载插件/重启宿主后才生效。

这不是“配置不能改”，而是**改完看起来保存成功、插件却继续用旧值**，属于最难排查的一类配置失效。

**建议修复：**

新增 `@lifecycle(id="config_change")`，从 `new_config` 的 `arknights` 段（或平铺段）重新执行
同一份白名单解析，更新 `self._config`；同时让 `max_inline_image_bytes` 也跟随变化，
不能只在 `CompanionService.__init__` 里固化。配置变更是否立即重连可以另做产品决定，
但至少下一次 `arknights_reconnect` 必须使用新配置。

---

### H3【高】健康探针失败后状态自相矛盾

`ensure_ready()` 在 `READY` 状态下用 `AsstConnected` 做权威探针：

```text
maa/runtime.py:665  if not self._is_connected():
maa/runtime.py:666      self._set_state(EngineState.LOADED)
maa/runtime.py:667      raise AdbDisconnected(...)
```

它只改了 state，**没有**：
- 把这次失败写入 `_last_error`；
- 调用 `_drop_session()` 丢掉缓存的 `_device`；
- 把 `device.connected` 改成 false。

而 `status_snapshot()` 的 device 来自缓存的 `_device`：

```text
maa/runtime.py:539  "device": None if self._device is None else {
maa/runtime.py:540      "connected": self._device.connected,
...
```

**实测**（`D:\tmp\neko_r4_probe.py`，同一 runtime，连接成功后把 fake 的 `AsstConnected` 改成 0）：

```text
before  state=ready  device={'connected': True, ..., 'resolution': 'known'}  last_error=None
capture -> AdbDisconnected
after   state=loaded device={'connected': True, ..., 'resolution': 'known'}  last_error=None
health.connected = False
```

用户看到的是：

```text
state = loaded
device = 已连接（分辨率 1920×1080）
最近一次故障码 = 无
```

但实际 `health.connected` 是 false，下一次截图也失败。这是状态视图的硬矛盾，不是文案问题。

**建议修复：**

在 `ensure_ready()` 的 `not _is_connected()` 分支调用统一的
`self._sink_to_loaded(exc)`（或等价函数），由它完成 `last_error` / `_drop_session()` /
state 三件事；这样 device 才会变成 `None`，同时状态页能显示 `adb.disconnected`。

---

## 3. 中高与中优先缺陷

### H4【中高】宿主关停只等 1.5 秒，插件的清理预算最多 10 秒

宿主当前每个插件的默认优雅关停预算是：

```text
D:\neko-sandbox\repo\plugin\settings.py:361
PLUGIN_SHUTDOWN_TIMEOUT = _get_float_env("NEKO_PLUGIN_SHUTDOWN_TIMEOUT", 1.5)
```

宿主在 `shutdown()` 中先发 STOP，再 `_shutdown_process()` `join(timeout=1.5)`；超时会
`terminate()`，进程还没退就 `kill()`。插件这边：

```text
__init__.py:133     await runtime.cancel_download()   # _fetch 取消等待最多 5s
__init__.py:137     await runtime.destroy()           # _teardown_instance 最多 5s
maa/runtime.py:329  destroy_timeout: float = 5.0
```

两段串行，最坏 10 秒；即使完全没有下载，`AsstDestroy` 卡住时也会等满 5 秒才进入超时放弃/
摘回调的分支。宿主在 1.5 秒时就会杀进程，插件精心实现的“超时 → detach → 保留 wrapper”
在那条路径上可能根本来不及执行完。

这不会造成新进程的 UAF（旧进程已经结束），但会破坏“优雅关停”的承诺，也可能把
`AsstDestroy` 留在 C++ 线程里被强杀，下一次启动看到残留的 ADB/引擎会话。无真机时
只能确认预算矛盾，无法确认具体表现，故定为中高而非阻塞。

**建议修复：**

- 把内部 `destroy_timeout` 设为严格小于宿主默认预算（例如 1.0s），并把
  `cancel_download` 的收尾等待改成有界的一小段；
- 或者在插件文档/清单里明确依赖宿主 `NEKO_PLUGIN_SHUTDOWN_TIMEOUT`，不要假设有 5 秒；
- 若要保留 5 秒的 C++ 析构预算，必须把清理移出宿主关停等待路径（例如接受进程级强杀
  并只保证下一轮自愈），不能同时声称“优雅”。

### M1【中】下载锁没有心跳，慢速下载会被当成“陈旧锁”抢走

`atomic_download()` 使用 `O_CREAT|O_EXCL` 锁，锁文件的 mtime 只在创建时写入一次：

```text
maa/provision.py:493  fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
maa/provision.py:497  age = time.time() - lock_path.stat().st_mtime
```

没有 `utime()`、没有周期性 touch，也没有在进度回调里更新锁时间。
`STALE_LOCK_SECONDS = 300.0`，而 README 明确给出 5 Mbps 下下载约 8 分钟。

因此一条慢速下载进行到 5 分钟以上时，另一个 `atomic_download()`（宿主热重载、两个宿主进程、
或重试路径）会把它判定为陈旧锁并删除，随后两个下载器共同写同一个 `.part`。现有 P20
只覆盖“两个快下载线程”，下载耗时远小于 300 秒，抓不到这条。

**建议修复：**

- 在下载进度回调或独立心跳线程中定期 `os.utime(lock_path)`；
- 或把 stale 阈值提高到严格大于最大可接受下载时长，并在下载开始时写入进程号/启动时间；
- 补一条“活跃锁超过 stale 时间仍不可抢”的用例（用可控时间/短 stale 窗口模拟）。

---

### M2【中】`bootstrap(force=True)` 在 `READY/LOADED` 下直接返回，`arknights_engine_repair` 可能是 no-op

```text
maa/runtime.py:575  if self._state in (EngineState.READY, EngineState.LOADED):
maa/runtime.py:576      return self._state
```

这段判断在 `force` 分支之后，没有对 `force=True` 做例外。`handle_engine_repair()` 全部实现是：

```text
companion/service.py:1570  await self._runtime.bootstrap(force=True)
```

**实测**（`D:\tmp\neko_r4_probe.py`，已 READY 的 runtime）：

```text
[repair] before=ready creates=1 loads=1; after=ready creates=1 loads=1
```

点击“修复引擎”不会重建实例、不会重新 `AsstLoadResource`、不会重新连接。
`clean=true` 会先 `purge()` 把状态变成 `ABSENT`，所以只有“清盘重下”这条路有效。

这与会话失败时的用户动作不一致：H1 的 `ENGINE_NOT_READY` 文案建议点修复，而修复在 `loaded`
状态下又不会推进任何东西；H3 的“健康探针失败”同样不会因为点修复而恢复。

**建议修复：**

给 `force=True` 定义明确的“重新装载”语义：销毁现有 adapter/实例，回到 `UNPACKED`/`LOADED`，
重新走 `_load_engine()`；如果用户要的是“重下”则由 `clean=true` 负责。修复后再补 H1 的连接。
至少不能继续用“force 跳过复用”这个说法，因为这段根本没有复用分支。

---

### M3【中】`max_inline_image_mb = nan/inf` 会让整个插件启动失败

```text
__init__.py:445  try:
__init__.py:446      megabytes = float(raw)
__init__.py:450  if megabytes <= 0:
__init__.py:453  return int(megabytes * 1024 * 1024)
```

`float("nan")` 能解析成功，`nan <= 0` 为 False，随后 `int(nan)` 抛 `ValueError`；
`inf` 抛 `OverflowError`。`tomllib` **接受** `nan` / `inf` 浮点字面量（实测）：

```text
x = nan => {'x': nan}
x = inf => {'x': inf}
```

**实测**（同一脚本直接调用真实 `_inline_limit_bytes`）：

```text
[inline] nan -> RAISED ValueError: cannot convert float NaN to integer
[inline] inf -> RAISED OverflowError: cannot convert float infinity to integer
[inline] 2   -> 2097152
```

该函数在 `_boot()` 构造 `CompanionService(...)` 时执行；异常会被 `on_startup()` 捕获并只记日志，
`_service` 保持 `None`。之后所有入口（包括 `arknights_status`）都走 `_no_service()` 返回 Err，
用户无法通过状态入口看到真实原因，配置也无法从界面恢复成有效值。

**建议修复：**

增加 `math.isfinite(megabytes)` 和合理上限；非法值统一回落 2 MiB，并写 warning。
补 `nan` / `inf` / `1e309` 三条纯函数用例。

---

### M4【中】晚到的 `ResolutionGot` 已进入 adapter，却不进入 `status.device`

`connect()` 只等 `resolution_grace`（默认 2 秒）；超时返回 `Resolution(UNKNOWN)`，
但 adapter 之后仍会处理晚到的 `ResolutionGot`：

```text
maa/adapter.py:756  elif what == "ResolutionGot":
...
maa/runtime.py:539  "device": ... {
maa/runtime.py:542      "resolution": self._device.resolution.status.value,
```

`_device` 是连接时的快照，后续 `adapter._resolution` 更新不会回写它。

**实测**（`D:\tmp\neko_r4_probe.py`）：

```text
[resolution] connect profile = UNKNOWN
[resolution] adapter live    = KNOWN 1920x1080
[resolution] status device   = {'connected': True, 'resolution': 'unknown', ...}
```

用户会在状态页长期看到“已连接但分辨率还没读到”，即使 adapter 已经有正确分辨率；
只有重连才会刷新 `_device` 字段。

**建议修复：**

`status_snapshot()` 的 device 区使用 `adapter.resolution()` 的实时快照（或把晚到事件回写到
`_device`），并补一条“连接 grace 超时后再投递 ResolutionGot”的用例。

---

### M5【中】失败的用户重连会留下 `state=ready + device=None` 的矛盾组合

`_connect_serialized()` 在调用 adapter 之前就修改 runtime 的会话参数：

```text
maa/runtime.py:1155  self._address = address
maa/runtime.py:1156  self._adb_path = adb_path
maa/runtime.py:1157  self._connect_config = config
...
maa/runtime.py:1174  except EngineError as exc:
maa/runtime.py:1175      self._last_error = exc
maa/runtime.py:1176      self._drop_session()
maa/runtime.py:1177      raise
```

空地址抛的是 `AdbAddressMissing`，不是 `AdbDisconnected`/`CaptureTimeout`，因此不会进入
`READY -> LOADED` 的分支；但 `_drop_session()` 已经清掉了 `_device`。

**实测**（已 READY 后调用 `connect_forced(address="")`）：

```text
[reconnect] raised AdbAddressMissing
[reconnect] state=ready device=None health_connected=True last_error=adb.address_missing
```

此时旧 ADB 会话实际上仍然健康（`health_connected=True`），但状态页没有 device 区；
如果旧会话已经不健康，则 `state=ready` 又是假的。两个事实只能有一个成立，当前没有统一。

**建议修复：**

- 在修改 runtime 会话字段之前先做地址/参数校验；
- 或者把新连接的结果先放在局部变量，只有成功后才提交 `_address` / `_config` / `_device`；
- 失败时根据 LINK 事实选择“保留旧 profile”或“沉到 LOADED + 记录原因”，不要只清一半。

---

### M6【中】不支持的平台会静默变成 `absent`，没有错误码

`bootstrap()` 在 release 缺失时抛 `PlatformUnsupported`，但 `_boot()` 只捕获并记日志：

```text
__init__.py:353  try:
__init__.py:354      await runtime.bootstrap()
__init__.py:355  except EngineError as exc:
__init__.py:356      logger.warning("bootstrap failed: %s", exc)
__init__.py:357      return
```

`runtime` 没有把 `PlatformUnsupported` 写入 `_last_error`，所以之后 `arknights_status` 的
`state` 是 `absent`、`error` 是 `None`，用户看不到“当前平台不支持自动安装”。
在 Linux/macOS 手动放置引擎的用户尤其需要这个错误码。

**建议修复：**

让 `bootstrap()` 在抛 `PlatformUnsupported` 前写入 `_last_error`，或让 `_boot()` 捕获后
把异常注入 runtime 的可观测状态；状态页应至少能显示 `engine.platform_unsupported`。

---

## 4. 低优先 / 产品性缺口

### L1 “陪玩记忆”没有任何写入方

`STORE_OPERATORS` / `STORE_DEPOT` / `STORE_LAST_STAGE` 只在 `__init__.py` 定义，
`_StoreBridge.set()` 从未被生产代码调用；`handle_memory()` 只读三个键。

新装用户的 `arknights_memory` 必然返回三个 `null`；老用户升级后可能读到上一版留下的旧缓存，
但本轮不会更新。README 已明确“干员/仓库同步这一轮没有实现”，所以这不是未登记回归，
而是**功能承诺与实现边界需要继续显式标注**。若保留入口，至少应在 `data` 里标
`source="legacy-cache"`，避免用户把旧数据当成当前识别结果。

### L2 `[plugin.database]` 在当前宿主 schema 中不存在

当前 N.E.K.O `PluginSectionSchema` 没有 `database` 字段（`D:\neko-sandbox\repo\plugin\config\schema.py:204`），
只有 `store`；Pydantic 默认会忽略未知字段。插件也没有使用 `self.db`。
因此 `plugin.toml` 里“显式声明为后续历史记录预留”的 `[plugin.database] enabled = true`
是**不会生效的配置**，建议删掉或等宿主 schema 支持后再加，避免维护者误以为它已生效。

### L3 下载文件名/图片文件名的时间粒度不足

`CompanionService._save_bytes()` 使用 `time.strftime("%Y%m%d-%H%M%S")`，同一秒内连续两次
`save=true` 会互相覆盖；`capture-badformat` 与 `capture` 也只差 stem。建议加 PID / 随机短后缀，
或在写入前用 `O_EXCL` 递增。

### L4 发布工作流仍引用可变 `@main`

`release.yml` 仍使用 `Project-N-E-K-O/N.E.K.O/.github/workflows/plugin-market-release.yml@main`，
并带 `contents: write`；`neko-ref: main` 也不是不可变引用。发布 job 应 pin 到 tag/SHA，
避免上游 main 变动直接影响本插件的 Release 权限。此条在第三轮已登记，当前仍未收敛。

## 5. 测试缺口（按对应缺陷排序）

当前 111 + 16 + smoke 全绿，`_mut_matrix` 26 杀 22（4 个已登记等价/已知存活），
但下列行为没有任何断言：

| 缺口 | 应补的最小用例 |
|---|---|
| H1 首启下载完成自动连接 | fake runtime：`bootstrap()` 返回 DOWNLOADING，后台完成后必须调用一次 `connect`；完成后不得重复连接 |
| H2 配置热更新 | 触发 `config_change` 后 `handle_reconnect()` 必须使用新 address/config/extras |
| H3 健康探针失败 | `READY` + `AsstConnected=0` → state=LOADED、device 不再声称 connected、last_error 非空 |
| H4 关停预算 | 假 destroy 超过 1.5s 时，插件必须在宿主默认预算内完成“放弃并摘回调”，不能被中途杀进程 |
| M1 锁心跳 | 下载超过 stale 窗口仍持有锁，第二个下载必须被拒而不是抢锁 |
| M2 force repair | `READY` 下 `bootstrap(force=True)` 必须真的重建/重载（或用例明确“no-op”并改文案） |
| M3 配置极值 | `max_inline_image_mb` 的 `nan` / `inf` / `1e309` 必须回落 2 MiB |
| M4 晚到分辨率 | 连接 grace 超时后投递 ResolutionGot，status 必须转为 known |
| M5 失败重连 | READY + 空地址 → 不得留下 ready/device None 的矛盾组合 |
| M6 平台不支持 | release=None + 缺布局 → status 必须能读到 `engine.platform_unsupported` |

这些用例都不需要真机：H1/H3/H4、M1/M2/M3/M4/M5 都可以用现有 fake runtime +
fake wrapper 写；H2 只需要 fake `config_change` 生命周期和现有 `_FakeRuntime`。

## 6. 建议动手顺序

1. **H1 + M2 一起做**：把“引导完成 → 自动连接”做成一个明确的 runtime 事件/回调，
   并让 repair 的 `force` 真正重建实例；否则首启和修复入口都不可用。
2. **H2**：补 `config_change`，让下一次重连使用新配置；同时处理 `max_inline` 的固化值。
3. **H3**：用 `_sink_to_loaded(exc)` 统一健康探针失败，清 device 缓存并记录 last_error。
4. **M1**：下载锁心跳；这是唯一可能造成并发写 `.part` 的项。
5. **M3/M4/M5**：纯状态/参数校验，改动小、可离线验收。
6. **M6 + L1/L2**：状态可观测性与文档/配置清理，不阻塞真机首轮。
7. **L4**：发布工作流 pin SHA，放在真机测试前完成，避免带病发布。

## 7. 本轮没有证明的事

- 没有启动真实 MaaCore，没有验证 `AsstCreateEx`、`AsstDestroy`、ADB、截图和 OCR 的真实行为；
- 没有跑完整 N.E.K.O 主服务加载当前插件（只跑真实 SDK 的模块导入/注册收集面）；
- H4 的宿主关停时间来自当前本地宿主源码默认值（`PLUGIN_SHUTDOWN_TIMEOUT=1.5`），
  实际部署若设置 `NEKO_PLUGIN_SHUTDOWN_TIMEOUT` 会变化；
- H2 的“配置更新事件”来自宿主源码，未在当前宿主 UI 上实际改配置复现；
- H1 的复现使用假 runtime，证明的是**插件编排层没有连接调用**，不是真实 MAA 的连接行为。

## 8. 取证脚本

本轮脚本放在仓库外，不污染工作区：

```text
D:\tmp\neko_r4_probe.py              # inline NaN/Inf、晚到分辨率、repair、失败重连、锁源码
D:\tmp\neko_auto_connect_probe.py   # 真实 __init__._boot + 假 runtime 的首启连接复现
D:\neko-sandbox\_verify\host_load_check.py  # 真实 SDK 导入/注册面
```

沙箱副本 `D:\neko-sandbox\repo\plugin\plugins\arknights_neko_plugin_review` 只用于导入检查，
不属于本仓库；审查结束后可删除。
