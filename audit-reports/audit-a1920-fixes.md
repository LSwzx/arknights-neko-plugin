# A1920 第三轮复审 · 修复记录

基线 `2bcaa3b` → 本轮提交。测试 169 → **179 条**（契约 131 / 业务 26 / 生命周期 22），两轮同哈希全绿，ruff 与 X01/X02 全绿。

## 0. 结论先行

复审说"10 项里 8 项真修好、2 项只修一半"，两项半修（`_last_error` 清理、L18 反向用例）已修全；新发现 5 条（N1–N5）全部处理。真机烟测按排期顺延，本轮不含。

## 1. 两项"只修一半"

| 项 | 补完方式 |
|---|---|
| `_last_error` 只在连接成功时清 | 两个清空点，判据不同：① `_start_download` 无条件清（新一轮开始，且 `bootstrap` 对 LOADED/READY 提前返回，走到这里必然无可用引擎，不存在"抹掉生效中的故障"）；② 进 LOADED 时按**错误码家族**清（`PROVISION_CODES` 五码：download/hash/unpack/layout/load_failed），`AdbDisconnected`/`CaptureTimeout` 等运行期真因**保留**。挂在唯一状态写入口 `_set_state`，避免"5 个进 LOADED 的入口漏一个" |
| L18 反向用例打不到真实分支 | 钩子已不调 `dump`，旧注入形同虚设。改为断"`dump` 调用次数不变 + `_config` 逐键不变"，并新增 L22 覆盖"`new_config` 是 Mapping 但白名单键为空"的守门分支（含"只给一个键必须真的应用"的反向对照） |

## 2. 新发现 N1–N5

**N1（中）`_boot_error` 没脱敏** — 拆两层：
- `OSError` 族走**结构式提取**，只出 `errno`/`winerror` 数字，**根本不读 `str(exc)`**（路径就在 `exc.filename`，靠正则不如不进串）；
- 其余走 `sanitize_maa_text(str(exc), limit=160-len(name)-2)`（先折叠后截断、总长含类名、空结果退类名），并在结果含 `<路径>` 时**截尾**——堵住"路径带空格、末段是裸词"的漏用户名缺口。
- 定性更正：这是**纵深防御**，不是现存泄漏（`data_path()`/`cache_path()` 只做拼接、两个构造函数只存 `Path`、`_read_config` 吞异常）。

**N2（轻，竞态）装载占位永不清** — 光加锁不够：`_publish_load_success` 在 `flight` 置 done **之前**执行，锁内查 `flight.done()` 仍会写占位。判据换成 **flight 身份**（`_load_published_flight`），超时方在同一把 `_load_lock` 里判"我等的这一份有没有公布过"，返回三态 `INSTALLED / PUBLISHED / SETTLED`。4000 次交错压测零残留。

**N3（轻）repair 文案没传 phase** — 补 `phase`（与 status 同源）、去重键 `repair:{state}:{phase}:{progress}`、`diagnostics["phase"]`。另加兜底：`verified` + 有百分比 + 无 phase + `<100` 时不再说"校验通过"（"通过"意味着 100%），且不依赖调用方记得传参——status 与 repair 已经各忘过一次。

**N4（轻）测试缺口** — 补 S24（`_state_line` 四阶段渲染文字，含"不许『校验通过』与百分比同句"）、L22、R29 扩（部分字节后断流续传、`SSLZeroReturnError`、握手期 `URLError(reason=SSLError)`）、S23 扩（启动失败带路径异常）、S25（repair 成功路径与去重键）、S26（`phase=None` 不宣布通过，含 100% 反向守卫）、S27（`[permissions.require]` 自检）、R31–R35（`_last_error` 两处清空、家族判据反面守卫、`ensure_ready` 快照、N2 三态）。

**N5（轻）杂项** — `plugin.toml` 注释 id 改 `plugin_sdk.models:invoke`；`conftest.py` 条数 re-pin 到 179；`capture-*.png` 文件名加毫秒 + 4 位随机后缀、保留最近 20 张（只匹配本插件前缀、清理失败不影响落盘）；README 补"经系统代理时审计目标显示为代理地址"的口径（`hosts` 值未改——它们描述的是 URL 主机，改成代理主机是错的）。

## 3. 顺手修掉的三处（复审未列）

1. `ensure_ready()` 在 `READY` 但 `is_connected()` 假时 raise `AdbDisconnected` 却不写 `_last_error` → 用户看到掉线提示、状态页 `error` 却是 None。现在先 `_sink_to_loaded(exc)` 再 raise（raise 行为不变），快照变成 `loaded + adb.disconnected + device=None`。
2. `L03` 用 0.5s 墙钟断言"钩子里没等下载"，同机并行负载下会假红（实测 0.59/0.83s，正常 0.09s）。改结构判据（钩子返回时 `download_task` 必须仍未 done）+ 2s 兜底；同类 `L15`、`A06` 一并处理，`R27` 的"必须真睡过"方向相反、未动。
3. `tests/test_service.py` 的 `SyntaxWarning`（invalid escape sequence）清掉，CI 日志不再脏。

## 4. 仍然没有答案的问题

- **真机**：295 MB 下载、装载 60s、连接 15s、解压几十秒到几分钟的真实耗时；`neko-plugin check` 的实际输出（本机 CLI 不在 PATH）。两项都按排期顺延。
- **`sanitize_maa_text` 仍是正则不是解析器**：10 种形态实测折叠正确，但"路径带空格 + 末段裸词"只能靠上层截尾兜住。要根治得改成 token 级路径解析，收益不抵改动面。
- **`winerror=` 分支未进门禁**：手构造的 `PermissionError` 没有 `winerror`，真 OS 调用在非 Windows runner 上必红，留给 Windows-only/真机冒烟。
- **L 组无机器校验**：X01 正则只认 `[WARPX]\d{2}`，L01–L22 靠人工纪律（已在 §3.6 写明）。不并入正则是有意的——那会让文档闸门变成格式警察。

## 5. 下一轮清单（沿用，未做）

1. 入口 ID → UI 显示名（会打红 `_ACTION_RULES` 9 行，需同批改）。
2. `EngineHashMismatch` 增 `detail`，把 `resumed_from` 从日志搬进错误对象。
3. 网络类失败保留 `.part` 供跨进程续传（需同步改 P17 的"无残留"口径）。
4. 真机烟测 + `neko-plugin check`。
