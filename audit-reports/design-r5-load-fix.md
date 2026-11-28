# R5 设计：引导时机 / 循环归属 / 配置打包形态 / 预算

> 作者：云远（架构设计师）· 基线：`c65b52d` · 宿主：`D:/neko-sandbox/repo`（Python 3.11.4）
> 本文件**只做设计**，不含实现。证据标 `[FACT]`（已读源码/已实测）·`[INFERENCE]`（推断）·`[VALUE JUDGMENT]`（取舍）。

---

## 0. 结论先行

| # | 问题 | 推荐方案（一句话） | 改动面 |
|---|---|---|---|
| D1 | 首次下载在哪触发 | **不**在 `on_startup`，改用宿主已有钩子 **`_on_command_loop_start`**（常驻循环内、入口派发前）；首次入口懒引导只作兜底 | `__init__.py` 一个文件 |
| D2 | 循环归属 | **单一循环绑定**：所有 runtime 协程只在 command loop 上跑；**不新增线程**；shutdown 侧"跨循环不 await"降级（零成本防御）+ `to_thread` → daemon 线程（**C1 已验证落地**）；清理顺序 C4 **冻结到下一轮** | 本轮：`runtime.py` 3 项已落地 |
| D3 | 配置打包形态 | **不改**（`plugin.toml` 的 `[plugin_runtime]` 已正确）。业务段改名 / 给 `config.example.toml` 加 `[plugin_runtime]` **都撤掉**：前者收益只在死资产 profile，后者对自启判定无效（discovery 只读 manifest，§1 F18） | 0 |
| D4 | 预算 | startup 保留 `timeout=30`；关停总闸 **0.9s**（cancel 0.3 + destroy 0.4 + 余量 0.2），`destroy_timeout` 构造时传 0.4 | 构造参数 + 1 个 `wait_for` |

**最关键的一条**：D1+D2 是"首次下载被取消"的**唯一**原因，也是本轮唯一要写代码的地方；D3 复核后**零改动**（§4），"装完不自启"是宿主 install 期安全闸 + override，TOML 改不动（§1 修正 ③）。

---

## 1. 事实基线（含对任务书 3 处修正）

