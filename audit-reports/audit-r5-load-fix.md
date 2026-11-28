# R5 加载修复报告：目录名、启动期下载取消、跨循环对象

> 基线 `c65b52d` · 宿主快照 `D:/neko-sandbox/repo@9292466`（2026-11）· 被测插件 `arknights_neko_plugin`
> 证据分级：`[FACT]` 有命令输出或源码行号 · `[INFERENCE]` 由已知事实推导 · `[未验证]` 明确未测

---

## 0. 结论

| 外部报告的三条指控 | 裁决 | 说明 |
|---|---|---|
| A. 目录名与 `plugin.id` 不一致导致拒绝加载 | **成立（P0）** | 宿主判据是严格字符串相等，本机**不认**连字符；连接（junction）也会被 `resolve` 穿透 |
| B. 首次启动的后台下载被宿主立刻取消 | **成立（P0）** | 取消发生在 `_fetch` 第一秒内，不是超时 |
| C. `config.example.toml` 缺 `[plugin_runtime]` 导致不自启 | **不成立** | 运行时 `auto_start` 读已安装 `plugin.toml`；打包 profile 是 legacy 资产 |
| D. `[arknights]` 段名与 plugin_id 不一致，打包 profile 丢业务默认值 | **成立但无运行时影响** | 用户配置来自 `config.example.toml` 逐字节拷贝，`[arknights]` 照常生效 |

**必须由用户执行的一步**：把仓库目录改名为 `arknights_neko_plugin`（或按该名字重新 clone）。这是 A 的唯一确定解，代码改不了。

---

## 1. 三条指控的证据

### A. 目录名 `[FACT]`

宿主 `plugin/server/application/plugins/project_sources.py:78`：

```python
if source_dir.name != source.plugin_id:
    raise ValueError("Project directory must be named after its plugin ID ...")
```

实测三种目录名：

```
neko-plugin            -> ValueError: ... not 'neko-plugin'
arknights-neko-plugin  -> ValueError: ... not 'arknights-neko-plugin'
arknights_neko_plugin  -> OK（entry 归一化为 plugins.arknights_neko_plugin:...）
```

连接为什么不行：添加项目时先 `Path.resolve(strict=True)`（`plugin/server/application/plugin_projects.py:153`），Windows 上 resolve 会穿透 junction，名字变回真实目录名，仍然不等。**实测**：名字正确的 junction 被拒，真实同名目录通过。

### B. startup 取消下载 `[FACT]`

- 宿主 startup 钩子跑在一次性 `asyncio.run()` 里（`plugin/core/host.py:1327`），钩子一返回就取消剩余任务并关闭循环。
- 原实现 `on_startup → _boot → runtime.bootstrap() → _start_download()` 用 `asyncio.create_task` 起下载（`maa/runtime.py:705`）。
- 复现：`_fetch` 写 `.part` 后 sleep 3s，被 `CancelledError` 打断于 **+1.00s**；钩子返回后 0.5/3/5s 三次采样均为 `state=absent`、`last_error=cancelled`、`.part` 已删、标记文件不存在。
- 对照组（同一个 `on_startup`，但等待发生在同一循环内）能跑到 `unpacked`。⇒ 取消确由循环收尾触发。

顺带一条此前没被注意的事实：`asyncio.run` 收尾会 `shutdown_default_executor()` **join 默认执行器线程**。裸 `run_in_executor(None, sleep, 3.0)` 实测让 `asyncio.run` 返回耗时 **3000ms**，与阻塞时长 1:1。⇒ 原代码里"startup 立即返回"这句话本身也不成立。

### C/D 打包与自启 `[FACT]`

- 自启判定只读已安装 `plugin.toml` 的 `[plugin_runtime]`（`plugin/core/registry.py:1289-1296`，并被 install 期 override 覆盖）。实测：原样安装 → `auto_start=True`；删掉该段 → `False`。
- 打包 `profiles/default.toml` 是 legacy 产物（`installation_transactions/uninstall.py:875` 原文："Package profiles are legacy export artifacts, not runtime state."）。
- **首次安装即使写了 `auto_start=true` 也不会自启**：宿主有安装安全闸，持久化 override 优先于配置。这是宿主的策略，TOML 改不动。

