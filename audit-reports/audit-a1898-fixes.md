# A1898 增量复审 · 修复记录

基线 `d63f2b4` → `bcc823c`。测试 161 → **169 条**（契约 126 / 业务 22 / 生命周期 21），两轮同哈希全绿，CI 双绿。

## 0. 结论先行

复审的三处"改了没改到底"（①③⑦）与六项残留（②④⑤⑧⑩ + 假实现对不齐）**全部修完**。复审对我四条更正的裁决里，**权限那条是我错了**：`permissions/catalog.py`、`declarations.py`、`core/system_audit.py` 都在上游 `350ac324`，我上一轮核的是沙箱旧提交 `9292466`。

## 1. 三处"没改到底"

| # | 复审指控 | 修法 |
|---|---|---|
| ① | `delivered = bool(image_parts)` 只证明"拼出了 part"，上传成功但推送被 backpressure/transport 拒收仍 `ok=True` | `delivered = (有图 part) and pushed`；`pushed=False` → `ok=False` + "图没送到"，并分"没图可发"/"发了没上线"；backpressure 建议重发、`payload_too_large` 只说"得变小"；`save=True` 落盘成功仍 Err |
| ③ | `_read_config` 吞掉 dump 异常返回 `{}`，`on_config_change` 的 except 永远走不到 → 超时会把配置整个清空 | 钩子直接吃宿主深合并后的 `new_config`（零 `config.dump`）；`_read_config` 失败返回 `None`，调用方保留旧值；startup 失败不再固化 `_config_ready` |
| ⑦ | 55–100 只进 `progress_sink`，`_last_progress` 无人读，用户看到"下载 49%"直接跳"校验中" | `download_progress` 窗口放宽到 downloading/verified/unpacked + `progress_phase`；`_state_line` 判据改 `progress is not None` 并按 phase 选词；删掉 `_last_progress` |

用户可见效果（实测）：`(verified, 55, verify)` → "引擎包下好了，正在校验喵，已经 55% 了。"

## 2. 六项残留

| # | 处理 |
|---|---|
| ② `_startup_data` 带 `engine_root` 绝对路径，模型可读 | 从 entry `data` 移除，只进启动日志与引擎报错文案（后者是用户主动排障文本，已写进 `docs/01`） |
| ④ `ssl.SSLError` 不在可重试集合，且被归成 `WRITE_ERROR` | 拆两个判据：`SSLEOFError` 一类 → 重试（`tls=interrupted`）；`SSLCertVerificationError` → 不重试（`tls=cert_verify`）；都不再落 `WRITE_ERROR`。`_commit` 的 `os.replace` 失败改报 unpack |
| ⑤ `last_stage` 存任意字符串、库外代号原样回显 | `looks_like_stage_code`（≤12 字符、代号字符集）形状校验；不合规不回显、不写记忆；库内才写 `last_stage`；diagnostics 只留 `stage_len`/`stage_shaped` |
| ⑧ `include_engine_root` 无调用方，`config.example.toml` 却称可从 data 读 | 删参数与分支；文档按事实改写；`docs/01` 的 status/repair 出参同步去掉 `engine_root` |
| ⑩ 装载超时后晚到成功无人接手 | `wait_load_settled(timeout=120)` + `load_inflight`，驱动协程在 while 之后等一次再决定是否连接；按对象身份清 `last_error` 占位（不按状态清，避免抹掉真实掉线原因） |
| 假实现不对齐 | `_fakesdk.FakeImages.upload` 改 keyword-only 并记录位置多余参数；`_Uploader` 同形；新增 L21 自检"假实现必须真拒绝位置传参" |

## 3. 权限：我上一轮错了

- 上游 `350ac324` 存在 `plugin/sdk/shared/permissions/{catalog,declarations}.py` 与 `plugin/core/system_audit.py`，10 个权限 id；`[permissions.require."<id>"]` 由 `declarations.py` 解析（`reason` 必填，`hosts` 仅对 `network:connect` 有意义，未知 id 是 error）。
- 今天**只观测不拦截**（`REFUSES_CALLS` / `REFUSES_SYSTEM_USES` 均为 False），但"声明 vs 扫描"比对里**明确用到却没声明是 error**，面板与 `system_use` 审计也靠它。开关一翻，"未声明 = 拒绝"。
- 因此 `plugin.toml` 声明三项：`system.network:connect`（带三个 hosts）、`system.env:read`（`use_env_proxy` 读 `HTTP(S)_PROXY`）、`plugin_sdk.main_agent.messages:push`。
- **不声明** `system.fs:read/write`（只写自己的 `data/`、`cache/`，属审计豁免）与 `system.process:spawn`（Python 层无 subprocess，且 high 档会误导）。
- README 删掉"宿主当前没有这套权限词表"，改为如实说明"只观测、为审计与未来门禁"，并保留"真正兜底是 sha256 与 https 白名单"；补回"不需要管理员权限、不注册服务、不监听端口"。

## 4. 对复审四条裁决的回应

| 复审裁决 | 我们的结论 |
|---|---|
| 图片信封："你对一半" | 接受。宿主按 720p/q80→480p/q45 压成 JPEG 并把 `_image_warnings` 告知模型，不是静默丢；"比 push 更窄"的说法撤回。不改走信封的真正理由仍成立：realtime 会话与无视觉模型的文本会话看不到图 |
| `payload_too_large` 归属 | 接受为措辞问题：SDK 侧本地产生，宿主侧叫 `payload_too_big` 且只写日志 |
| 目录改名 WRITE_ERROR | 复审接受实测，降为轻；但仍补了两种可能失败（cwd 在引擎目录内、MAA 日志句柄）——`_commit` 的 `os.replace` 已包进 try 并归到 unpack |
| 权限文件不存在 | **我错**，见 §3 |

## 5. 本轮新发现（复审未列）

1. `wait_load_settled` 会留一条未消费的 future 异常 → 每次"晚到失败"刷一条 `Future exception was never retrieved`；已用 `_retire_wrapped_future` 回收，不改 await 语义与 shield 隔离。
2. `_state_line` 节流键若只按数字去重，40% 从下载段跨到校验段会被吞掉；现在键里带 `phase`。
3. `state=verified` 的 `STATE_TEXT` 是"校验通过"，直接拼百分比会说"校验通过…已经 55%"；现在有 phase 时以 phase 为句子主干。

## 6. 仍未验证

- 真机 295 MB 场景：装载 60s / 连接 15s / settle 120s 是否足够；`neko-plugin check` 未在本机跑通（CLI 不在 PATH），"声明 vs 扫描"留给 CI 与宿主侧。
- `_upload_image` 的 `timeout=10` 只在"有该形参"的宿主上生效（能力探测），老 SDK 仍用 3s。
- TLS 判据只在假 opener 上验过，未过真实中断网络；证书失败归 `NETWORK`（taxonomy 无 SAFETY 档）。
- R14b 的残留强断言仍只在 Windows 成立。

## 7. 下一轮清单

1. 入口 ID → UI 显示名（会打红 `_ACTION_RULES` 9 行，需同批改）。
2. `docs/02-test-plan.md` 补 L 组表格（L01–L21 从未登记，X01 不覆盖 L）。
3. `EngineHashMismatch` 增 `detail`，把 `resumed_from` 从日志搬进错误对象。
4. 网络类失败保留 `.part` 供跨进程续传（需同步改 P17 的"无残留"口径）。
5. 真机烟测：完整安装 + 截图 + repair 各一次，采 ①④⑨⑩⑪ 的真实耗时与残留。