| # | 事实 | 证据 |
|---|---|---|
| F1 | startup 钩子跑在一次性 `asyncio.run()`，返回后取消剩余任务并关循环 | `host.py:1327`；`asyncio.run` 语义 |
| F2 | **入口**跑在另一个常驻循环 `_async_command_loop` | `host.py:1740`（`asyncio.run(_command_loop_with_cleanup())`） |
| F3 | **存在第三个循环**：`shutdown` 钩子在命令循环结束后又起一次 `asyncio.run` | `host.py:1758`（正常路径）、`1787`（中断路径） |
| F4 | **存在一批"循环群"**：timer 每个 tick 一个线程 + 一次 `asyncio.run`（`1372-1404`）；custom event auto 同理（`1407-1440`） | `host.py` |
| F5 | `unfreeze` 也在自己的 `asyncio.run` 里 | `host.py:1351` |
| F6 | 宿主导出 `_on_command_loop_start`：`_async_command_loop` 开头 `getattr(instance,"_on_command_loop_start")` 并 await，异常被吞；它在 downlink 就绪**之前**（`1589`）、入口派发**之前** | `host.py:1571-1592` |
| F7 | 宿主内已有两个插件用 F6 解决同一问题，并留下"timer 每 tick 独立循环导致 `bound to a different event loop`"的事故记录 | `game_agent_minecraft/__init__.py:196-215,299`；`mcp_adapter/__init__.py:1261` |
| F8 | `asyncio.Lock` 在 3.11 **争用一次后才绑定循环**，跨循环争用抛 `RuntimeError`；无争用则静默通过 | 本机实测（3.11.4） |
| F9 | `asyncio.Event.wait()` 绑定循环；从另一循环 `set()` **不抛错**（静默非法 `call_soon`）——比 Lock 更危险 | 本机实测 |
| F10 | 跨循环 `await` 一个属于已关闭循环的 Task → `ValueError: The future belongs to a different loop` | 本机实测 |
| F11 | 已关闭循环上 `Future.cancel()`（有回调时）抛 `RuntimeError: Event loop is closed`；无回调不抛 | 本机实测 |
| F12 | 宿主 per-plugin 优雅关停 1.5s → `terminate()` → 0.5s join → `kill()`；**hook 内部没有任何超时** | `settings.py:361`、`host.py:2410-2423` |
| F13 | 解析后的插件配置 = `deep_merge(plugin.toml, 用户 config/plugin.toml)`，且 `[plugin]` 段最终被 manifest **整段覆盖** | `config_resolver.py:107-122` |
| F14 | 用户 `config/plugin.toml` 是 `config.example.toml` 的**逐字节拷贝** | `config_paths.py:157-184` |
| F15 | 打包器：`runtime_config_defaults` = config.example.toml（存在时优先，**不再看 plugin.toml**）；`auto_start` 只在 `[plugin_runtime].auto_start` 是 bool 时写入 profile | `models.py:188-192`、`plugin_source.py:64-66`、`profile.py:22-27` |
| F16 | **开机自启判定只读 manifest，不读用户运行时配置**：`auto_start_val` 取自 `conf`（= plugin.toml）的 `[plugin_runtime]`，再由 override 覆盖，最后落到 `meta["runtime_auto_start"]`；`_get_autostart_plugin_ids_sync` 只看这个 meta + `is_autostart_approved` | `registry.py:1289-1296`、`1312-1322`、`2300`；`registry_service.py:1251-1272` |
| F17 | 用户 `config/plugin.toml` 的 `[plugin_runtime]` **不在自启链上**；它只影响"手动 start 某插件"时的 `auto_start` 记录（`lifecycle_service.py:1226-1237`） | 同上 + `lifecycle_service.py` |
| F18 | 打包 `profiles/default.toml` 是 **legacy 死资产**，没有运行时消费者（原文："Package profiles are legacy export artifacts, not runtime state."） | `uninstall.py:875`；`install.py:16` |
| F19 | startup 循环的取消发生在 `_fetch` 第一秒内（`+1.00s` 起 sleep 同时被打断），取消后 `.part` 被清、state 落 `absent`、错误码 `cancelled` —— **取消路径的正确性经得起实测**；长命循环确为 `host.py:1740`；`_on_command_loop_start` 实测墙钟 **94ms**（引擎布局完整 + `_load_engine` 打桩 3s 也只 94ms，因为装载在 driver 协程里、不占钩子） | `b_startup_cancel.py`（trigger/control 双跑）、`d_budget.py` |
| F20 | **download 阶段的 C1 不成立**：`_fetch` 走**私有** `ThreadPoolExecutor`（`_ensure_executor`），`asyncio.run` 收尾只 join **默认**执行器 → 下载阶段收尾不被 join。C1 只在 `to_thread(verify/unpack/_commit)` 在飞时才成立（**这一段未实测**） | `runtime.py:1558/1561/1601-1606`；`D:/tmp/neko-verify/d_budget.py` |
| F21 | **收尾大头是 `_cleanup_partials` 删不掉"worker 还开着句柄"的文件**：Windows 上 `unlink` 打开中的文件直接 `OSError`，被 `contextlib.suppress` **静默吞掉** → 文件留盘；且这条清理跑**两次**（循环收尾 + shutdown 钩子），两次都付钱。实测下载 59% 时停：快 worker（0.12s 响应）收尾 422ms/钩子 16ms/残留 0；慢 worker（拒取消 2s）收尾 875ms/钩子 578ms/**残留 177MB** | `runtime.py:1764-1784`（全 `suppress`/`ignore_errors`）；`d_budget.py`（沙箱数字含 trash 成本，**耗时不照抄**，结构事实与沙箱无关） |
| F22 | **C3 在当前时序不可达**：`asyncio.run(命令循环)`（1740）收尾时已把下载任务 cancel+await 完，之后才 `asyncio.run(shutdown_fn())`（1758）→ 进 `on_shutdown` 时 `task.done()` 已 True，实测 `cancel_unawaited` 三次全 `False`。C3 是**零成本防御**，不是"F10 必需兜底" | `d_budget.py`；`host.py:1740/1758` |
| F23 | `_booted` 闸实测稳：10 个并发 `_ensure_bootstrapped()`、startup+2 entry 并发，`MaaRuntime` 构造次数均为 **1**（`_read_config` 内故意插 `await sleep(0.01)` 制造让出点）；shutdown 后可二次构造 | `e_gate.py`（E1/E2/E3 全 PASS） |

**对任务书已确认事实的修正（务必回传）**

1. **路径修正**：`plugin/neko_plugin_cli/core/profile.py`、`docs/package-format.md` 在**宿主仓库**（`D:/neko-sandbox/repo/plugin/...`），插件仓库没有这两个文件。
2. **`startup 循环关闭导致取消` 的机制比任务书更糟**：不是"任务被 cancel 就算了"，而是 `asyncio.run` 收尾会调 `shutdown_default_executor()` **join 默认执行器的线程**。`_run_provision` 里 `asyncio.to_thread(self._commit, dest)` / `verify_archive` / `unpack`（`runtime.py:739,788,834`）若在飞，**startup 的 `asyncio.run` 会被 join 住**（实测同类场景 3.01s，见 `runtime.py:1787-1795` 的既有记录）。所以"startup 立即返回"这句话在当前代码下**可能整个是假的**。`[INFERENCE]` 待 `neko-sandbox` 在"下载进行中"场景复核（F19 的取消发生在下载刚起步，未覆盖此路径）。
3. **"装完不自启"要分两条路径说**（原文档说"一定不自启"，过宽）：①**手动放置/开发挂载**：无 override 记录 → `auto_start` 由 `plugin.toml` 的 `[plugin_runtime]` 决定（我们已是 `true`，F16）→ **本应自启**；②**市场/CLI 安装**：install 期写 `override auto_start=False` + `mark_autostart_pending`（`plugin_cli/service.py:2769-2779`、`autostart_approvals.py:118`）→ **一定不自启**，直到用户拨开关。`[FACT]` ⇒ 结论：**给 `config.example.toml` 加 `[plugin_runtime]` 既改不了②（override 优先），也改不了①（本已是 true）；自启判定根本不读那个文件（F17）。**

---

## 2. D1 引导时机

**推荐：宿主已有钩子 `_on_command_loop_start` 为主，入口懒引导为兜底（方案 d）。** 不是 a/b/c——宿主已经把更优的挂载点给了（F6：常驻循环内、入口派发之前、downlink 就绪之前）。`neko-sandbox` 的实测（F19）已确认"startup 循环里 create_task 的任务必死、长命循环里能活到进程退出"，与本节结论同向；差别只在触发点：**钩子比"首个 entry"更早，且同样在长命循环里**，所以不需要等用户点一次。三个候选各留一句否决理由：(a) 纯入口懒引导能跑，但**第一个入口之前引擎永不动**（用户第一件事就是点 `arknights_status`，会看到 `absent` 无进度）→ 只作兜底（老宿主没有该钩子时就是它）；(b) 自建线程+独立循环 → 见 D2（多一套跨线程代理，daemon 线程 join 不进 1.5s）；(c) timer/message 驱动 → **否决，有实证事故**（每 tick 一个新线程 + 一次 `asyncio.run`，宿主内已有插件踩出 `bound to a different event loop`，F4/F7）。

**持有者与幂等**
- runtime 仍由插件实例持有；**构造点从 `_boot()` 移到 `_on_command_loop_start`**（它持 `asyncio.Lock`，必须在生存循环上出生，F8）。
- `on_startup` 只读配置（纯数据）→ `{state:"absent", service_ready:false}`；**不再构造 runtime、不再 bootstrap**。`_no_service()` 退化为防御分支（钩子先于一切入口，F6）。
- 幂等三层：`self._booted` 单写闸（循环线程上写，无需锁）→ `bootstrap(force=False)` 自身幂等（`runtime.py:568-576`）→ `connect(force=False)` 幂等短路（`runtime.py:1150-1153`）。
- 钩子的纪律是**"不得 await 任何可能耗时的操作（下载 / 装载 / 连接）"**，**不是**"必须 `create_task`"。当前形态（`await _boot()`，而 `_boot` 只同步构造两个对象 + kick driver，`bootstrap()` 在 driver 里 await）已经满足。**刻意不改成 `create_task`**：那样会让"钩子已返回"与"`_service` 可用"之间出现窗口（`_booted=True` 写在 `await _read_config()` 之前），窗口内进来的入口会命中 `_booted` 闸 → `_ready_service()` 拿到 `None` → 误报"还没准备好"。这条性质由 L15 用测试锁死，不靠人记。入口侧行为不变：`ensure_ready()` 带进度快速失败（`runtime.py:645-687`），`arknights_status` 恒 `Ok`。

**下载完成后自动连接（驱动协程，不碰 runtime 内部）**
```python
async def _bootstrap_and_connect(self):
    await self._runtime.bootstrap()              # 立即返回
    while True:                                  # 跟随 repair 触发的重启
        task = self._runtime.download_task
        if task is None: break
        await asyncio.wait({task})               # 不用 await task / shield：
        if self._runtime.download_task is task:  # 被 cancel_download 取消时不自伤
            break
    if _state_value(self._runtime) in ("loaded", "ready"):
        await self._connect_quietly(self._runtime)
```
`wait` 而非 `await task`：repair 的 `bootstrap(force=True)` → `cancel_download()` 会 `task.cancel()`（`runtime.py:618-630`）；`await task` 会把 `CancelledError` 抛进驱动协程，表现成"插件自己取消自己"；`wait` 只观测、不传递取消。

**与 `arknights_engine_repair` 不打架的四条协议**：① 驱动协程**从不 cancel、从不 force**，只观测 `download_task` 身份，变了就重等；② `force=True` 与 `purge()` **只属 repair**（`service.py:1555-1571`），"取消旧任务并 await 收尾"由 `bootstrap(force=True)` 负责；③ `clean=True` → `purge()` → `destroy()` → `state=ABSENT`，驱动协程拿到的 task 已是 `None` → `break`，不报错；④ 驱动协程**存活期间**的 repair 会跟随重启并在新任务装载完成后补一次 connect（`force=False`，幂等）；驱动协程已经退出之后再 repair，不再补 connect，连设备归用户显式点的 `arknights_reconnect`。`[VALUE JUDGMENT]`（R5 实施裁决：以协议 ① 为准，协议 ④ 原先"repair 后一律不 connect"的措辞与 ① 互斥，已按其本意收窄为"驱动退出后不补"。）。

**状态机迁移表（各触发点）**

| 触发点 | 迁移 | 触发点是否阻塞 |
|---|---|---|
| `on_startup` | 无（不构造 runtime，概念上 `absent`） | 否，≤2s |
| `_on_command_loop_start` | `absent → (downloading / unpacked / loaded / failed)`；`unpacked → loaded` | 否，≤0.2s |
| 下载完成（`_run_provision`） | `downloading → verified → unpacked → loaded`（既有链路，不动） | 后台 |
| 驱动协程 connect 成功 | `loaded → ready`；失败**留在 `loaded`** | 后台 |
| 入口命中 `ensure_ready` | **不迁移**，`downloading` 时带 progress 快速失败 | 是（0s 等待） |
| `repair(clean=True)` | 任意 → `absent`（purge）→ `downloading/unpacked/loaded` | 是（≤280s） |
| `repair(clean=False)` | `failed/absent/loaded/ready → downloading/unpacked/loaded` | 是（≤280s） |
| `on_shutdown` | `downloading → absent`（`.part` 清理）；`loaded/ready → absent` | 是（≤0.9s） |

---

## 3. D2 循环归属

**推荐：(b) 单一循环绑定 + 精确降级。** 不新增任何线程。

**为什么不是 (a) 专用常驻循环 + `run_coroutine_threadsafe`**
- 收益是"任何循环都能调 runtime"，代价是：`RuntimePort`（`service` 的窄接口）每个方法都要改成跨线程代理；`adapter.bind_loop`/`_drain_pending_inbox`（`adapter.py:295-340`）那套"跟着循环走"的设计全部作废；shutdown 时要 stop + join 这条线程，**而 join 不进 1.5s 预算**（线程可能正在 `AsstDestroy` 里）。改动面 = runtime + adapter + service + 全部替身测试。属于"推翻重来"。`[VALUE JUDGMENT]`

**为什么不是 (c) 线程原语**
- `_connect_lock` 必须保留 async：它跨"发号 → 等回调 → 等分辨率"三段且中间有 `await`（`runtime.py:399-403`、`1092-1099`）。换成 `threading.Lock` 会把**事件循环线程**阻塞在别人的 `await` 上；要避免就得整段 `to_thread`，回到"执行器占用 + 超时孤儿"的老病。
- `adapter._resolution_event` 换 `threading.Event` 只能轮询，改动 adapter 核心（`adapter.py:269,309,444`）。

**回调（原生 C 线程）→ 事件消费端 的安全路径（已存在，保持不动）**

```
C++ msg_thread ──► adapter._on_thread_event          (adapter.py:636)
                   ├─ json.loads（失败→dropped_broken，绝不抛）
                   ├─ deque.append  ← threading.Lock 保护的数据真相
                   └─ loop.call_soon_threadsafe(_dispatch)   ← try/except RuntimeError
                              │
command loop 线程 ──► _dispatch → _dispatch_one → slot.future.set_result → 协程恢复
```
单写者保证来自"**只有一个循环**"：`_loop` 在 `bind_loop()` 里首次绑定后不再变（`loop_binds == 1`，可断言）。循环已关闭时 `call_soon_threadsafe` 抛 `RuntimeError` 被吞、事件留在有界 deque（`_MAX_INBOX`），下一次绑定后 `_drain_pending_inbox` 补敲门（`adapter.py:317-322,683-686`）。

**必须新增的 3 条硬约束（否则预算与技术债都收不住）**

| # | 约束 | 依据 | 改动 |
|---|---|---|---|
| C1 | **`verify_archive` / `unpack` / `_commit` / `purge` 不用 `asyncio.to_thread`**（`_fetch` 走私有池，本就无关，见 F20），改 daemon 线程 future | **机制已验证 + 缓解已落地**。双向证据：① 裸对照 `run_in_executor(None, sleep, 3.0)` → `asyncio.run` **返回耗时 3000ms**（join 与阻塞 **1:1**）；② 本插件解压线程在飞时 cancel → `asyncio.run` **781ms 返回**、线程 3.16s 才结束。verify 阶段收尾仅 **15ms**，worker 3.14s 才结束 | 已完成（`_spawn_daemon_call` × 4 处） |
| C2 | `cancel_download()` / 构造参数 `cancel_grace` **参数化（默认 5.0 不变），关停路径传 0.3** | 曾经撤回过、又改回：`_fetch` 的 5.0s 宽限（`runtime.py:1575`）会吃掉宿主 1.5s 预算 → 被 SIGTERM 强杀（进程在任意点被掐、`.part` 半写、宿主还要多走 terminate+join+kill）。主动 0.3s 放弃 = 我们在预算内自己返回，"自己走完"优于"被杀"。**纯新增可选参数、默认值不变 → 126 条既有测试零影响** | 已经由 `neko-plugin-dev` 落到 `runtime.py`；**必须配 L14 自愈断言**（见 §7） |
| C3 | 跨循环操作**降级而非抛错** | F10/F11 实测；**但 F22 证明当前时序不可达** → 定位是"零成本防御"，不是必需兜底 | `cancel_download`：`task.get_loop() is not get_running_loop()` → 不 `await`，只置取消标记 + 尽力 `task.cancel()`；`destroy()` 的 `adapter.aclose()` 前判循环（既有 `except` 已兜底） |
| ~~C4~~ | **清理顺序：worker 未退出就不要删半包** —— **本轮不做，记为下一轮**（team-lead 裁决：563ms 是沙箱 safe-delete 成本，裸机上删打开中的文件是毫秒级失败；剩余收益只是"每轮留一个 `.part`/`.unpacking-*`、下次启动自愈"，有界且非正确性；且要引入跨协程/线程的 `_blocking_ops` 计数器，异常路径漏减会变成永久跳过清理，反而更糟） | 事实成立且已取证（F21）：`_cleanup_partials` 对 `.part`/`.lock`/`.unpacking-*` 全 `suppress`/`ignore_errors` → 静默失败、留盘、清理跑两次。**注意这不是 C1 引入的**（我一度误判）：`to_thread` 时代线程同样不会被取消、`finally` 同样在解压线程写盘时执行 `rmtree`，`shutdown_default_executor` 的 join 在 **finally 之后**。→ **既有行为**。实测（daemon 化后，`f_unpack_cancel.py`）：循环收尾 **781ms** + 钩子 **422ms**，两者大头都是失败删除 | 下一轮：入口判 `_blocking_ops > 0` 则**全部跳过**（含 `.unpacking-*`）+ 去掉 `cancel_download` 末尾重复调用 + `purge()` 保留。措辞注意：是**竞态**不是必然失败（不持句柄→rmtree 成功/残留 0；全程持句柄→失败/整目录残留），真实解压因目录持续增长而偏向失败 |

**`destroy()` 如何不阻塞宿主（1.5s 内）**
- 现有 `destroy()` 内部已用 daemon 线程 + `wait_for(destroy_timeout)`（`runtime.py:1456-1461`），**只是 `destroy_timeout` 默认 5.0s**（`runtime.py:329`）。→ 插件构造时传 `destroy_timeout=0.4`（**不改默认值**，避免动既有测试）。
- 外层再加总闸：`on_shutdown` 里 `await asyncio.wait_for(self._shutdown_inner(), timeout=0.9)`，超时记 `warning` 并直接返回 `Ok({"state":"stopped"})`（钩子永不抛错）。
- 顺序不变：`cancel_download()` → `destroy()`（`runtime.py:1410-1411` 里 `destroy` 自己也会先 cancel，幂等；**宽限不参数化**，C2 已降级）。

---

## 4. D3 配置打包形态

> **本节结论在 R5 复核后被推翻并降级为"不改"。** 原文推荐档 B（业务段改名 + `config.example.toml` 加 `[plugin_runtime]`），依据是"profile 缺 auto_start"。`neko-sandbox` 的实测 + 我复核的 F16/F17/F18 三条代码链证明：**自启判定根本不读这两个文件，profile 本身是死资产**。按"每个抽象都要证明复杂度合理"，两个改动都撤。

**改前必须知道的三条链**
- **自启链（唯一有效）**：`plugin.toml [plugin_runtime].auto_start` →（override 覆盖）→ `meta["runtime_auto_start"]` → `_get_autostart_plugin_ids_sync` + `is_autostart_approved`。**只读 manifest**（F16）。
- **种子链（管业务配置）**：`config.example.toml` 逐字节拷成用户 `config/plugin.toml` → 与 manifest `deep_merge`（本文覆盖）→ `config.dump()`。业务键必须在**顶层**（F13/F14）；`[plugin.<id>]` 嵌套会被 manifest 整段覆盖丢弃。
- **profile 链（死资产）**：build 生成 `profiles/default.toml`，`unpack` 才导出，**运行时无消费者**（F18）。

**4 个问题的答案（与原文不同）**
- 业务段必须改名 `[arknights_neko_plugin]` 吗？→ **不必**。改名的唯一收益是 profile 里出现业务键，而 profile 是死资产（F18）→ 收益 0，成本 = 用户可见段名变更 + 一段必要但只服务死资产的兼容代码。
- 运行时读得到新段吗？→ 读得到（只要在顶层）。但**旧段也读得到**，改名对运行时无收益。
- `[plugin.arknights_neko_plugin]` 嵌套读得到吗？→ **读不到**（恒被覆盖）。这条与是否改名无关，是本轮唯一需要记住的"不要踩"。
- 要同步改 `plugin.toml` 吗？→ **不改**。

**给 `config.example.toml` 加 `[plugin_runtime]` 为什么也不做**
- 对②市场安装无效：override 优先（F16/§1 修正 ③）。
- 对①手动放置无效：无 override 时 `auto_start` 本就从 `plugin.toml` 读到 `true`，加不加都一样。
- 对**自启判定**完全无效：discovery 读的是 manifest 的 `conf`，不是种子（F17）。
- 真实副作用：种子会成为 `[plugin_runtime]` 的**第二个真相源**，将来改 `plugin.toml` 的 `timeout` 对新用户不生效。→ **净负，撤**。

**要做的只有一件事（最小）**：确认 `plugin.toml` 保留
```toml
[plugin_runtime]
enabled = true
auto_start = true
```
现状已满足，**零改动**。`config.example.toml` 维持现状（只放 `[arknights]` 业务段），它的注释仍准确（"不要放 `[plugin_runtime]`，会覆盖用户在插件中心保存的偏好"）——那句话在本轮复核后**反而是对的**，请保留。

**如果将来真要做 profile 合规**（例如市场审核开始校验 profile 内容）：只改 `config.example.toml`，不改 `plugin.toml`、不改 `_read_config`——因为运行时读取路径与段名无关（旧段照样命中）。`[INFERENCE]` 届时要重新核实 build 侧是否开始消费 profile。

**仍然真实存在的天花板**：市场安装路径下用户必须手动拨一次自动启动开关（override + pending 审批，宿主安全边界）。这属于"产品需在用户文档里写清楚"的事，**不是本节能改的**。

---

## 5. D4 预算与超时

**预算表（阶段 → 上限 → 依据）**

| 阶段 | 上限 | 依据 / 动作 |
|---|---|---|
| `on_startup` 钩子 | **≤ 2s**（目标） | 钩子内只剩 `config.dump()` + 构造对象；`config.dump(timeout=5.0)` 显式传 **3.0**，冷盘 IPC 也不会撞上限 |
| `[plugin_runtime].timeout` | **保留 30（不改）** | 它是宿主"等 startup 结果"的外层上限（默认 10s，`settings.py:314`）。startup 挪空之后 **30 对它没有预算意义**（F19 的因果修正）：真正的约束变成"钩子 ≤2s"。不改的理由只有一个——**改它零收益**（30 与 10 都不构成瓶颈），改小反而在冷盘 import 时制造假失败 |
| `_on_command_loop_start` | **≤ 0.2s**（常规 <50ms） | 它 await 期间 downlink 未就绪、startup 结果已发（`host.py:1585-1592`），超时无法上报。当前实现只同步构造对象 + kick driver，已达标；**唯一慢路径**是 `_config_ready` 为 False（startup 读配置失败）时 `await _read_config()`（最坏 `config.dump(timeout=3.0)`）。纪律 = "不 await 耗时操作"，不是"必须 create_task"；由 L15 锁死 |
| 首次下载（后台） | 无上限 | 与 entry 预算解耦（`runtime.py:10-11` 既定原则）；进度由 `download_progress` 呈现 |
| `loading`（`_load_engine`） | 保留 20s | dlopen + `AsstLoadResource`，后台跑，无 entry 约束 |
| `connect`（启动期） | 保留 10s | < `arknights_reconnect` 的 45s、< capture 的 30s |
| `arknights_*` entry | 不变（30/60/45/280） | `docs/01-architecture.md §5.2` 口径 |
| `cancel_download`（shutdown） | **0.3s**（`grace=0.3`） | 与"被 SIGTERM 强杀"相比，主动放弃更可控（同类选择见 `_fetch` 注释里的"有界泄漏"）。风险由 L14 覆盖：worker 可能在我们删完 `.part` 后重建 → 下次启动必须自愈 |
| **半包清理**（`_cleanup_partials`） | 沙箱实测 282–563ms（**裸机为毫秒级失败**，成本是残留而非耗时） | F21：慢 worker 场景的耗时**全是失败删除**（Windows 删不掉打开中的文件），且跑两次。**C4 本轮不做** → 这段成本留在原地，残留（`.part` / `.unpacking-*`）由下次 `_run_provision` 开跑前 / `atomic_download` 前置清理兜底，实测重启**无** `hash_mismatch` |
| `destroy`（shutdown） | **0.4s**（构造参数） | `AsstStop` 亚毫秒；`AsstDestroy` 可能无限阻塞 → 0.4s 后放弃、detach + 保活 wrapper（既有机制 `runtime.py:1461-1488`） |
| **命令循环收尾**（宿主 cancel + gather 我们的任务） | **≤ 0.4s** | 唯一硬性要求是 **C1（禁 `to_thread`）**：否则 `shutdown_default_executor()` 的 join 会吃掉整个预算。这一条是 `[INFERENCE]`——需 `neko-sandbox` 在"下载进行中关停"实测确认（F19 只覆盖了下载刚起步） |
| **`on_shutdown` 钩子** | **0.9s**（`wait_for` 总闸，包住 cancel+destroy） | 宿主侧墙钟 = 命令循环收尾（≤0.4）+ hook（≤0.9）≤ **1.3s < 1.5s**，余 0.2s 给解释器退出；超闸记 warning 并返回 `Ok`，钩子永不抛 |
| **残余风险**（只有一个未测数） | — | 插件侧已量：快 worker 438ms / 慢 worker **1453ms**（C1 落地后不再有 join 项）。**只剩子进程级墙钟未测**（含宿主 `terminate()+join(0.5)+kill()` 三段）——它决定"用户能否感知到关得难看"，但已不改本轮任何代码（C4 冻结） |
| 热重载 / 卸载 | 同 0.9s | `hot_reload_service` 用同一常量（`hot_reload_service.py:96`） |

`[VALUE JUDGMENT]`：**不建议**为了迁就 1.5s 去调 `NEKO_PLUGIN_SHUTDOWN_TIMEOUT`（那是全局配置，用户机器上不会设）。插件必须自己装得下。

---

## 6. 改动文件清单

| 文件 | 改动 | 规模 |
|---|---|---|
| `__init__.py` | ① `on_startup` 只读配置；② 新增 `_on_command_loop_start` + `_bootstrap_and_connect` + `ensure_bootstrapped()`（兜底）；③ `MaaRuntime(...)` 增 `destroy_timeout=0.4`；④ `on_shutdown` 加 0.9s 总闸 | ≈90 行增/改 |
| `maa/runtime.py` | ① `cancel_download(grace=)` + 构造 `cancel_grace`（C2，**dev 已落地**）；② 跨循环降级（C3，**dev 已落地**，零成本防御）；③ `to_thread` → `_spawn_daemon_call` ×4（C1，**已落地并对向验证**）；④ ~~C4 清理顺序~~ → **下一轮** | 本轮 0（C4 冻结） |
| `tests/_fakesdk.py` | **新增**：只实现 `plugin.sdk.plugin` 的装饰器与 `Ok/Err/SdkError/unwrap_or/NekoPluginBase`（纯开关，无业务） | ≈80 行 |
| `tests/test_lifecycle.py` | **新增** L 组用例（见 §7） | ≈300 行 |
| CI / `docs/STATUS.md` | 登记第 4 条测试命令 `python tests/test_lifecycle.py` | 1 行 |
| `docs/01-architecture.md` | §5.3 钩子边界改写（startup 不再 bootstrap；新增 command_loop_start 契约） | 一段 |

**不做（本轮明确撤掉的三项）**：① `config.example.toml` **一个字不改**（含注释——它关于"不要放 `[plugin_runtime]`"的警告经复核是**对的**）；② `plugin.toml` 不改（业务段名与自启都无需动）；③ `_read_config` 不改（不做双段兼容——没有改名就没有旧段问题）；④ 不改 `maa/adapter.py`、`maa/provision.py`、`companion/service.py`、`runtime.py` 的任何既有默认值（`cancel_grace` 是新增可选参数，默认仍 5.0）。

---

## 7. 测试应锁死的行为（交给 TDD 直接照做）

新增 `tests/test_lifecycle.py`，`L` 组，刻意**复刻宿主的循环代际**（F1/F2/F3）。所有用例都是"三次 `asyncio.run`"，不需要宿主。

| ID | 用例 | 断言（必须打到真代码） |
|---|---|---|
| L01 | startup 不产生后台任务 | `asyncio.run(on_startup())` 后：`runtime` 仍未构造 / 或 `download_task is None`；`asyncio.all_tasks()` 在 run 结束前为空 |
| L02 | startup 不拖时间 | `on_startup` 墙钟 < 2s（假 `config.dump` 故意 sleep 0.1） |
| L03 | 钩子在常驻循环里启动引导 | `asyncio.run(_on_command_loop_start())` 后 `runtime.download_task` 非 None 且 `download_task.get_loop() is asyncio.get_running_loop()` |
| L04 | 钩子幂等 | 连调两次 `_on_command_loop_start()` → 只有 **1** 个 download task，`bootstrap` 调用计数 == 1 |
| L05 | 入口不阻塞 | 注入会永久挂起的 fake fetcher，`arknights_capture` 在 `downloading` 时 **<0.2s** 返回 `Err`，且 data 带 progress |
| L06 | **跨代循环不炸** | loop1=startup、loop2=钩子+5 个 entry、loop3=shutdown；三段全部无 `RuntimeError`/`ValueError`；`adapter.stats().loop_binds == 1` |
| L07 | 下载完成自动 connect | fake fetcher 立刻成功 → 驱动协程结束后 `state == "ready"`，`connect` 调用 == 1，且 `force=False` |
| L08 | repair 不自伤驱动协程 | 下载中调 `handle_engine_repair(clean=False)` → 驱动协程**不抛** `CancelledError`、不结束进程，最终 `state=="loaded"` 且 `connect` 只发生 1 次 |
| L09 | 关停预算 | fake runtime 的 `destroy` 故意 sleep 10s → `asyncio.run(on_shutdown())` 墙钟 **<1.0s**（闸 0.9 + 开销）、返回 `Ok`、无异常泄漏 |
| L10 | 跨循环 cancel 降级 | 在 loop2 建 download task，loop2 结束后 loop3 调 `cancel_download()` → 不抛 `ValueError`，返回，且 `state=="absent"` |
| L11 | `L08` 的残留清理 | 关停/取消之后：`engine_root.parent` 下无 `*.unpacking-*`/`*.old-*`，cache 下无 `*.part`/`*.lock` |
| L12 | 配置读取形态（**锁死"别读嵌套"**） | ① `{"arknights":{...}}` → 读到（旧种子）；② 顶层换任意段名 → 仍读到；③ `{"plugin":{"arknights_neko_plugin":{...}}}` → **读不到**（运行时该位置恒被 manifest 覆盖） |
| L13 | 未知键被白名单过滤 | 段里塞 `resource_dir`/`engine_url` → `_config` 里不出现 |
| L14 | **下载进行中关停 + 残留边界** | fake fetcher 卡 50% → `on_shutdown`。**分两层断言**：钩子层可断言（闸 0.9s → 墙钟 <1.0s）；**进程整体退出时间只记录不断言**（命令循环收尾归宿主）。另断言：`state=="absent"`、错误码 `cancelled`、**不得出现 `hash_mismatch`**；残留**不设上限**（慢 worker 允许 177MB `.part`，C4 冻结到下一轮），只断言"下一次启动后消失"（`atomic_download` 前置清理，实测无 `hash_mismatch`） |
| L15 | **钩子只 kick 不等待**（回归守卫，不是现存 bug） | fake runtime 的 `bootstrap()` 故意 sleep 2s → `_on_command_loop_start()` 墙钟 **<0.2s**，**且引导协程仍在跑**（`download_task` 非 None / driver 未结束）。谁把 `await bootstrap()` 写回 `_boot`，这条立刻变红。注意 L06 全绿证明不了它：都在同一循环，await 只是拖慢 downlink，不会炸 |

`test_contract.py` 追加 2 条（纯静态，零依赖）：

| ID | 断言 |
|---|---|
| X1 | `plugin.toml` 的 `[plugin_runtime]` 存在且 `auto_start is True`、`enabled is True`（**这条是唯一真正决定自启的配置**，F16）——照 `registry.py:1296` 的读法写，不是照 profile 生成器的读法写 |
| X2 | `config.example.toml` **不得**出现 `[plugin_runtime]`（防"第二个真相源"回归；注释里已有此约定，这条把它变成红灯） |

**给 `neko-sandbox` 的联调清单**（真运行时，不是单测）：
1. 手动放置场景：把插件目录直接放进 `plugins/`（无 override 记录）→ 重启宿主 → `state` 应离开 `absent`（验证 F16 路径①：`plugin.toml` 的 `auto_start` 生效）；
2. 市场安装场景：装完先确认 `/plugins` 里 `auto_start=false` 是**预期**（override + pending 审批）→ 拨开关 → 重启 → `state` 离开 `absent`；
3. 下载中拔网 → `state` 回 `absent` 且 `last_error.code == "download.failed"`，**不得**出现 `cancelled`；
4. SIGTERM（分别在"未开始下载"和"下载到 50%"两个时刻）→ 重启不出现 `engine.hash_mismatch`；同时把两次关停墙钟记下来，回填 §5 残余风险；
5. ~~连点两次 entry 验幂等~~ **已由 `e_gate.py` 更强地覆盖**（10 并发 `_ensure_bootstrapped()` + `_read_config` 插 `await sleep` 让出点 → `MaaRuntime` 构造次数 1）；~~startup 里起线程再 shutdown~~ **不做**（当前 startup 不起线程，测不存在的东西只会让报告虚胖）。

---

## 8. 遗留（下一轮 / 已裁决）

1. **C4 清理顺序 —— team-lead 裁决本轮不做，下一轮**（理由见 §3 的 C4 行）。事实与改法已取证完整，照着那一行即可落地；本轮 `_run_provision` 与 `_cleanup_partials` 冻结。
2. **`state=verified` 遗留窗口 —— 已修（本轮）**：取消/异常落在 **verify 或 unpack** 阶段时，原先只有 `DOWNLOADING` 会降级 → 状态停在 `verified` + `last_error=cancelled`，而磁盘上 `engine_root` 不存在；窗口内 `ensure_ready()` 会报 `required=("engine_unpacked",)`（诊断误导，非正确性）。dev 已把 **三处**降级判据（`CancelledError` / `EngineError` / `BaseException`）统一改成 `in (EngineState.DOWNLOADING, EngineState.VERIFIED)`。
3. **D3 保持"零改动"**（依据 F16/F17/F18 + sandbox 实测）。若将来市场审核要求 profile "看起来完整"，那是**纯展示性**改动，必须写明"无运行时收益"，不并入修复。
4. **`_on_command_loop_start` 是宿主内部约定**（`getattr` 取，SDK 未公开声明，官方文档未写）。已有 2 个宿主内置插件 + 1 个宿主单测依赖它（F6/F7），`[FACT]`。风险：宿主改名 → 静默失效；缓解是兜底入口懒引导（首个入口前不预下载 = sandbox 的方案 a）。

---

*生成时间：本轮 R5 · 基线 `c65b52d` · 未修改除本文件外的任何文件*
