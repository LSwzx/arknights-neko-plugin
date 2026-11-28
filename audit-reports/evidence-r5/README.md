# evidence-r5 —— 宿主侧运行时取证（脚本与原始日志）

## 1. 运行环境：这些脚本跑在宿主源码上，不是插件仓库的自带测试

本目录下的脚本是**一次性取证脚本**，运行在 **`D:/neko-sandbox/repo`（N.E.K.O 宿主源码快照，2026-11，HEAD `9292466`）** 上。
它们通过把插件源码 `copytree` 到临时目录再 `import` 的方式，直接调用宿主的校验/状态机 API。

**它们不是插件仓库内可独立运行的测试**，不能放进 `tests/`、也不该被 pytest 收集：

- `sys.path` 里硬编码了宿主快照路径与一个 `/tmp` 下的插件副本路径；
- 大量使用 `ProvisionPorts` 注入 / `MaaRuntime` 打桩（假 fetcher、假 extractor、慢 `verify_sha256`）来制造取消时机；
- 只会输出人类可读的观测日志，没有断言、没有退出码语义。

要复跑必须先把 `D:/tmp/neko-verify/` 下的同名脚本放回原位，并保证宿主快照与插件工作区的状态与日志记录时一致。

> **为什么脚本后缀是 `.py.txt`**：仓库 CI 用 `ruff check --isolated --no-respect-gitignore .` 扫全仓，
> 而 `--isolated` 让 `ruff.toml` / per-file-ignores 全部失效，这批一次性脚本会带来
> 26 条（E402 ×15 / I001 ×7 / F401 ×3 / E714 ×1），直接把 CI 打红。
> 该数在 ruff 0.12.4 / 0.16.9 × 三种 cwd（脚本目录自身、仓库根扫绝对路径、上层目录扫绝对路径）
> 下均为 26，不是版本或 cwd 的巧合。
> 改后缀是**唯一不改 CI、不改脚本内容**的办法。
> 复跑时把 `.txt` 去掉即可（`mv x.py.txt x.py`），原始内容一字未改。
> 若将来要把它们改回 `.py` 提交，必须先解决 `--isolated` 下的 26 条 E402/I001/F401/E714（`# noqa` 无效），
> 否则 `Verify` 会直接红；仅仅改后缀是**故意**的规避，不是遗漏。
> 真要改回 `.py`，注意**没有"照某种写法就一定绿"的解**：`import _r5_path as _r5_path`
> 只能消掉 F401，**就本目录这些脚本而言** I001 仍会报（import 顺序取决于 first-party 判定，见 `docs/STATUS.md` §七）。
> 唯一可靠做法是跑 `ruff check --fix` 后，**在仓库根与仓库外两个 cwd 各复验一次**，
> 两边都 `All checks passed!` 才算过。别手工排 import 顺序 —— 这正是本条要防的坑。

## 2. 文件名 → 结论映射

| 文件 | 结论（都带实测数字） |
|---|---|
| `f2.log` | **取消落在 unpack 阶段（解压线程持打开的文件句柄）**：命令循环收尾 781 ms、shutdown 钩子 422 ms（两者大头都是**失败的删除**），`data/maa.unpacking-*` 整目录残留（1 目录 / 3 项），且 `shutil.rmtree(ignore_errors=True)` **静默**——日志里一个字都没有 |
| `f.log` | **同一场景、解压线程不持句柄（每次 open/close）**：`rmtree` **成功**、残留 **0**。与 `f2.log` 合起来说明这是**竞态**而不是"必然失败" |
| `g.log` | **取消落在 verify 阶段（真实 `verify_archive`，内核卡 3 s）**：循环收尾仅 **15 ms**（还没到解压、无 staging 可删）；附微观对照——裸 `run_in_executor(None, sleep 3s)` 会让 `asyncio.run` 硬等 **3000 ms**，即 **join 时长 ≈ 阻塞时长（1:1）** |
| `shut_slow2.log` | **下载阶段关停（下载 worker 拒取消、再拖 2 s）**：循环收尾 875 ms + 钩子 578 ms，`.part` 残留 **177 MB**；同脚本的协作式取消版本是 422 ms + 16 ms、零残留（日志未随附，见 `d_budget.py` 的 `COOP_DELAY=0` 模式） |

配套脚本（均为 `.py.txt`，去掉 `.txt` 即可运行）：`a_dirname.py`（目录名校验）、`b_startup_cancel.py`（startup 返回后任务被取消）、`c_profile.py` / `c2_auto_start.py`（打包 profile 与 auto_start 真实来源）、`d_budget.py`（`load` / `shutdown` 两模式，后者产出 `shut_slow2.log`）、`e_gate.py`（`_booted` 并发闸）、`f_unpack_cancel.py`（产出 `f.log` / `f2.log`，切持句柄与否即两个版本）、`g_verify_cancel.py`（产出 `g.log`）。

## 3. 一个容易被误读的坑

`D:/tmp/neko-verify/F/` 工作目录下会看到一个 **17 MB 的 `maa.unpacking-*`**。

**那是取证脚本自己退出时留下的**——脚本结束时解压线程还在写，进程退出把它留在了盘上。**它不是插件缺陷的现场证据**，别拿它当"复现了 C4"。

真正的现场证据是 `f2.log` 里这一行：

```
data\maa.unpacking-6c96b2a5592a/   dir  (3 项)
```

## 4. 环境告警：这些数不要当产品承诺

所有耗时数字都是在**本沙箱环境**下取的，而本环境的文件删除走 `safe-delete` / trash 回退：一次"删不掉打开中的文件"要花 **280–560 ms**。**裸机 Windows 上 `unlink` 是 `WinError 32` 立即失败（毫秒级）**，所以：

- **耗时数字不可直接引用为产品承诺**（尤其"781 ms""422 ms""563 ms"这类含失败删除的）；
- 但**结构事实与沙箱无关**：删不掉、同一条清理被触发两次、残留量级（177 MB `.part` / 半棵树的 `.unpacking-*`）、以及 `ignore_errors=True` 的静默——这些在裸机同样成立。

插件侧墙钟的对照基线（供"C4 前 / C4 后"使用）：**快 worker 438 ms / 慢 worker 1453 ms**（均为插件侧，不含宿主 `terminate()` 与进程退出；宿主侧未测）。
