# A1865 全量深审 · 修复记录

基线 `29c7fdc` → 提交 `2046ec7` + `232a888`。测试从 143 条增至 **161 条**（契约 123 / 业务 19 / 生命周期 19），三轮连跑同哈希全绿。

## 0. 结论先行

审计列出的 13 条 + 产品建议，**11 条成立并已修**、**2 条判定成立但改法与原文不同**（⑨⑫）、**4 处事实被复核推翻**（见 §4）。另在实现过程中发现并修掉 5 个审计未列的真缺陷。

## 1. 逐条处置

| # | 判定 | 处置 | 守门用例 |
|---|---|---|---|
| ① 截图推送被静默拒收 | 成立（比原文更严重） | 内联上限改 320 KiB 原图 + `len(raw)*4/3+512` 预算；超限一律 `images.upload`；`payload_too_large` 进稳定码；未交付返回 Err | S18 / S19 |
| ② yui 只有 3 个工具 | 成立 | `arknights_status` 注册 `llm_tool`；3 处死引用 `stage` → `state` | X05 |
| ③ 配置只在启动读一次 | 成立（原文只说了一半） | `@lifecycle(id="config_change")` + 派生字段改现读（`verbose`/`max_inline_image_bytes` 原本构造期固化） | L18 |
| ④ 下载对国内用户不友好 | 成立（但病因不同） | 代理默认尊重 env；3 次退避重试；Range 续传 | P33 / R27 / R28 |
| ⑤ `arknights_memory` 空功能 | 成立 | 分析成功写 `last_stage`；干员/仓库如实标未实现 | L19 |
| ⑥ 关卡分析价值低 | 成立 | exact-first + `fullmatch` 归一（挡住 `H7-4→7-4` 假匹配）；库外文案改"没有资料"；不再白截一张图 | S17 |
| ⑦ 下载进度倒退 | **一半成立** | 55 与 99 之间无 await，用户观测不到回退；真问题是 60/90/100 被状态门丢弃、永久停在 55。改：下载映射 0–50 + 高水位 + 阶段门放开 | R26 |
| ⑧ 绝对路径泄漏 | 成立（比原文更宽） | head 去路径；`data["path"]` 仅 `save=True`；`save=false` 也给路径这一半原文没写 | S18 |
| ⑨ `repair clean` 清不干净 | **部分成立** | DLL 锁导致残留为真；"改目录名会 WRITE_ERROR"**被实测推翻**。改：`PurgeOutcome` 上报残留 + 文案提示重启宿主，不改状态落点 | R14b |
| ⑩ 装载超时 20s + 无单飞 | 成立 | 60s + 单飞 flight（`concurrent` Future + `shield`）+ 超时不落 FAILED + `load_inflight` 可观测 | L17 |
| ⑪ 连接超时 10s | 成立 | 15s + 超时后 `Connected 事件 && AsstConnected` 双证据复查 | A19 / A20 |
| ⑫ 解压对全部条目做严格名检查 | 成立 | 拆两档：穿越检查对全部、严格名只对落盘条目；长路径诊断 | P30–P32 |
| ⑬ 其他小项 | 3 成立 / 1 说错 | 名单字符串拆分、镜像源文案、`_driver_task` 持引用并取消；"命令循环 config.dump 多拖 3 秒"被推翻（走进程内读） | X06 / L18 |

产品建议：**不加** `[permissions.require.*]`（宿主无此词表）；`[plugin.database]` 保留但 `enabled=false`；README 改为如实列四类能力。

## 2. 审计未列、实现中发现并修掉的缺陷

1. `images.upload` 以**位置**传 `mime`，而真签名是 keyword-only → `TypeError` 被 `except Exception` 吞 → 每次大图静默落盘。假实现接受位置传参，143 条用例全绿也抓不到。
2. `_last_error` 全仓无清空路径 → "`state=ready` + 上次超时码"的矛盾快照长期存在。
3. 中途断流（`ConnectionResetError`/`TimeoutError`）被归成 `WRITE_ERROR`，用户会去查磁盘权限；`IncompleteRead` 更会裸穿出模块。
4. `verbose_diagnostics` 是无读点的死配置项；`_last_frame` 是只写不读的死状态。
5. `bootstrap(force=True)` 之后，上一轮卡在 socket 的 worker 会把新进度推乱（`_progress_max` 已清零挡不住）。

## 3. 变更面

生产代码：`__init__.py`、`maa/{runtime,adapter,provision}.py`、`companion/{service,knowledge}.py`、`plugin.toml`、`config.example.toml`。
文档：`README.md`、`docs/{01-architecture,02-test-plan,STATUS}.md`。
测试：`tests/test_{contract,service,lifecycle}.py`。

七态状态机、迁移表、`download_progress` 的"仅 DOWNLOADING 有意义"契约均未改。

## 4. 对审计原文的更正（保留，供下一轮引用）

| 原文 | 复核结论 |
|---|---|
| ⑨ "`_commit` 改目录名可能被拒，报 WRITE_ERROR" | **不成立**：被映射 DLL 不阻止目录 rename（本机实测 `os.replace(root, backup)` 成功）。真危害只是"clean 不回收磁盘 + 静默" |
| ① 建议"用 llm_tool 图片信封把图还给 yui，单张 2 MB" | **不成立**：信封单张 b64 上限 500 KiB，超了静默重编码或丢图，比 push 更窄；realtime 会话根本看不到图 |
| ① "宿主超限返回 `payload_too_large`" | 归属错：该码由 **SDK 本地**产生；宿主自己的叫 `payload_too_big`，只写日志不回报 |
| 产品建议引用的 `sdk/shared/permissions/catalog.py`、`system_audit.py` | 宿主仓库**无此文件**；真实权限词表是 UI surface 的 7 个键，且不做能力门禁 |
| `[plugin.database]` "开了但没用" | 半对：插件确实不用 `self.db`，但宿主 `resolve_db_config()` 真读该表——所以保留段并置 `enabled=false`，而非删除 |
| ⑬ "命令循环里 `config.dump()` 多拖 3 秒" | **不成立**：走进程内读，只有本地读失败才退化到 IPC |

## 5. 未验证（不要当已覆盖）

- 真机 295 MB 包：解压/清理阶段取消后的 `.part` 残留、装载真实耗时（60s 是否够）、连接超时 15s 是否够 —— 全无真机数据。
- 代理链路只在本地死代理上验过"生效/不生效"，未过真实企业代理。
- `R14b` 的残留强断言只在 Windows 成立；POSIX 分支标 `Blocked`。
- 长路径诊断靠 `mock.patch("maa.provision.os.name","nt")`，不是真 nt 环境。
- 市场侧 `pytest` 仍只收集 `test_smoke.py`（`collect_ignore` 不动，Windows 专属用例在 Linux 必红）。

## 6. 下一轮清单

1. `hint` 里入口 ID → UI 显示名（会打红 `_ACTION_RULES` 9 行，需要同批改测试表）。
2. `docs/02-test-plan.md` 补 L 组表格（L01–L19 从未登记，X01 闸门不覆盖 L）。
3. 跨进程续传（被硬杀、`finally` 未跑到）的端到端用例。
4. `EngineHashMismatch` 增加 `detail` 字段，把 `resumed_from` 从日志搬进错误对象。
5. 真机烟测：一次完整安装 + 一次截图 + 一次 repair，采集 ①④⑨⑩⑪ 的真实耗时与残留数据。