---

## 2. 改了什么

### 生产代码

| 文件 | 改动 |
|---|---|
| `__init__.py` | `on_startup` 只 `_read_config()`；新增 `_on_command_loop_start`（常驻循环引导）、`_ensure_bootstrapped`（入口兜底）、`_ready_service`（7 入口统一取服务）、`_bootstrap_and_connect`（下载完成后自动连接）；`_boot` 拆成「闸门 + 构造」两段（失败回退闸门并清半成品）；`on_shutdown` 加 0.9s 总闸、超闸后 `destroy_nowait()` 兜底；`arknights_status` 在 service 缺失时仍返回状态快照 + `boot_error`；构造传 `destroy_timeout=0.4`、`cancel_grace=0.3` |
| `maa/runtime.py` | `download_task` 只读属性；`cancel_download(grace=5.0)` + 跨循环降级（异循环不 await、不抛、仍落 `absent`）；6 处 `asyncio.to_thread` → daemon 线程 `_spawn_daemon_call`；取消降级判据从 `DOWNLOADING` 扩到 `(DOWNLOADING, VERIFIED)`（三个分支） |

### 测试与文档

- 新增 `tests/test_lifecycle.py`（L01–L16）与 `tests/_fakesdk.py`：复刻宿主「startup / 命令循环 / shutdown」三代 `asyncio.run`，锁死引导时机、跨循环不炸、下载后自动连接、关停预算、跨循环取消降级、配置读取回归。
- `README.md`：目录名硬约束、源码目录不会自启、首装需手动开自启、`on_startup` 新职责、权限需求；删掉失效的「约 2 ms 返回」承诺。
- `scripts/prepare-plugin-dir.ps1`：只读预检（目录名 vs `plugin.toml` id），可显式 `-Rename` 改名；不删任何目录。
- `.github/workflows/tests.yml` 接入 `python tests/test_lifecycle.py`；`docs/STATUS.md` 同步命令与条数。

---

## 3. 验证结果

```
python tests/test_contract.py   → 111 / 111
python tests/test_service.py    →  16 /  16
python tests/test_lifecycle.py  →  16 /  16
python tests/test_smoke.py      →  ok
Ruff（CI 同参 --isolated --ignore-noqa，双 cwd）→ All checks passed!
```

真实 SDK 侧（`D:/neko-sandbox/repo` 的 venv，把仓库复制成 `arknights_neko_plugin` 目录）：导入成功，识别 **7 entry + 2 lifecycle（startup/shutdown）+ 3 llm_tool**。

沙箱实测数据 `[FACT]`：

| 场景 | 循环收尾 | shutdown 钩子 | 残留 |
|---|---|---|---|
| 下载 59% 关停，worker 0.12s 响应 | 422 ms | 16 ms | 无 |
| 下载 59% 关停，worker 拒取消拖 2s | 875 ms | 578 ms | `.part` 177 MB |
| 解压中取消（持句柄） | 781 ms | 422 ms | `maa.unpacking-*`（1 个目录 3 项） |
| 校验中取消 | 15 ms | — | 无 |

**边界**：以上是**插件侧**墙钟；宿主 `terminate()/join/kill` 未测，不对整机 1.5s 作承诺。

---

## 4. 残余风险与已知问题（本轮不修）

1. **半包清理顺序**（下一轮）：取消时 worker 仍在写盘，Windows 上 `unlink` 失败被 `suppress(OSError)` 吞掉，`.part`/`.unpacking-*` 留到下次启动；同一条清理跑两次，两次都付费。不是正确性问题（下次 `atomic_download` 前置清理 + glob 清理兜底，实测无 `hash_mismatch`）。修法：先确保 worker 退出再删、只删一次，且跳过时要打日志。
2. **`on_shutdown` 超时路径不落状态**：0.9s 闸触发时 `_shutdown_inner` 被取消，`state` 可能停在 `downloading`，只能返回 `Ok`。进程即将退出，影响仅限最后一条状态快照。
3. **`_on_command_loop_start` 是宿主内部约定**（`getattr` 取，SDK 未公开）。宿主改名则退化为「首个入口才懒引导」——仍可用，只是不会预下载。L15 锁死了「钩子不得等待装载」。
4. **daemon 化的固有代价**：`_commit`/`_purge` 在进程退出时可能被拦腰掐断，留下半棵树；`engine.json` 只在换入前写，下次 `bootstrap` 会发现并重走，不会产出"坏引擎"。
5. **repair 窗口已由 L08 守门**：`8b8af68` 把 2 s 预算算在协程开头，repair 晚于 2 s 就仍会让驱动退出；`a70c12f` 改成按每次 None 窗口计时，`511512a` 再把"重启意图"传给被取消的任务（否则它自己仍会把状态推成 `ABSENT`）。L08 现在把 repair 推迟到 2.2 s 并断言 `connect == 1`。
6. **下载执行器仍是 `ThreadPoolExecutor`**：卡在 socket 上的下载线程可能被解释器 atexit join；`cancel_grace=0.3` 已压缩窗口，但未结构消除。
6. **打包 profile 不含业务默认值**：`config.example.toml` 的业务段叫 `[arknights]` 而非 `arknights_neko_plugin`。运行时无影响（用户配置是逐字节拷贝），仅打包产物不完整。

---

### 明确未验证（不要当已覆盖）

- 真机 295 MB 安装包在"取消落在解压/清理"时的 `.part` 残留：只有小文件级用例（L11/L13）覆盖；真机 + 杀软扫描下未测。
- 驱动协程**退出之后**的 repair 不会自动连接（协议 ④ 的收窄口径）：此时连设备需用户显式点 `arknights_reconnect`。
- 真机上 `cancel_unawaited` 是否真的发生过：只有 `lifecycle_stats` 可观测点，没有真机数据。
- 宿主侧 `terminate/join/kill` 的整机墙钟：未测，不对 1.5 s 作承诺。
- 本机未安装 ruff：`All checks passed!` 由 0.12.4 / 0.16.9 两个版本 × 双 cwd 跑出，但不在 CI 之外的第三方环境复核。

## 5. 复验与复现

```bash
python tests/test_contract.py
python tests/test_service.py
python tests/test_lifecycle.py
python tests/test_smoke.py
```

- 目录名预检：`powershell -NoProfile -File scripts/prepare-plugin-dir.ps1`
- 运行时证据脚本与日志：`audit-reports/evidence-r5/`（需配套宿主快照，不能在插件仓库内独立运行）
- 设计依据：`audit-reports/design-r5-load-fix.md`

---

## 6. 复验记录

| 项 | 结果 |
|---|---|
| `test_contract.py` | 111 / 111 |
| `test_service.py` | 16 / 16 |
| `test_lifecycle.py` | 16 / 16（连跑 3 次稳定） |
| `test_smoke.py` | ok |
| Ruff（CI 同参，全仓） | All checks passed |
| GitHub Actions `Verify N.E.K.O Plugin` | success（46111649965） |
| GitHub Actions `Tests` | success（46111649668） |

提交：

```
8b8af68 fix(lifecycle): follow a restarted download instead of exiting
e18a564 fix(runtime): defer partial cleanup when the loop is already closed
48ee2bb fix(lifecycle): bootstrap on the command loop instead of startup
```

后两条是审查阶段补的真缺陷，不是收尾美化：

- `e18a564`：旧 provision 任务的 finally 会删掉**新任务**刚写的 `.part`；循环已关时更不该无条件清理。
- `8b8af68`：repair 的 cancel→restart 之间有一个 `download_task is None` 的窗口，驱动协程读在那里就会退出，于是"引擎修好了、但永远不自动连接"。
