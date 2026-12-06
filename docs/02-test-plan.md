# 02 测试计划与用例清单（负责：云测 / neko-tdd）

> 状态：**计划 + 用例骨架**（未实现全部测试，按主理人要求等骨架确认后开闸）。
> 契约源已定稿：`docs/01-architecture.md`（18 条 `ErrorCode` / 7 态迁移表 / 18 条文案映射表 / 全部签名）。
> **签名以 §1.3 为准**（本轮把架构给的权威签名逐项替换进来，我原先猜的 `MaaWrapper`/`ReleaseSpec`/`EnginePaths`/6 档 `stage` 全部作废）。
> 规模：**184 条用例 / 51 条变异**（A2360 新增 **S28–S31 / C1**；此前 W26/W27/A15/S12/S13 按主理人改判补齐，A1920 复审补登记 **L 组 22 条** + 新增 **S24 / L22**）。
> 本文档的异常名、`ai_behavior`、`parts` 形状、状态迁移均已与架构对齐；剩 5 项待实测见 §7.1，改判记录见 §7.4。
> 证据分级：`[FACT]` 有源码/实测支撑并附出处；`[INFERENCE]` 由 FACT 推导；`[GUESS]` 未验证推测。
> 目标：把 MAA C API 的契约钉死，让上一版踩过的坑每一条都有**一条会变红的用例**守着。

---

## 0. 结论先行

| 项 | 结论 |
|---|---|
| 用例总数 | **184 条**（W 35 / A 20 / R 36 / **S 31** / **C 1** / P 33 / X 6 / **L 22**）—— 以 `python tests/test_x.py --list` 的末行计数为准；A2360 新增 S28–S31 / C1 |
| **当前进度** | A2360 实测：`test_contract.py` **135/135**、`test_service.py` **27/27**、`test_lifecycle.py` **22/22**，三个入口均 exit 0（合计 **184**）；`test_smoke.py` 通过。历史验牙：`_mut_a.py`(9/9) / `_mut_r.py`(4/4) / `_mut_p.py`(4/4) / `_mut_matrix.py`(**26 杀 22**，4 条等价变异) / `_mut_s.py`(**9 杀 8**，1 条等价变异)，见 §4.1（本轮未重跑变异组） |
| 变异条目 | **53 条**，每条必须至少让 1 条指定用例变红（M46–M51 是新增用例的配对变异，见 §4 注） |
| 可完全脱离真机的层 | `wrapper.py`、`adapter.py`、`runtime.py`、`service.py` 的 **逻辑**全部可测；真机只剩"fake 规格是否与真实 MAA 一致"这一件事 |
| 测试执行方式 | `python tests/test_contract.py`（135 条）+ `python tests/test_service.py`（27 条）+ `python tests/test_lifecycle.py`（22 条），零依赖、Python 3.13 标准库即可；`python tests/test_smoke.py` 是第四套冒烟入口；有 pytest 时 `python -m pytest tests` 作为第二意见（自定义 runner 用例不纳入 pytest 计数） |
| 最大的验收风险 | 不是"测试写不完"，而是"**写了但没牙**"——所以第 4 节变异清单是唯一验收标准，第 5 节的收集器一致性校验是防止"静默跳过"的硬闸 |

---

## 1. MAA C API 契约基线（已逐条对照源码核实）

来源：`https://github.com/MaaAssistantArknights/MaaAssistantArknights/blob/dev/` 下
`include/AsstCaller.h`、`src/MaaCore/AsstCaller.cpp`、`src/MaaCore/Assistant.cpp`、
`src/MaaCore/Controller/Controller.cpp`、`src/MaaCore/Controller/AdbController.cpp`。
本轮由云测独立复核（2026-11-13），与主理人给的表格一致，另有 3 处**补充与修正**见 §8。

| # | 契约 | 源码事实 | 出处 | 级别 |
|---|---|---|---|---|
| F1 | `AsstLoadResource` 必须传**父目录** | `auto res_path = os_path / "resource"_p;` 然后 `ResourceLoader::load(res_path)` | `AsstCaller.cpp: AsstLoadResource` | [FACT] |
| F2 | `AsstGetImage` 返回 **PNG** 字节 | `cv::imencode(".png", img, buf); return buf;` | `Assistant.cpp: Assistant::get_image` | [FACT] |
| F3 | 另存在返回原始 BGR 的接口 | `AsstGetImageBgr` → `get_image_bgr()` 直接拷贝像素 | `AsstCaller.h` / `Assistant.cpp` | [FACT] |
| F4 | `NullSize = (AsstSize)-1 = 2**64-1` | `static constexpr AsstSize NullSize = static_cast<AsstSize>(-1);` | `AsstCaller.cpp` 顶部 | [FACT] |
| F5 | `buff_size < data_size` 也返回 `NullSize`；`data_size==0` 返回 **0** | `if (buff_size < data_size) { return NullSize; } ... return data_size;` | `AsstCaller.cpp: AsstGetImage` | [FACT] |
| F6 | 同一个 `NullSize` 同时代表"缓冲不足 / handle 为空 / 未 init"，**不区分** | `if (!inited() \|\| handle == nullptr \|\| buff == nullptr) { return NullSize; }` | `AsstCaller.cpp: AsstGetImage` | [FACT] |
| F7 | `AsstCreateEx` 在**资源未加载**时返回 `nullptr` | `if (!inited()) { return nullptr; }`，`inited()` = `ResourceLoader.loaded()` | `AsstCaller.cpp` | [FACT] |
| F8 | `AsstAsyncConnect` 失败返回 **`InvalidId = 0`** | `if (!inited() \|\| handle == nullptr) { return InvalidId; }` | `AsstCaller.cpp` | [FACT] |
| F9 | `AsstSetConnectionExtras` 返回 **void**，JSON 解析失败**静默 return** | `void AsstSetConnectionExtras(...)`；`if (!jopt) { LogError << ...; return; }` | `AsstCaller.cpp` | [FACT] |
| F10 | `AsstDestroy(nullptr)` 直接返回（安全幂等） | `if (handle == nullptr) { return; }` | `AsstCaller.cpp` | [FACT] |
| F11 | 连接回调 `what` 取值确定 | `ConnectFailed`(why 有 8 种)、`UuidGot`、`ResolutionGot`、**`ResolutionError`**、`Connected`、`Reconnecting`、`Reconnected`、`Disconnect`、`ScreencapFailed`、`FastestWayToScreencap`、`ScreencapCost` | `AdbController.cpp: connect/screencap`、`Controller.cpp: get_image` | [FACT] |
| F12 | 当前 dev 分支的 `AdbController::connect` 里 `Connected` **最后**才发 | 顺序：`UuidGot` → `ResolutionGot`/`ResolutionError` → `Connected` | `AdbController.cpp: connect` | [FACT] |
| F13 | `AsyncCallInfo` 载荷形状 | `{"uuid","what":"Connect","async_call_id":N,"details":{"ret":bool,"cost":N}}`；`ret` 为 **bool** | `Assistant.cpp: call_proc` | [FACT] |
| F14 | `AsyncCallInfo.ret=True` 的语义比"连上"更强 | `AsyncCallItem::Type::Connect` → `ret = ctrl_connect(...)`，而 `Controller::connect` 只有 **截图成功后** 才 return true | `Assistant.cpp` + `Controller.cpp: Controller::connect` | [FACT] |
| F15 | 所有回调载荷都被自动注入顶层 `uuid` | `if (!more_detail.contains("uuid")) { more_detail["uuid"] = m_uuid; }` | `Assistant.cpp: append_callback` | [FACT] |
| F16 | `AsstBool` 是 **`uint8_t`**，不是 C `bool` | `typedef uint8_t AsstBool;` | `AsstCaller.h` | [FACT] |
| F17 | `address` 不含 `:` 时 MAA 直接判失败，**不回落 5555** | `ConnectFailed / why="Address does not contain ':' and no devices found"` | `AdbController.cpp` | [FACT] |
| F18 | `AsstLoadResource` 会**顺带**在 UserDir 为空时把它设成同一个父目录 | `if (asst::UserDir.empty()) { asst::UserDir.set(os_path); }` | `AsstCaller.cpp` | [FACT] |
| F19 | 回调类型 | `typedef void(ASST_CALL* AsstApiCallback)(AsstMsgId msg, const char* details_json, void* custom_arg);`，`AsstMsgId = int32_t` | `AsstCaller.h` | [FACT] |
| F20 | **`ResolutionError` 是真实存在的分支**：分辨率获取失败时发 `ConnectionInfo{what:"ResolutionError", why:"Get resolution failed", details:{width:0, height:0}}` | 由 `ResolutionGot` 的对象改写而来：`info["what"] = "ResolutionError"; info["why"] = "Get resolution failed";`，`details.width/height` 此时为 **0** | `src/MaaCore/Controller/AdbController.cpp :: connect` | [FACT] |
| F21 | `AsyncCallInfo` 自带 `async_call_id`，无需靠谓词猜 | `cb_info` 构造时写入 `async_call_id: call_item.id` | `Assistant.cpp :: call_proc` | [FACT] |
| F22 | `AsstStop` 签名可核，但**不打断**正在执行的 `call_proc` 项 | `AsstBool ASSTAPI AsstStop(AsstHandle)` → `handle->stop()`；只 `m_tasks_list.clear()` + `clear_cache()` | `include/AsstCaller.h` / `Assistant.cpp` | [FACT] |

### 1.1 Release 资产命名与哈希来源（实测，2026-11-13）

`GET https://api.github.com/repos/MaaAssistantArknights/MaaAssistantArknights/releases/latest` [FACT 实测]

- `tag_name = v6.22.0`，`prerelease = false`，`published_at = 2026-11-09T14:51:41Z`
- **13 个资产，全部带 `digest` 字段且形如 `sha256:<64 hex>`** ——
  也就是说**权威哈希可直接从 GitHub API 取到，不需要我们自己维护哈希文件**。
- 平台矩阵（归一化后共 13 种，无第 14 种）：

| 归一化模式 | 用途 |
|---|---|
| `MAA-{ver}-win-x64.zip` | **Windows x64 主包（本插件目标）** |
| `MAA-{ver}-win-arm64.zip` | Windows ARM64 |
| `MAA-{ver}-linux-x86_64.{tar.gz,AppImage}` | Linux x64 |
| `MAA-{ver}-linux-aarch64.{tar.gz,AppImage}` | Linux ARM64 |
| `MAA-{ver}-macos-universal.dmg` / `MAA-{ver}-macos-runtime-universal.zip` | macOS |
| `MAAComponent-{ver}-android-{arm64,x64}.tar.gz` | Android 组件（非桌面引擎） |
| `MAAComponent-DebugSymbol-{ver}-{win-x64,win-arm64,macos-universal}.zip` | 调试符号 |

**三条会影响 runtime.py 设计的实测结论**：

1. **不存在"精简包"**。当前 release（含近几个 beta）的资产名里没有 `minimal` / `lite` / `light` / `narrow`
   任何一种。[FACT 实测，range: 最近 3 个 release；更早版本未穷尽，标 GUESS]
   → 任务书里"确认精简包平台矩阵"的前提在 v6.22.0 上不成立。
   → 设计后果：`MAA-v6.22.0-win-x64.zip` 是 **294,969,951 字节（约 281 MiB）**。
   要么让用户自己装 MAA 并配 `maa_root`（推荐默认），要么接受下载 281 MiB。**不该假装有轻量包。**
2. **`digest` 只存在于 GitHub API 响应里**，release 资产列表里**没有** `.sha256` / `checksums.txt` 之类文件
   （13 个资产全部核对过）。且未认证 API 限流 60 次/小时。
   → **runtime.py 不应在运行时调 API**。正确做法：把 `sha256` 与 `size` 固定写进仓库内的 manifest
   （pin 版本 + pin 哈希），运行时只做本地校验；维护者升级版本时才去 API 复核一次。
   → R01 因此断言的是"manifest 里的 sha256 与下载内容不符必须删文件并抛 `EngineHashMismatch`"，
     而不是"运行时去问 GitHub"。
3. **降级方案**（拿不到 digest 时，按强度递减）：
   ① 仓库内 pin 哈希（首选）；
   ② 校验 `size` 严格相等 + zip 中央目录 CRC；
   ③ 只做"结构完整性"校验：解压后必须存在 `MaaCore.dll` 与 `resource/config.json`，否则判坏包。
   方案 ③ 挡不住恶意替换，必须在文案里如实说明"本次未校验完整性"。
   → 建议 R04 增加一条子断言：降级校验时必须**显式标记** `integrity="size_only"` 之类的字段，不许静默降级。

> 待核实一项（`[GUESS]`，留给 L5 烟雾）：`MAA-{ver}-win-x64.zip` 解压后是否同时包含
> `MaaCore.dll` 与 `resource/`（本插件 `AsstLoadResource` 需要父目录下的 `resource/`）。
> 若无 `resource/`，`maa_root` 语义与下载后的目录布局都要重新设计。建议在 G4/G5 里加一条
> "解压后断言 `MaaCore.dll` 与 `resource/config.json` 同时存在"的冒烟。

---

### 1.2 本轮契约变更（安全 + 架构两侧，已并入用例）

| 变更 | 内容 | 影响 |
|---|---|---|
| 新增第三个文件 | `maa/provision.py`：`KNOWN_RELEASES` + `verify_sha256()` + `safe_extract()` + `atomic_download()`，**纯标准库、无 asyncio、无宿主依赖** | 新增 **P 组 28 条**（§3.7），不用构造 `MaaRuntime` |
| **`bootstrap` 契约（主理人否掉架构方案后定稿）** | `bootstrap(*, force: bool = False) -> EngineState`——**没有 `allow_download` 参数**。`on_startup` 调用时若磁盘缺引擎：**创建后台 `asyncio.Task` 发起下载，立即返回 `DOWNLOADING`**，绝不在钩子里 await 到下载完成；`force=True` 复用已有 `download_task`（幂等，不并发起第二次）；`on_shutdown` 必须 `cancel()` **并 await** 收尾；`report_status(progress)` 由**后台任务**上报 | R12/R16 期望整体反转（见下）；新增 R18（`DOWNLOADING` 时 capture 快速失败） |
| 异常新增 `kind` 稳定判别字段 | `DownloadFailure`：`NETWORK/THROTTLED/ASSET_GONE/SIZE_MISMATCH/NO_SPACE/REJECTED_SCHEME/WRITE_ERROR/**CANCELLED**`（**8 档**）；**`UnpackFailure`：`BAD_ARCHIVE/UNSAFE_MEMBER/LIMIT_EXCEEDED/SIZE_DRIFT/NO_SPACE/WRITE_ERROR`（6 档，后两档本轮新增，见 §1.2.2）**。签名变为 `EngineDownloadFailed(url, target, kind, status=None, detail="")`、`EngineUnpackFailed(archive, target_dir, kind, member=None, detail="")` | R02/R03/R09/R17 与 S 组的"构造参数 = 诊断契约"断言按新签名写；`疑似攻击`（`UNSAFE_MEMBER`/`LIMIT_EXCEEDED`）与 `包损坏`（`BAD_ARCHIVE`）与 `环境故障`（`NO_SPACE`/`WRITE_ERROR`）**三类必须走三段不同文案**，且 **`service` 必须按 `kind` 再分档，不能只按 `code` 分档** |
| **`wrapper.get_image` 失败一律抛 `MaaCallError`，不返回 `None`**（主理人裁决） | `MaaCallError(api, status, *, detail=None)`，`status ∈ {NULL_SIZE, EMPTY, INVALID_ID, REJECTED}`；`detail` 带 `buffer_size` / `reason`（`grow_limit_reached` / `no_budget_to_grow` / `buffer_budget_exceeded` / `returned_more_than_buffer`）。**旧稿写的"返回 None + 记 last_error"作废** | W05/W06/W08/W09/W10 改成断 `status is NULL_SIZE`；W10 断 `EMPTY`；W11 断 `REJECTED`；W20 断 `detail.reason == "returned_more_than_buffer"`。理由：wrapper 一旦"返回 None + 记 last_error"就变成**有策略**，直接破分层 |
| **`EngineNotReady` 纯关键字构造**（主理人裁决） | `EngineNotReady(state=..., required=(...), progress=None)`；**位置传参必须 `TypeError`**（漏传字段要炸出来） | R16/R18 一律关键字；R16 额外断"位置传参 → `TypeError`" |
| **`DownloadFailure` 8 档 / `UnpackFailure` 6 档**（本轮定版） | `DownloadFailure` 增 `CANCELLED`（**不是失败**：state 落 `ABSENT`、文案"已暂停喵"、`priority=2`、不计失败计数、走 `_render_paused()`）；`UnpackFailure` 增 `NO_SPACE` + `WRITE_ERROR` | P25 断 `kind == "cancelled"`；R09 两变体；S04 断"取消不许出现失败字样"；R16 断"`cancelled` 时 state 落 `ABSENT` 不落 `FAILED`" |
| **文案表必须按 `kind` 二次分档**（主理人本轮裁决） | `ErrorCopy` 增加 `variants: Mapping[str, ErrorCopy]`；`ENGINE_UNPACK_FAILED` 一个 code 下至少三份文案（`BAD_ARCHIVE` / `UNSAFE_MEMBER` / `WRITE_ERROR`），且 `NO_SPACE` 与 `WRITE_ERROR` **不许合档** | **S04 新增子断言**：同一 `code` 的不同 `kind` 产出的 `parts` **必须不相等**；配对变异 **M46** |
| 家族判定改码集合 | `PROVISION_CODES`（download/hash/unpack/layout/load）、`CAPTURE_CODES`（capture×4 + adb×3）；判定写 `exc.code in PROVISION_CODES`，**没有** `EngineProvisionError` 中间基类 | 我的用例**不写** `isinstance(exc, EngineProvisionError)`；改断 `exc.code in PROVISION_CODES` |
| **provision 直接复用 `errors.py` 的异常**（主理人裁决 B） | `maa/provision.py` 顶部 `from .errors import EngineDownloadFailed, EngineHashMismatch, EngineUnpackFailed, EngineLayoutInvalid` + `DownloadFailure` / `UnpackFailure`；**不养自己的异常族**，**没有** `ProvisionError` 中间基类 | R17 改写为"AST 扫 `provision.py` 的所有 `raise`，类型必须 ⊆ 上面四个类"；`runtime` 只做边界捕获 + 状态落地，**不做异常翻译** |
| `wrapper.load()` 签名 | `load(*, dll_directory: Path \| None = None)`；Windows 必须传核心库目录，句柄**保持在实例上** | 新增 **W23–W25**（D 组）：裸名 vs 绝对路径、句柄生命周期、`WinError 193/126` 可分 |
| 自动化范围收窄 | **v1 只支持 Windows x64 自动 Bootstrap**；Linux/mac 一律 `EngineNotReady` + 手动放置（不提供跑不通的路径） | `PlatformUnsupported` 用例按"非 Win/mac/Linux"写，不要写"mac 能自动下载" |
| 下载必须带进度与协作式取消 | `on_progress(downloaded, total)` + `cancel: threading.Event`；清理只有一个 `finally` 出口，覆盖 `BaseException` | P25/P26/P28；R13 的假服务器也要走这条路径 |

#### 1.2.1 异常归属：已由主理人裁决（选 B，provision 直接复用 `errors.py`）

原先三份文档给了三个不同落点（安全 §5 代码在 `provision.py` 内、安全 §8 建议表放 `errors.py` 且继承 `EngineNotReady`、架构说无中间基类）。**现按裁决 B 定稿**：

- `maa/provision.py` **直接** `from .errors import EngineDownloadFailed, EngineHashMismatch, EngineUnpackFailed, EngineLayoutInvalid`（+ `DownloadFailure` / `UnpackFailure` 枚举），**不自建异常族**。
- 采纳理由（主理人给的三条，我认同第二条最关键）：两套词汇表就必须写翻译层，翻译层漏一条 → `service` 拿到陌生异常 → 走兜底文案 → **复现旧实现"所有问题都变成 ADB 没连上"**。少一层翻译就少一整类故障。
- `maa/errors.py` 本身零依赖（只 `enum`/`pathlib`/`typing`），所以"provision 纯标准库可脱离宿主单测"这个目标**仍然成立**，不成环。
- **`R17` 随之改写**：不测"翻译保字段"，改成一条更便宜也更硬的静态不变量——
  `ast` 扫 `provision.py` 的全部 `Raise` 节点，异常类型必须 **⊆ 上述四个类**。永久防"图省事自定义一个新异常"。
- **删除**本文档任何"runtime 负责把异常翻译成 18 条之一"的表述：`runtime` 只做**边界捕获 + 状态落地**（`state=FAILED` + `last_error`），不改异常类型。

**由此解锁的两条**（原先被这个问题卡住）：
1. `test_contract.py` 顶部 import 清单已确定（见 §5.5）。
2. "service 只允许 import `maa/errors.py`"这条硬约束**可以写成断言** → 新增 **X03**（`ast` 扫 `companion/service.py` 的 import，禁止 `maa.wrapper` / `maa.provision` / `maa.runtime`；允许 `maa.errors` 与 `maa.adapter`）。

#### 1.2.2 缺口已闭合：`UnpackFailure` 加 **`NO_SPACE` + `WRITE_ERROR`** 两档（主理人裁决）

**原状**：`DownloadFailure` 有 7 档（含 `NO_SPACE`/`WRITE_ERROR`），但 `UnpackFailure` 只有 4 档——
`BAD_ARCHIVE` / `UNSAFE_MEMBER` / `LIMIT_EXCEEDED` / `SIZE_DRIFT`。
解压阶段磁盘写满（`OSError(ENOSPC)`）或目标目录无写权限（`PermissionError`），这四档**一个都不对**：
说成 `BAD_ARCHIVE` 是撒谎（包是好的），说成 `LIMIT_EXCEEDED` 是把环境故障当攻击。
后果是本项目反复要根除的那种"假事实"——**把用户推去重下一个 295 MB 的包，而真实原因是磁盘满**。

**裁决（主理人）**：采纳 (a)，且**比我提的更细**——不合成一档，而是拆两档，因为文案不同：

| 新档 | 触发 | 文案要点 | 用户该做什么 |
|---|---|---|---|
| `UnpackFailure.NO_SPACE` | `OSError` 且 `errno == ENOSPC` | "磁盘空间不够喵（还需要约 X MB）" —— **必须带具体缺口数字** | 清盘 |
| `UnpackFailure.WRITE_ERROR` | 其它写盘失败（`PermissionError` / `EACCES` / `EROFS`） | "写不进去喵（目录可能没有写权限）" | 改权限 / 换目录 |

**为什么必须拆两档**（主理人的原话，直接引用）：两者文案不同，合档的话只能说"写文件失败"，
用户还是不知道该清盘还是改权限。→ 这条同时上升为 `service` 的分档断言（§3.4 S04）。

**落地改动**：
- `UnpackFailure` 变 **6 档**；R17 的白名单集合不变（仍是那四个异常**类**，`kind` 不是类）。
- **R09 的 `kind` 断言不再留 `TODO`**：拆成两个变体（ENOSPC → `NO_SPACE`；`PermissionError` → `WRITE_ERROR`），
  都断"可被上层接住 + 无残留 + `detail` 非空 + `kind` 精确相等"。
- `NO_SPACE` 的"约需 X MB"必须来自**真实可用空间探测**（`shutil.disk_usage`）而非猜；
  探测本身失败时退化为不带数字的文案，**不许编一个数字**（S08 的同类要求）。

---


### 1.3 签名定稿（架构权威，本轮对齐后**测试按此构造 fake**）

> 这一节是对"我猜的签名"的**逐项替换**。凡与本节冲突的写法一律以本节为准；
> 我原先猜的 `MaaWrapper` / `ReleaseSpec` / `EnginePaths` / 6 档 `stage` 字符串 **全部作废**。

**wrapper 是 C 函数 1:1 镜像**——所以 `bootstrap()` 不在 wrapper（在 runtime），
`screencap()` / `connect()` 不在 wrapper（在 adapter）。这条决定了 W 组怎么切。

| 模块 | 权威签名（只列测试会用到的） |
|---|---|
| `maa/wrapper.py` | `class MaaCoreWrapper(*, library_path, max_image_buffer_bytes, max_buffer_grow, preferred_loader=None, dll_loader: Callable[[str], Any] \| None = None)`；`platform()` / `default_library_names()` / `candidate_library_paths(root)` 是 `@staticmethod`；`load(*, dll_directory=None)`、`close()`、`version`（property）、`set_callback(handler)`、`create_instance()`（返回 0 = 失败）、`destroy_instance(h)`、`set_user_dir(p)`、`load_resource(parent_dir)`、`async_connect(h, *, adb_path, address, config)`、`async_screencap(h)`、`get_image(h, *, buffer_size=None)`、`get_image_bgr(h, *, buffer_size=None)`、`is_connected(h)`、`null_size()`、`stop_tasks(h)`。**全部同步**；`AsstHandle/AsyncCallId/AsstSize` 都是 `int` 别名 |
| `maa/wrapper.py` 私有异常 | `MaaCallError(api, status, detail=None)`，`status ∈ {NULL_SIZE, EMPTY, INVALID_ID, REJECTED}`。**不许越过 adapter** → W 组可以断它，S 组不该见到它（§2.3 矩阵已写明 adapter 负责翻译） |
| `maa/adapter.py` | `ResolutionStatus = KNOWN / FAILED / UNKNOWN`；`Resolution(status, width=None, height=None, reason="")`，`__post_init__` 断言 **KNOWN ⇒ w,h 正整数；否则 w is h is None**（**禁止默认值**）；`DeviceProfile(connected, uuid, resolution, reason="", call_id=0)`；`async connect(*, address, adb_path, config="General") -> DeviceProfile`；`async wait_resolution(*, timeout) -> Resolution`（超时返回 `UNKNOWN`，**不抛错**）；`resolution() -> Resolution`（同步快照） |
| `maa/adapter.py` 常量 | `READONLY_TASK_TYPES = frozenset({"Screencap","OperBox","Depot","Debug"})`（**4 项，不含 `Recruit`**）、`ALLOWED_DEBUG_MODES = frozenset({"ocr"})`。**定义处是 adapter**（最贴近 `AsstAppendTask` 调用点，也不与 runtime 成环）；runtime 再 import 一次做第二层 |
| `maa/runtime.py` | `async bootstrap(*, force: bool = False) -> EngineState`（只起后台任务，立即返回 `DOWNLOADING`）；`download_task`（property）、`download_progress`（property，0–100，不在下载时 `None`）、`async cancel_download()`（cancel **并 await** 收尾）、`async ensure_ready()`、`_run_provision()`（私有后台本体） |
| `maa/runtime.py` 注入 | ctor 收 `engine_root / user_dir / data_dir / cache_dir` 四个 `Path`（由 `__init__.py` 展开 `data_path("maa")` 后传入，**不传插件实例**）→ R07 可直接断言"产物全在 data_path 之下"；`ProvisionPorts(fetcher=None, extractor=None)` **构造期注入**（不是方法参数，因为后台任务拿不到方法参数） |
| `maa/provision.py` | **`ReleaseSpec`**（**只有一个**版本数据类，见架构 §7.3.1 D5：早先我按主理人口径写的 `EngineRelease` 已作废、架构已从文档删除）：`version / url / sha256 / archive_name / size_bytes / platform / library_relpath / resource_parent_relpath`；`MaaRuntime.__init__(release: ReleaseSpec | None)` **直接吃 `KNOWN_RELEASES[platform]` 的值，没有转换函数**；`KNOWN_RELEASES` 与本类型**同一文件**（常量表与类型不许分家）；`safe_extract(...) -> ExtractResult(dest, core_lib, selected, skipped, excluded, skipped_sample)`——**`core_lib` 由 provision 定位后回传，测试不再自己拼路径**；放行规则 = `resource/**` + 归档根目录下文件 + `bin/**`/`lib/**`，顺序固定 **路径校验 → 硬排除 → 放行**（§3.7 P 组按 v1.2 口径） |
| `maa/runtime.py` | **`RuntimeLayout`**（原猜名 `EnginePaths` 已废弃）：`engine_root / library_path / resource_parent / resource_dir / user_dir / data_dir / cache_dir` + `missing_pieces()` |
| `maa/runtime.py` 状态机 | 迁移表**新增两行**：`DOWNLOADING → DOWNLOADING`（进度自环）、`DOWNLOADING → ABSENT`（取消/失败清半包）。**没有 `DOWNLOADING → FAILED`**——失败也回 `ABSENT`，原因记 `last_error` |
| `companion/service.py` | `ErrorCopy(text, hint, visibility=("chat",), ai_behavior="read", priority=3, variants: Mapping[str, ErrorCopy] = {})`；`_COPY: Final[Mapping[ErrorCode, ErrorCopy]]`；**导入期不变量** `assert set(_COPY) == set(ErrorCode)`。**不建 `EngineFault`**（理由：`ErrorCode` 已是稳定契约，再造一个枚举就要写 18 行映射函数，把一条不变量变成两处） |
| `companion/knowledge.py` | `KnowledgeBase.analyze_text(text: str, *, stage: str = "", concern: str = "") -> StageAdvice`；`StageAdvice(stage, ocr_ok: bool, highlights: tuple[str,...], concern_reply: str)`。**`ocr_error` 不在返回值里**——它是 `StageOutcome.ocr_error_code: str \| None`（异常码，不是文本）；knowledge 保持"纯静态、零 I/O、零异常感知" |
| `push_message`（宿主 SDK） | **同步调用、不要 `await`**；返回 **dict**；权威判据 `result["submitted"]`，被拒时另有 `result["ok"] is False` 与稳定 `reason`（`backpressure` / `transport_error` / `transport_unavailable` / **`payload_too_large`**——最后一个由 **SDK 本地产生**，不是宿主回的自由文本，核到常量级见 `sdk/shared/core/types.py`）；内联图片 part = `{"type":"image","data":<bytes>,"mime":"image/png"}`；**`ctx.images.upload()` 的入参是 bytes、`mime` 被宿主忽略，返回 `{"type":"image","url":"http://127.0.0.1:<port>/media/<id>","mime":"image/jpeg"}`**（JPEG + url，不带 `data`；单张 b64 信封上限仅 500 KiB，比 push 更窄，所以**不走信封**）；`ctx.images.upload()` **只在 entry/timer/message/custom event 里可用，生命周期钩子里不可用** |
| `MaaRuntime.last_error` | **派生只读快照**（由状态机 + 最近一次异常算出），**没有版本号/`_error_seq`** → A11 改断"迟到 id 不在 `_pending` 里 ⇒ `stats.events_dropped_late += 1` 且 `last_error` 不变" |

**异常名对齐（我的猜测 → 权威）**：`EngineLibraryError`→`EngineLoadFailed`；
`EngineResourceLoadError`→**拆两个** `ResourceMissing` / `ResourceLoadRejected`（"路径没东西"vs"路径对但引擎说不"，**必须分开测**）；
`EngineInstanceError`→`InstanceCreateFailed`；`EngineImageUnavailable`→**拆三个** `CaptureEmpty` / `CaptureFailed` / `CaptureFormatUnexpected`；
`EngineArchiveError`→`EngineUnpackFailed` + `EngineLayoutInvalid`；
**`EngineVersionMismatch` 与 `EngineIOError` 这两个类不存在**——版本不符表现为 `EngineLoadFailed(symbol=...)` 或 `ResourceLoadRejected`，
IO 故障用 `EngineDownloadFailed(kind=WRITE_ERROR)`。18 条全集以 `01-architecture.md` §2.2 表为唯一权威（含 `PlatformUnsupported`）。

**旧 6 档 `stage` → 新码 + 状态**（文案分派时用；`stage` 字符串已从设计中移除）：

| 旧 stage | 新 `code` | 新 `EngineState` |
|---|---|---|
| `library` | `engine.load_failed` | `FAILED` |
| `resource` | `resource.missing` / `resource.load_rejected` | `FAILED` |
| `instance` | `instance.create_failed` | `FAILED` |
| `connect` | `adb.disconnected` / `adb.connect_timeout` | `LOADED`（**不是 FAILED**） |
| `no_address` | `adb.address_missing` | `LOADED` |
| `ready` | （无异常） | `READY` |

---

## 2. 测试分层策略

### 2.1 五层，以及"不依赖真机"的边界

| 层 | 名字 | 覆盖模块 | 依赖 | 是否门禁 |
|---|---|---|---|---|
| L0 | 纯函数/静态断言 | `wrapper.py` 的类型声明、`knowledge.py` 规则 | 无 | 是 |
| L1 | fake lib 契约 | `wrapper.py` 全部逻辑 | `FakeMaaCore`（纯 Python + 真 ctypes 缓冲） | 是 |
| L1.5 | **纯函数安全契约** | `provision.py`（`verify_sha256`/`safe_extract`/`atomic_download`/`KNOWN_RELEASES`） | 纯标准库 + 伪造 opener / `file://` / 本地 `http.server`；**零真网络** | 是（P 组 28 条） |
| L2 | 假回调线程 + 假网络 | `adapter.py`、`runtime.py` | `FakeMaaCore.emit()` 起真 `threading.Thread`；注入式 fetcher | 是 |
| L3 | 假宿主 SDK | `service.py`、`logic.py` | stub `push_message` 记录调用形状 | 是 |
| L4 | 沙盒真跑（官方 `user_plugin_server.py`） | 插件整体能否在宿主进程里起来 | 已核实可用（§6.4） | 是（仅 runtime 层三条路径） |
| L5 | 真机（真模拟器 + 真 MaaCore.dll） | **只验 fake 的规格与现实是否一致** | 真 ADB + 真资源 | **否**（非门禁） |

**边界定义（一句话）**：L1 之前完全不需要真机、不需要网络、不需要 MaaCore.dll；
L5 唯一的职责是校准 L1 的 fake，而不是验 `wrapper.py` 的逻辑。理由见 2.3。

### 2.2 fake 必须实现的符号表（逐个给签名）

C 原型逐字来自 `include/AsstCaller.h` [FACT]；"fake 语义"列是**照抄** `AsstCaller.cpp` 的行为，
fake 的目标是当"规格的可执行副本"，不是当"能跑就行"的桩。

| 符号 | C 原型（引用自 `AsstCaller.h`） | fake 的 Python 签名 | fake 必须复刻的行为 |
|---|---|---|---|
| `AsstSetUserDir` | `AsstBool AsstSetUserDir(const char* path)` | `set_user_dir(path: bytes) -> int` | 记录调用顺序与 path；可被设为返回 0（模拟不可写） |
| `AsstLoadResource` | `AsstBool AsstLoadResource(const char* path)` | `load_resource(path: bytes) -> int` | **断言型 fake**：路径下必须存在 `path/resource/` 才返回 1，否则 0（复刻 F1）。同时记录 `user_dir_was_empty` 以复刻 F18 |
| `AsstCreate` | `AsstHandle AsstCreate(void)` | `create() -> int` | `resource_loaded == False` 时返回 0（复刻 F7） |
| `AsstCreateEx` | `AsstHandle AsstCreateEx(AsstApiCallback cb, void* custom_arg)` | `create_ex(cb: int, custom_arg: int) -> int` | 同上；保存 `cb` 供 `emit()` 使用；`resource_loaded == False` 返回 0 |
| `AsstDestroy` | `void AsstDestroy(AsstHandle h)` | `destroy(h: int) -> None` | `h in (0, None)` 直接 return（复刻 F10）；否则把句柄标记为已死，之后任何用它的调用按 `nullptr` 处理 |
| `AsstAsyncConnect` | `AsstAsyncCallId AsstAsyncConnect(AsstHandle h, const char* adb_path, const char* address, const char* config, AsstBool block)` | `async_connect(h: int, adb: bytes, address: bytes, config: bytes, block: int) -> int` | 句柄空/未 init → 返回 0（复刻 F8）；否则返回自增 id ≥ 1，并按脚本化事件序列在**独立线程**里 `emit()` |
| `AsstSetConnectionExtras` | `void AsstSetConnectionExtras(const char* name, const char* extras)` | `set_connection_extras(name: bytes, extras: bytes) -> None` | 必须**永不抛异常**；`extras` 非法 JSON 时静默（复刻 F9），并记录被丢弃 |
| `AsstAsyncScreencap` | `AsstAsyncCallId AsstAsyncScreencap(AsstHandle h, AsstBool block)` | `async_screencap(h: int, block: int) -> int` | 句柄空 → 0；可配置为"阻塞 N 秒后返回"或"永不返回"（用于超时/取消用例） |
| `AsstGetImage` | `AsstSize AsstGetImage(AsstHandle h, void* buff, AsstSize buff_size)` | `get_image(h: int, buff, buff_size: int) -> int` | 逐行复刻 F5/F6：`h` 假 → `NULL_SIZE`；`buff is None` → `NULL_SIZE`；`buff_size < len(payload)` → `NULL_SIZE`；否则 `ctypes.memmove(buff, payload, len(payload))` 后返回 `len(payload)`；`payload == b""` → 返回 0 |
| `AsstGetNullSize` | `AsstSize AsstGetNullSize(void)` | `get_null_size() -> int` | 默认返回 `2**64-1`；可配置成别的值（用于 W05"哨兵落在成功区间"的反例）；可整体删掉该符号（用于 W13） |
| `AsstGetImageBgr` | `AsstSize AsstGetImageBgr(AsstHandle h, void* buff, AsstSize buff_size)` | `get_image_bgr(h: int, buff, buff_size: int) -> int` | 返回**裸 BGR 像素**（长度 = w*h*3，**无宽高信息**）。fake 必须让它与 `get_image` 的 PNG 字节**明显不同**，否则"只有 PNG 过魔数校验"这条对照测试测不出东西。`[FACT]` 它保留的唯一用途就是这条对照 + 本地调试 |
| `AsstGetVersion` | `const char* ASST_CALL AsstGetVersion(void)` | `get_version() -> bytes` | 返回 `b"v6.0.0"` |
| `AsstAppendTask` | `AsstTaskId AsstAppendTask(AsstHandle h, const char* type, const char* params)` | `append_task(h: int, type: bytes, params: bytes) -> int` | 句柄空 → 0；记录 `type`/`params` 供只读白名单断言 |
| `AsstStart` | `AsstBool AsstStart(AsstHandle h)` | `start(h: int) -> int` | 句柄空 → 0；正常 → 1 |
| `AsstConnected` | `AsstBool ASSTAPI AsstConnected(AsstHandle h)` | `connected(h: int) -> int` | 句柄空 → 0；否则返回脚本化值（可设 `0x80` 测 W22）。这是 `wrapper.is_connected()` 的唯一来源（架构用它做截图熔断的权威探针） |
| `AsstStop` | `AsstBool ASSTAPI AsstStop(AsstHandle h)` | `stop(h: int) -> int` | 句柄空 → 0；**可配置为"什么都不做"**——因为 `[FACT]` F22 它不打断 `call_proc` 里正在跑的项，fake 必须复刻这个"假解除"行为，否则会写出假通过的用例 |
| `AsstSetStaticOption` | `AsstBool ASSTAPI AsstSetStaticOption(AsstStaticOptionKey key, const char* value)` | `set_static_option(key: int, value: bytes) -> int` | 未知 key → 0（复刻源码 `default: return false`）；用于 CPU/GPU OCR 选项，测试只需断言"未知 key 不被当成功" |

fake 的**载体**（关键实现细节，决定"能不能真的测出 `c_byte` 那个 bug"）：

```python
class _FakeFunc:
    """模拟 CDLL 里的函数对象：可写 argtypes/restype，调用透传到 Python 实现。

    wrapper 会执行 lib.AsstGetImage.restype = ctypes.c_uint64，所以 fake 的函数
    必须允许属性写入（ctypes 的 CFUNCTYPE 实例不允许），同时把写入的类型记下来
    供 W14 的"声明对照"用例断言。
    """
    def __init__(self, impl):
        self._impl = impl
        self.argtypes = None
        self.restype = None
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self._impl(*args)
```

`buff` 参数**不能**被 fake 吞掉：`wrapper` 传进来的必须是真的
`(ctypes.c_ubyte * n)()` 数组，fake 用 `ctypes.memmove(buff, payload, len(payload))`
把字节写进去。这样 `bytes(buf[:got])` 这一步就是**真实**的读回路径 ——
若 `wrapper` 写成 `c_byte`，`bytes()` 会在 ≥0x80 的字节上抛 `ValueError`，
W04 就会红。[FACT] 这不需要 C 编译器，也不需要真 `MaaCore.dll`。

### 2.3 为什么 `wrapper.py` 可以完全用 fake lib 测

1. **职责单一**：`wrapper.py` 只做两件事——(a) 把 Python 值按 `AsstCaller.h` 的类型编解码，
   (b) 把 C 侧的哨兵值翻译成明确的 Python 语义（成功/缓冲不足/未初始化）。
   两件事都**不涉及**设备、网络、时序，故不含必须真机的成分。
2. **规格可复刻**：§1 的 F1–F19 都是逐行的源码事实，fake 可以做成"规格的可执行副本"。
   假库里 `buff_size < len(payload) → NULL_SIZE` 这一行，和 C 源里那一行是同一个意思。
3. **真机测不到最危险的分支**：缓冲不足、`NULL_SIZE` 被当成成功、句柄失效、库越界返回——
   这些在真机上要么极难触发，要么触发即静默出错。**只有 fake 能强制走到这些分支。**
   "真机跑通"对这几条路径的证明力约等于 0。
4. **契约漂移有独立守卫**：单靠 fake 有"两边一起改错就都绿"的风险，所以另设 W14
   （argtypes/restype 声明对照）与 W12（`AsstGetNullSize` 与本地常量一致）两条用例，
   再加 L5 真机烟雾做最终校准。

**L5 的边界（明确不做什么）**：真机只跑三条——
① 真实 `AsstLoadResource(父目录)` 返回 1；② 真实 `AsstGetImage` 返回的首 8 字节等于 PNG 签名；
③ 真实 `AsstGetNullSize() == 2**64-1`。三条都通过，即认为 fake 的规格可信，之后不再为逻辑回归跑真机。

---

## 3. 用例清单

约定：函数名 = `test_<编号小写>_<slug>`，编号与函数名的对应关系**由收集器自动校验**（§5.3），
文档表格与代码登记表也由 X01 交叉校验，因此三者不可能漂移。

### 3.1 W 组：`tests/test_contract.py` — wrapper 的 C API 契约（fake lib，无真机）

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| W01 | wrapper | `FakeMaaCore`，`resource/` 在 `root/resource` | `load_resource()` 收到的 bytes 解码后 `== str(root)`，且 `root/"resource"` 是目录；返回值不抛 | 上一版传 `resource` 本体，MAA 拼出 `resource/resource`，加载必失败（F1） |
| W02 | wrapper | `resource_dir = root/"resource"` | **wrapper 是 1:1 镜像，不许静默改写入参**：传进去什么、C 就收到什么，**不得自己拼/剥 `resource`**（`resource/resource` 的根因是调用方传错，不是 wrapper 该替它修）。"调用方必须给父目录"由 `RuntimeLayout.resource_parent` 保证 → 归 R15 | 上一版传 `resource` 本体，MAA 再拼一次 → 加载必失败（F1）。**分层修正**：原写法让 wrapper 抛 `ResourceMissing`，与 §2.3 矩阵（wrapper 不感知）冲突，已按矩阵改 |
| W03 | wrapper | fake `payload = bytes(range(256))*4` | 返回值 `== payload`（逐字节相等，含长度） | 曾把 PNG 当 RGB 二次编码，图全坏（F2） |
| W04 | wrapper | fake `payload` 为真 PNG 头 `b"\x89PNG\r\n\x1a\n" + IHDR...` | 不抛 `ValueError`；返回字节含 `0x89`、`0x50...`；`bytes` 里不存在负值 | 曾用 `c_byte`，`bytes([-119,...])` 直接 `ValueError` |
| W05 | wrapper | `null_size = 12345`，`buff_size` 默认 1 MiB，fake 返回 12345 | 抛 `MaaCallError(status=NULL_SIZE)`，`detail` 含 `buffer_size`；**绝不**返回 12345 个零字节 | 哨兵落在 `(0, buffer_size]` 时被当成功，交付一坨零字节（F4/F6） |
| W06 | wrapper | fake `payload` 长 200，显式 `buffer_size=100`，`max_buffer_grow=0`（不许再增长） | 抛 `MaaCallError(status=NULL_SIZE)`，且 `detail.reason ∈ {grow_limit_reached, no_budget_to_grow, buffer_budget_exceeded}`——**必须能分出「缓冲不足可重试」而不是「实例/句柄坏了」** | 曾把 `buff_size < data_size` 的 `NULL_SIZE` 当成功（F5）；也曾在文案里说成「实例失效」 |
| W07 | wrapper | 依次：第 1 次不足（payload 长 > buff）、第 2 次够 | 最终拿到完整 payload；fake `get_image` 调用 2 次，第 2 次 `buff_size > 第 1 次` | MAA 不返回"需要多大"，只能倍增；曾完全不重试 |
| W08 | wrapper | fake 永远返回 `NULL_SIZE` | 抛 `MaaCallError(NULL_SIZE)`；`AsstGetImage` 调用次数 **== `1 + max_buffer_grow`**（默认 grow=2 → 3 次，不多不少） | 无上限重试 → 内存与时间双爆。**名变更**：旧稿的 `IMAGE_RETRY_MAX` 常量已不存在，现在是构造参数 `max_buffer_grow` |
| W09 | wrapper | 每次返回 `NULL_SIZE`，payload 比 `max_image_buffer_bytes` 还大 | 抛 `MaaCallError(NULL_SIZE)` 且 `detail.reason` 可分类；记录到的**最大** `buff_size <= max_image_buffer_bytes`，不再继续翻倍 | 一个谎报分辨率的端点能把进程 OOM |
| W10 | wrapper | fake `payload = b""` → 返回 0 | 抛 `MaaCallError(status=EMPTY)`（`detail` 含 `buffer_size`）；**不得**当「成功但 0 字节」 | `data_size==0 返回 0` 被当成「成功但 0 字节」（F5） |
| W11 | wrapper | `create_instance()` 后 fake `AsstCreateEx` 返回 0，随后调 `get_image` | 抛 `MaaCallError(status=REJECTED)`（**wrapper 私有异常，只在 W 组可见**，adapter 负责翻译、S 组不该见到）；**文案里不出现「缓冲区」**；fake `get_image` **调用计数为 0**（不发 C 调用） | `NULL_SIZE` 三义混用，把「句柄空」报成「缓冲不足」，用户去改分辨率（F6） |
| W12 | wrapper | fake `get_null_size()` 返回 `2**64-1` | `wrapper` 用的哨兵常量 `== 2**64-1` 且 `== fake.get_null_size()`；`NULL_SIZE != -1` 也要断言 | 曾拿 `-1` 去比较 `c_uint64` 的返回值，永不相等 |
| W13 | wrapper | fake **不提供** `AsstGetNullSize` 属性 | 不抛 `AttributeError`；回退到本地常量 `2**64-1`，W05 语义仍成立 | 老版本 MaaCore 无此符号会让整个引擎不可用 |
| W14 | wrapper | fake 记录 `argtypes/restype` 写入 | `AsstGetImage.restype is ctypes.c_uint64`；`argtypes == (c_void_p, c_void_p, c_uint64)`；`AsstAsyncConnect` 的 block 参数用 `c_ubyte`（`AsstBool=uint8_t`，F16）；`AsstBool` 系列 restype 不是 `c_int` | 类型写错 → 64 位返回值被截断成 32 位；哨兵判定全错 |
| W15 | wrapper | `load()` + `create_instance()` 路径下 fake `AsstCreateEx` 返回 0 | wrapper **不隐藏**失败：返回裸 `0`/`None`（或抛 `MaaCallError`/`InstanceCreateFailed`），且**不误调 `destroy_instance`**。"文案指向 resource 未加载"那一半归 runtime（R 组） | 空句柄真实根因是资源没加载，旧文案把人推去重装宿主（F7）。**分层修正**：§2.3 明确 wrapper 返回裸句柄、runtime 抛 `InstanceCreateFailed` |
| W16 | wrapper | `async_connect` 返回 0 | 视为"调用被拒"；不进入等待；文案含 adb 路径与 address | `InvalidId=0` 被当成合法 call id（F8） |
| W17 | wrapper | `set_connection_extras(name, b"{not json")` | 不抛异常；不被当作成功信号；记录一条 debug 日志（或可观测字段） | C 侧 void + 静默 return，装成功后用户以为配置生效（F9） |
| W18 | wrapper | `destroy(0)`、`destroy(None)` 各调一次 | 都不抛；内部状态一致 | 退出路径上抛错会让 `on_shutdown` 卡死 |
| W19 | wrapper | fake `payload` 长度**正好等于** `buff_size` | 判定为**成功**并返回全部字节 | 写成 `got >= buff_size` 即 off-by-one，塞满时误报失败 |
| W20 | wrapper | fake 返回 `buff_size + 1`（库违规越界） | 抛 `MaaCallError(NULL_SIZE)` 且 `detail.reason == "returned_more_than_buffer"`；**不得**把整个 buf 读出来当图像 | 自定义/未来版本库越界 → 读到未初始化内存并当图像交付 |
| W22 | wrapper | fake 的 `AsstStart`/`AsstConnected` 返回 `0x80`、`0xFF`（`AsstBool` 是 `uint8_t`，F16） | 不得抛 `ValueError`；按"非 0 即真"映射（或按声明拒绝，但必须抛**自己的** `MaaCallError` 而非 `ValueError`）；`argtypes` 用 `c_ubyte` 而非 `c_bool` | `c_bool` 读 `uint8_t` 的 0x80 会 `ValueError`；`c_byte` 会读成负数 → 布尔判断反转 |
| W23 | wrapper | 用一个**系统自带**的 `kernel32.dll` 代替 MaaCore 做机制级回归（不绑 MAA 符号） | 裸名 `CDLL("MaaCore.dll")` 必须**失败**、绝对路径必须**成功**；固化为回归测试 | CPython 3.8+ 的 `LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR` 行为（安全 §3.7 D4）：裸名加载不搜 DLL 所在目录，靠"凑巧 PATH 里有"是定时炸弹 |
| W24 | wrapper | 给一个**可 dlopen 但不含 MAA 符号**的库 | 成功路径：`close()` 之前 `_dll_dir_handle` 非空、之后为空；失败路径（缺符号）**句柄也必须被释放**（不泄漏）；`close()` 幂等。缺符号的错误类型**两条路都接受**：wrapper 抛裸 `AttributeError`（附符号名）或 runtime 包成 `EngineLoadFailed(symbol=...)` | 把 `add_dll_directory` 写成 `with` 块 → 句柄提前释放，后续延迟加载失败（安全 D5） |
| W25 | wrapper | ①库里真的没有该文件；②（需样本）32 位 DLL 放 64 位进程；③（需样本）把同目录 opencv/onnx 改名 | ① **必须有可诊断的错误**：裸 `OSError`（含 `winerror`/路径）或 runtime 包装的 `EngineLoadFailed(oserror≠None, symbol=None)` 两者皆可，但**不许吞**；② → `WinError 193`；③ → `WinError 126`，且文案能区分"缺同目录依赖"与"缺系统运行库" | ②③ 需要真实样本，标 **L5 非门禁**；① 必须离线可测 |
| W26 | adapter（第一层白名单） | 表驱动写任务类型：`Fight`、`Infrast`、**`Recruit`**、`Mall`、`Award`、`Roguelike`、`Copilot`；每次 `await adapter.append_readonly_task(type)` | 全部抛 `TaskNotAllowed(task_type=..., allowlist=READONLY_TASK_TYPES)`；**且 fake lib 的调用计数器为 0**（`AsstAppendTask`/`AsstStart` 都必须是 0）——**"在调用任何 ctypes 之前就被拒"比"抛了异常"重要得多**（防"先点进去再拒绝"）；`READONLY_TASK_TYPES` == **`{Screencap, OperBox, Depot, Debug}`（4 项）** | **这是全项目唯一一处"错了会越过安全边界"的地方**。⚠️ **`Recruit` 归属有冲突**：架构 §3.3 的常量含它，adapter 与主理人指令按"旧实现注释逐字写着严禁 Recruit、参数可触发游戏内确认动作"把它排除 → 我按**拒绝**断（拒绝是唯一安全默认），冲突见 §7.4 |
| W27 | adapter（第一层白名单） | `Debug` 任务的两个变体：①`mode="ocr"`；②`mode="screenshot"` / 缺省 / `mode=""` | ① 放行（进到 fake lib，计数器 ≥1）；② 抛 `TaskNotAllowed`；`ALLOWED_DEBUG_MODES == frozenset({"ocr"})` | `Debug` 是唯一一个"名字听着只读、参数能改行为"的任务类型；放行任意 mode 等于开了个后门 |
| W28 | wrapper | 建实例后对 `AsstInstanceOptionKey` 的三项逐一 `set_instance_option`；再喂 `key=0`、C 返回 0、以及**缺符号**的老库 | ① 枚举值与 C 头文件一致 `INVALID=0 / TOUCH_MODE=1 / DEPLOYMENT_WITH_PAUSE=2 / ADB_LITE_ENABLED=3 / KILL_ADB_ON_EXIT=4`；② 绑定签名 `(c_void_p, c_int32, c_char_p)`、`restype == c_ubyte`（value 是**字符串**，不是 bool）；③ 句柄 0 **不发 C 调用**、返回 `False`；④ C 返回 0 只降级为 `False`；缺符号也返回 `False`（绝不 `AttributeError` 打挂装载） | 官方 WPF GUI 建实例后立刻设 `TouchMode` / `AdbLiteEnabled` / `DeploymentWithPause`；一项都不设 = 把这三个开关交给 MaaCore 内部默认值，表现是"截图慢/触摸怪"这种没人能归因的症状 |
| W29 | wrapper | 12 MiB 的 PNG + `get_image_plan` 三种取值（`auto` / `grow=2` 对照 / `null`） | ① 默认配置（1 MiB 起步、64 MiB 上限、`DEFAULT_MAX_BUFFER_GROW >= 6`）下**能取到**，倍增梯度 `1→2→4→8→16 MiB`；② 对照：`max_buffer_grow=2` 在同一张图上必须失败在 `grow_limit_reached`；③ 天花板：`null` 永远装不下时停在 **64 MiB**，`grow=20` 走 `no_budget_to_grow`（字节上限先撞）、默认 `grow=6` 走 `grow_limit_reached`（次数上限先撞），两者都**不得**分配超过 64 MiB | 旧默认 `max_buffer_grow=2` 只能 1→2→4 MiB，于是"64 MiB 预算还剩 60 MiB"却先撞次数上限报 `grow_limit_reached` —— 用户看到"截图失败"，排查方向被引去 ADB |

**注**：W30–W36 属 **runtime 的连接契约**（不是 wrapper 的 C API 契约），编号沿用 W 组
是为了与 W28（实例选项）相邻 —— 它们锁的是同一条官方顺序 `Create → SetInstanceOption →
SetConnectionExtras → Connect`。

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| W30 | runtime（连接） | `bootstrap()` 到 `LOADED`；`connect(config=...)` | ① `config` 原样透传（`fake.connect_configs == ["MuMuEmulator12"]`）；② 边界：**不传** `config` 且端口是 MuMu 默认的 16384 → 仍是 `"General"`（专防"按端口猜模拟器"）；③ 错误输入：空地址 → `AdbAddressMissing` 且 `AsstAsyncConnect` 计数**不变**（校验先于透传） | 写死 `General` → MuMu12 这类必须走 extras 的模拟器"能连但截图慢/不稳"；反过来按端口猜更糟：猜错静默走错路径，表现成"偶发截图失败" |
| W31 | runtime（连接） | 同 W30；`extras={"path": ...}`；再喂 `{}` / `None` / 让 `AsstSetConnectionExtras` 抛错 | ① C 收到 `(config_name, JSON)` 且 JSON 可 round-trip；`AsstSetConnectionExtras` 的 `call_log` 下标 **小于** `AsstAsyncConnect`；② 边界：空 extras **不下发**（`{}` 与 `None` 都算"没配"）；③ 错误输入：设置 extras 抛错**不许阻断连接**（C 侧本就是 void + 静默 return） | 顺序反了 = MuMu12 连上了但截图很怪；C 侧是 void + 静默 return，我们这边再抛错就等于把"体验项"升级成"连接失败" |
| W32 | runtime（连接） | 同 W30；反复 `connect` 同参 / 换 address / 换 extras 键序 / 先失败一次再重试 | ① 同参重连 → `AsstAsyncConnect` 计数**不变**、profile 逐字段相等、`adapter.resolution()` 仍是 1920×1080（证明 `_reset_session` 没跑）；② 边界：extras 只是**键序**不同 → 仍算同参（指纹按 key 归一）；③ 换 address → 计数 +1（真重连）；④ 错误输入：失败过一次之后同参也必须真重连（`_drop_session` 已清缓存） | `adapter.connect()` 第一件事是 `_reset_session()`：每点一次重连就把一个**已经拿到分辨率**的好会话拆掉重建，网络慢一点就是"本来好的，点了重连反而没分辨率了"；反之失败后若走短路，会把"掉线"报成"已连接" |
| W33 | runtime（连接） | 同 W30；`connect_forced()` vs `connect()` 同参对照 | ① `connect_forced()` → `AsstAsyncConnect` 计数 +1（真重连），profile 与首次相等；② 边界（对照）：紧接着普通 `connect()` 同参 → 计数**不变**（证明差别就在 `force`）；③ 错误输入：`force=True` + 空地址 → 仍抛 `AdbAddressMissing`、不发 C 调用、状态不动（**force 只跳过复用，不放松任何校验**） | "假活"设备（`READY` 但截图一直超时、且没有 `Disconnect` 事件）会被幂等短路折成"什么都没发生"，用户只会认为重连按钮坏了 |
| W34 | runtime（连接） | 同 W30；两个协程 `gather` 同参 `connect`；先跑一次空地址（失败）再并发 | ① 两个并发 connect 只发 **1 次** `AsstAsyncConnect`（互斥锁 + 幂等短路）；② 两个 profile 相等且 `connected=True`；③ `adapter.resolution()` 仍是 1920×1080（没有被任何一次 `_reset_session` 冲掉）；④ 错误输入：先失败一次不卡死连接锁，随后的并发对仍只发 1 次 | 两个 Connect 并发时，后一个会把前一个**正在等**的分辨率事件清空，然后两个一起超时（状态被冲掉） |
| W35 | runtime（实例选项） | 同 W30；`bootstrap()` 后观察 `AsstSetInstanceOption` 的**次数/键值/下标**；再喂"C 全返回 0" | ① 恰好 3 次，键值集合 `{(TOUCH_MODE,'minitouch'), (ADB_LITE_ENABLED,'1'), (DEPLOYMENT_WITH_PAUSE,'0')}`，value 都是 `str`；② 3 次的下标都 **小于** `AsstAsyncConnect`；③ 错误输入：C 全返回 0 → **不阻断装载**（仍 `LOADED`），`rejected` 如实记三项、`applied` 为空 | 官方顺序是 `Create → SetInstanceOption → Connect`；`TouchMode` 是连接/截图时才被 controller 读走的，**连完再设 = 这一会话白设** |
| W36 | runtime（连接） | 同 W30；`extras={"path": ...}`；把 `AsstSetConnectionExtras` 换成**显式抛错**的替身；再喂"没配 extras"与"换 address 不传 extras" | ① 成功态 `status_snapshot()['connection_extras']` **精确等于** `{"keys": ["path"], "dispatched": True, "error": None}`，且 `keys` 是 `list`、状态 `READY`；② 边界：不传 extras → 该键是 `None`（**不是** `{}`、也不是 `{"keys": [], ...}`），`AsstSetConnectionExtras` 0 次；③ 错误输入：Python 侧抛错 → `dispatched is False`、`error` 含**异常类名**、**连接仍成功到 `READY`**，日志是 **warning**（含 "extras" / "NOT dispatched"）且**没有 error**；④ 不泄露值：`json.dumps(快照)` 不含 `D:/` / `MuMuPlayer` / `WindowsPath`（只记键名；反证：C 收到的 JSON 里确实有那个路径）；⑤ 重置语义：**真连**才重置（换 address 且不传 extras → 回 `None`），**幂等短路不重置**（同参重连 → 保持上一次的值） | C 侧 `AsstSetConnectionExtras` 返回 `void`、JSON 解析失败也只是静默 return —— "配了 extras 却没生效"永远不会被告知；上一版连 Python 侧的失败也用 `suppress(Exception)` 一起吞掉，于是用户填了 MuMu12 安装目录而 extras 根本没发出去，状态页一片正常，只能靠"截图有点慢"去猜 |


### 3.2 A 组：`tests/test_contract.py` — adapter 的回调 → asyncio 契约

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| A01 | adapter | fake 在**独立 `threading.Thread`** 里调回调，主线程跑 `asyncio.run` | 事件被主协程收到；`len(events) == 1`；无 `RuntimeError: no running event loop` | 回调在 C 线程，任何"绑定某个 loop"的写法都会失效 |
| A02 | adapter | 协程已在等待，事件 150ms 后到达 | 从事件到达到协程恢复 < 200ms；期间不依赖定长 `sleep` 轮询（断言 fake 的 `get_nowait` 未被高频调用，或用 `loop.call_soon_threadsafe` 计数 ≥1） | 用 `sleep(0.05)` 轮询 → 延迟与 CPU 双输 |
| A03 | adapter | 事件序：`Connected` 先到，`ResolutionGot(1920x1080)` + `UuidGot` 200ms 后到 | 终态由 `AsyncCallInfo(Connect).ret=True` 决定（**不是**由 `Connected` 决定）；`profile.resolution.status is ResolutionStatus.KNOWN` 且 `(width, height) == (1920, 1080)`；**绝不等于默认 1280x720**；`uuid` 非空 | 曾收到 `Connected` 就 return，分辨率永远停在默认 1280x720 |
| A04 | adapter | 事件序完全颠倒：`ResolutionGot` → `UuidGot` → `Connected` → `AsyncCallInfo` | 与 A03 结论**逐字段相等**（含 `resolution.status`）；实现不依赖任何到达顺序 | 顺序假设写死在条件里，换 MAA 版本静默错 |
| A05 | adapter | 只发 `ResolutionError`（width=0, height=0），无 `ResolutionGot` | `profile.resolution.status is ResolutionStatus.FAILED`；**`width is None` 且 `height is None`（不是 0）**；`reason` 非空；**`Resolution(KNOWN, None, None)` 构造必须 `AssertionError`**（`__post_init__` 不变量：禁默认值）；后续缓冲尺寸回退默认且 > 0；状态页不得显示"已获取" | F20：`ResolutionError` 是真实分支，旧代码只判 `ResolutionGot`，会带着 1280x720 一路跑并谎报已获取 |
| A06 | adapter | 只发 `AsyncCallInfo{what:"Connect", async_call_id:N, details:{ret:true, cost:12}}`（**两个分辨率事件都不发**） | `connected is True` 且**立即**结束等待（耗时 ≪ timeout）；`resolution.status is ResolutionStatus.UNKNOWN` 且 `width/height is None`（`ret=True` **不能**推出分辨率已回填，`get_scale_size()` 无 C API 暴露）；`uuid` 可能为空 | 把 `ret=True` 当"全都齐了" → 用默认尺寸建缓冲；或反之完全不认它而空等到超时 |
| A07 | adapter | `AsyncCallInfo{what:"Connect", details:{ret:false}}` + `ConnectFailed{why:"..."}` | 立即失败；`AdbDisconnected.why` 为 MAA 原文；文案含真实 address | 把失败当"还没收到"继续等 |
| A08 | adapter | `ConnectionInfo{what:"ConnectFailed", why:"Address does not contain ':' and no devices found"}` | 文案含**why 原文**与真实 address；不含"5555" | 用户看到的必须是 MAA 的原话（F17） |
| A09 | adapter | `address=""` | 抛 `AdbAddressMissing`（**在任何 ctypes 调用之前**）；文案指向 `adb_address`；不含任何端口号；fake 的 `async_connect` **未被调用** | 曾虚构 5555 报给用户（F17） |
| A10 | adapter | fake `async_screencap` 阻塞在 `threading.Event` 上，用例 cancel 协程 | cancel 后：无 pending task；释放 Event 后工作线程 2s 内结束；`threading.active_count()` 回落基线；`_CallSlot` 已标记 ABANDONED | 超时后 `to_thread` 线程仍在跑 → 每超时一次永久吃一个 worker |
| A11 | adapter | 调用 A 超时（`CaptureTimeout` 已记入 `last_error`），随后到达 `async_call_id == A` 的迟到失败，再发起调用 B | 迟到 id 不在 `_pending` 里 → **`stats.events_dropped_late += 1`**；`last_error` 仍是 `CaptureTimeout`（派生只读快照，无版本号、无 `_error_seq`）；B 只收到自己 id 的事件 | 共享字段 + 版本号比对；迟到的孤儿线程把用户看到的原因改写成"缓冲不足" |
| A12 | adapter | `connect→cancel→connect→cancel→connect` 三轮 | 每轮 `_CallSlot` 独立；回调对象是同一实例（模块级 keepalive 名单，**永不注销**）；无 `never retrieved` 告警 | 每轮泄漏一个回调强引用；或 CFUNCTYPE 被 GC → UAF |
| A13 | adapter | 回调载荷为 `b"\xff\xfe"`、`b"{not json"`、`None` | 均不抛穿到 C 线程；事件被丢弃并计数 | C 线程里抛异常 = 未定义行为/进程崩 |
| A14 | adapter | 调用 A 已结束，随后到达 `async_call_id == A` 的迟到事件，再发起调用 B | 迟到事件被**按 id 丢弃**（F21）；B 只收到自己 id 的事件；B 的结果不来自 A | 盲扫队列 + 谓词猜 → "第二次同步"拿到第一轮结果并写进缓存 |
| A15 | adapter | fake `AsstGetImage` 返回非 PNG 字节（`b"\x00" * 64`，且与 BGR 裸像素**等长**以排除"长度凑巧"） | 抛 `CaptureFormatUnexpected(magic=<首 8 字节>, length=64)`；**原始字节确实落盘**（文件存在、字节逐一相等、长度 64）；落盘路径出现在文案里；**不得尝试二次编码兜底**（断言没有第二次 `imencode`/`PIL`/`cv2` 调用，且上行的是原始字节的落盘路径而不是"修好的 PNG"） | 旧 `maa_adapter.py` 的 docstring 就记着"PNG/RGB 二次编码"这个坑。二次编码会把"库版本不对"变成一个能正常显示的错图，**问题被吃掉且再无复现证据** |
| A16 | adapter | 挂起的 `capture()`（不发 `AsyncCallInfo(Screencap)`），注入 `Disconnect`；再让挂起的 **Connect** 也吃一次 `Disconnect`；最后注入**不带 why** 的 `Disconnect` | ① 挂起的 `capture()` **立刻**失败：耗时 `< 0.5s`（`capture_timeout=5s`，差一个数量级）；② 异常是 `CaptureFailed`（与 `ret=False` 同一条分支，不新增语义）；③ `AsstGetImage` **零调用**；④ 挂起的 Connect → `AdbDisconnected` 且 `why` 是事件原文；⑤ 缺 why 时 `link_reason` 给中性默认值（含 "disconnect"），**不编造**具体原因 | 没有这条路径时掉线后一次截图要等满 8s 才报"截图卡住了"：宿主 entry 预算几秒必被打穿，而且报的原因（缓冲/超时）把排查引向完全错误的方向 |
| A17 | adapter | 先注入 `Connected`，再对**挂起**的截图注入 `ScreencapFailed`；再注入一次**无挂起调用**的 `ScreencapFailed`；最后再截一次 | ① 挂起的那次 → `CaptureFailed`；② `link_state` 仍是 `CONNECTED`；③ 无挂起时收到该事件不抛、不改状态、`pending_calls` 仍是 0；④ 随后一次截图**必须成功**（单次失败不许毒化会话） | 把 `ScreencapFailed` 当断线：一次偶发截图失败就把设备判死、要求用户重连（而下一次截图本来就会成功） |
| A18 | adapter | 先 `Connected`，挂一个截图，再注入 `Reconnecting`，最后 `Reconnected` | ① `link_state == RECONNECTING`、`link_reason` 为事件原文；② `AsstAsyncConnect` 计数 **0**（**不得**补发 Connect）；③ 挂起的截图**不被误杀**（`pending_calls` 仍 1）；④ `Reconnected` → 回 `CONNECTED` 且 `link_reason` 清空 | `LinkState` 的表格写死了"`RECONNECTING` 时不要重发 Connect"：再发一个会和 MAA 自己抢同一个 handle（后一个 `_reset_session` 把前一个正在等的结果清掉） |
| A19 | adapter | `connect_timeout=0.2`；发 Connect 后**只**注入 `ConnectionInfo{what:"Connected"}`（把 `_link` 推到 CONNECTED），**不注入** `AsyncCallInfo(Connect)`；fake 的 `AsstConnected` 为真 | ①不抛；②`profile.connected is True`；③`profile.reason` 含 `AsyncCallInfo(Connect)` + `timed out`（**子串**，不是整句相等：诊断面自由文本改措辞不该让用例红）；④`profile.resolution.status is UNKNOWN`（**允许**：回执都丢了，不许伪造 1920×1080）；⑤`adapter.last_error is None`（超时那刻 `_fault()` 的记账必须清掉，否则出现 `state=ready` + `adb_connect_timeout` 的矛盾快照）；⑥runtime `state is READY` | 回执丢了就把"其实已经连上"报成失败，用户会去反复重启模拟器；而两个判据（`link_state is CONNECTED` **且** `AsstConnected`）只认一个，就会往反方向错（见 A20） |
| A20 | adapter | 同 A19，但**一条事件都不发**（无 `Connected`、无 `AsyncCallInfo`）；fake 的 `AsstConnected` 恒真 | ①仍抛 `AdbConnectTimeout`；②runtime `state is not READY` | **只信探针的假阳性**：`AsstConnected` 是同步状态，无法区分"这次刚连上"与"controller 早就在、这次 Connect 其实失败"。端口填错时 `AsstAsyncConnect` 立刻失败、探针仍真 → 旧写法报"连上了"，然后第一张截图超时，用户拿到"截图卡住"而不是"地址填错了"。这条就是 L06 / L08 的假阳性形状 |


### 3.3 R 组：`tests/test_contract.py` — runtime 的引擎供给契约

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| R01 | runtime | 注入 fetcher 返回内容与 manifest 里 sha256 不符 | 抛 `EngineHashMismatch`；**磁盘上该文件已被删除**；未调用 `AsstLoadResource` | 坏包被当可用 → 之后每次加载都失败，且看不出原因 |
| R02 | runtime | fetcher 抛“连接中断”且已写入一半 | 抛 `EngineDownloadFailed(url, target, kind=DownloadFailure.NETWORK)`；半包文件不留在最终路径；**失败后 state 回 `ABSENT`（不是 `FAILED`）**，原因记 `last_error`；未调用 `AsstLoadResource` | 半包被当完整包，加载失败却在报“资源缺失” |
| R03 | runtime | 构造含 `../../evil.dll` 与绝对路径成员的 zip | 抛 `EngineUnpackFailed(archive, target_dir, kind=UnpackFailure.UNSAFE_MEMBER, member=...)`；断言目标路径 resolve 后仍在解压根内；`evil.dll` 在解压根外**不存在** | zip slip：攻击者构造的引擎包能写到插件目录外 |
| R04 | runtime | manifest 要求 `maa>=6.0`，实际 `v5.2` | 抛 `EngineLoadFailed(symbol=<缺失符号名>)` 或 `ResourceLoadRejected`；`symbol` 字段非空（供文案分档）；不进入 `LOADED` | 版本不匹配时符号缺失，报错变成"加载 DLL 失败" |
| R05 | runtime | 两个协程 `asyncio.gather(bootstrap(), bootstrap())` | fetcher 只被调用 **1 次**；两个结果相同（同一对象或等值）；无第二次解压。**幂等键是 `self._download_task` 单句柄 + `task.done()` 判断，不是 marker 文件**（`.maa-provision.json` 是"下次启动跳过下载"的安装产物标记，不是并发锁——这条也要断） | 并发 bootstrap 各下一份，互相覆盖半成品 |
| R06 | runtime | 第一次 bootstrap 失败；第二次成功 | 第二次不因上一次失败而直接返回失败（失败态不粘住） | 一次网络抖动之后永久不可用，用户只能重装插件 |
| R07 | runtime | 插件实例的 `data_path` 指向临时目录 | 所有产物（下载、解压、缓存）都在 `data_path("maa")` 之下；`plugin_dir` 下**没有新增文件** | 写进只读安装目录 → 权限错误或污染包 |
| R08 | runtime | 5MB 假流，fetcher 记录每次 `read(n)` | 每次读取 `n <= 1MB`（流式校验/写盘），峰值内存不随文件线性增长 | 全量 `read()` 进内存 → 大引擎包直接把宿主内存拉满 |
| R09 | runtime | **两个变体**：①解压时注入 `OSError(ENOSPC)`；②注入 `PermissionError`（目标目录无写权限） | ① 抛 `EngineUnpackFailed(...kind=UnpackFailure.NO_SPACE)`，且 `detail` 含**真实探测到的缺口 MB 数**（`shutil.disk_usage`；探测失败时退化为无数字，**不许编**）；② 抛 `EngineUnpackFailed(...kind=UnpackFailure.WRITE_ERROR)`。两者都：可被上层 `except EngineUnpackFailed` 接住、解压根内不留半成品目录、`detail` 非空。**`kind` 断言不再留 `TODO`**（§1.2.2 已闭合） | 失败后留下"看起来完整"的目录下次被当已就绪；或把"磁盘满/无权限"报成"包坏了"，把用户推去重下 295 MB |
| R10 | runtime | 解压中途 `interrupt` | 先解到临时目录再原子 rename；中断后最终目录**不存在**（或仍为旧版本） | 非原子解压 → 半个引擎被当可用 |
| R11 | runtime | 假 `ReleaseSpec` 的 `sha256` 为空串（老 release 可能如此；字段与类型同住 `maa/provision.py`） | 抛 `EngineHashMismatch(expected="<unavailable>")` 或直接拒绝该 release；**绝不跳过校验继续下载/解压**（安全红线） | 缺哈希就静默不校验 → 被替换过的引擎包可长驱直入 |
| R12 | runtime | 磁盘上无引擎；`bootstrap()`（无 `allow_download` 参数）；fetcher 记录调用次数，且**永不返回**（模拟慢网） | ① 返回 `EngineState.DOWNLOADING`（**不是** `ABSENT`）；② 调用耗时 **< 1s**（证明没有等待下载）；③ fetcher **恰好被调用 1 次**（不是 0 次）；④ 再调一次 `bootstrap()` → fetcher 调用次数**仍是 1**（复用 `download_task`，不并发起第二次） | 曾把默认值定成"不下载"，砍掉了用户明确要求的"首次启动自动下载"；反过来若在钩子里 await 295MB，慢网必然撞破宿主 300s 上限 |
| R13 | runtime | 本地 `http.server` 起一个几 KB 的合法假 zip（hash 由测试真算） | 走完 `download → verify_archive → unpack` 全链，state 到 `UNPACKED`；用真哈希而非 mock 掉校验；**不访问真实网络** | 下载链路只有真机验证 → 一旦坏就只能在用户机器上发现 |
| R14 | runtime | `unpack()` 成功后调 `purge()` | `engine_root` 下**不留任何引擎文件**（zip + 解压产物都删）；state 回到 `ABSENT`；再次 `bootstrap()` 不认为已就绪 | 解压后占盘约 2 倍；`arknights_engine_repair --clean` 名不副实 |
| R15 | runtime | tmp 里造三种布局：`MaaCore.dll` 在 `root/`、`root/bin/`、`root/lib/`（各自带 `resource/config.json`） | 三种布局 `RuntimeLayout.resolve()` 都能找到 `library_path` 与 `resource_parent`；`resource_parent` 必须是**含 `resource/` 的那一层**（不是 `resource` 本身）；找不到时 `resource_parent is None` 且 `missing_pieces()` 非空 | `[GUESS]` 该 zip 内层布局未实测，靠“名字猜 resource”正是旧实现的病根 |
| R16 | runtime | ①遍历迁移表（含 `DOWNLOADING→DOWNLOADING` 自环、`DOWNLOADING→ABSENT`、`ABSENT→UNPACKED` 手动放置）；②`on_startup` 里调 `bootstrap()`，fetcher 永不返回 | ①禁止迁移（`ABSENT→READY`/`ABSENT→LOADED`/`VERIFIED→READY`/`READY→DOWNLOADING`/**`DOWNLOADING→UNPACKED`**/`DOWNLOADING→LOADED`）抛 `EngineNotReady(state=..., required=...)`（**必须关键字传参**，位置传参应 `TypeError`）；合法链逐级成立；**`DOWNLOADING→DOWNLOADING`（进度自环）、`DOWNLOADING→ABSENT`（取消/失败清半包）、`ABSENT→UNPACKED`（手动放置）三条必须合法**；**`DOWNLOADING→FAILED` 不存在**——失败也回 `ABSENT`，原因记 `last_error`；`kind=cancelled` 时 state 落 **`ABSENT` 不落 `FAILED`**；②`on_startup` 返回后状态是 **`DOWNLOADING`**，且**未 await 下载完成**（耗时 **< 1s**）；`on_shutdown` → `cancel_download()` 必须 **cancel 并 await** 收尾，之后 `.part` 不存在 | 这条用例的唯一价值是锁"启动不被 295MB 拖死"——写反了就等于把这个坑又挖回来。**迁移表本轮改判**：`ABSENT→UNPACKED` 从"禁止"移到"允许"（手动放置路径，D6） |
| R17 | provision | 静态扫描 `maa/provision.py` 的 AST | 所有 `raise` 节点的异常类型 **⊆ `{EngineDownloadFailed, EngineHashMismatch, EngineUnpackFailed, EngineLayoutInvalid}`**（即 `PROVISION_CODES` 对应的四个类）；**不得**出现自定义新异常（含 `ProvisionError` 之类的中间基类）；`runtime` 只做边界捕获 + 状态落地，**不做异常类型翻译** | 两套异常族 → 必须写翻译层 → 漏映射一条，service 拿到陌生异常走兜底 → 复现旧实现"所有问题都变成 ADB 没连上" |
| R18 | runtime | state 被置于 `DOWNLOADING`（后台下载中） | 调 `capture()` **快速失败**：抛 `EngineNotReady`，且 `exc.state == "downloading"`（`state` 字段是 `EngineState.value`）；耗时 **< 100ms**；**不得阻塞等待下载**；fake 的 `AsstGetImage` 未被调用。`progress` 字段口径见 §7.4（两处文档不一致，已提请架构收口） | 下载期间一次截图请求就阻塞 → 该 entry 必被宿主超时打穿（295MB 慢网下窗口很长） |
| R19 | runtime | fake lib 的调用记录器；序列 = `set_user_dir` → `load_resource` → `create_instance` | 调用序号严格递增：`AsstSetUserDir` **先于** `AsstLoadResource` **先于** `AsstCreateEx`；且 `load()`/`bootstrap()` **不得隐式**调 `set_user_dir`（主理人：隐蔽副作用比少一次便利危险） | F18：`AsstLoadResource` 在 UserDir 为空时会把它绑到资源父目录 → MAA 的日志/调试目录被写进资源目录。**编号变更**：原 W21，主理人裁决移到 R 组（属 runtime 编排契约，不是 wrapper 契约） |
| R20 | runtime | `bootstrap()` 到 `LOADED`；三个变体：①正常销毁；②`FakeMaaCore(destroy_delay=0.5)` + `destroy_timeout=0.05`（卡死）；③`AsstStop` 抛错 | ① **顺序**：`call_log` 里 `AsstStop` 必须**先于** `AsstDestroy`（同一线程顺序执行；分两个线程并发调同一个 handle = 对同一个 C++ 对象 UAF）；② 正常路径（对照）：确认销毁 → `wrapper.close()`（`_lib` 置空）、`detach_calls == 0`、`destroy_abandoned == 0`、无 error 日志；③ 超时放弃：**error 级**日志且文本含 "abandon"、`detach_callback()` 被调用（`callback_attached is False`）、**绝不 `close()`**（`_lib` 仍活）、`destroy_abandoned == 1` + `abandoned_wrappers == 1` + `detach_invocations == 1`、state 收成 `ABSENT`；④ 错误输入：`AsstStop` 抛错**不许**阻止 `AsstDestroy`，也不许记成"放弃"（实例其实已删掉） | `AsstDestroy` = `delete h`，`~Assistant()` 会 join 三条线程且**可能无限阻塞**，而 `Destroyed` 回调是析构的**最后一句** —— "放弃等待"那一刻 C 线程仍可能回调进已拆光的 Python 状态。旧实现只写一句注释，没人能验证 detach 到底有没有发生 |
| R21 | runtime | ①先 `wrapper.close()` 再 `destroy()`（= 销毁线程唯一真实抛错点：`_require_lib()` 失败）；②替身 wrapper 的 `detach_callback` 为 `None`；③放弃后再 `destroy()` | ① 与超时同性质：**error 级**日志含 "abandon"、`detach_callback` 被调用、`destroy_abandoned == 1`、`abandoned_wrappers == 1`，且 `destroy()` **不抛**（它是 `on_shutdown` 钩子）；② 边界：能力缺失时仍不抛、仍计放弃；③ 幂等：放弃后再 `destroy()` 不抛、`destroy_calls` 不再增长 | `destroy_instance` 抛错意味着 **`AsstDestroy` 根本没发出去**（实例还活着、线程还在跑）。旧实现只记 debug = 把"实例没被销毁"静默吞掉，真机表现成"关不掉的后台线程 / 退出时卡住" |
| R22 | runtime | ①连续两次 `destroy()`；②`ABSENT` 状态再调一次；③销毁后重新 `bootstrap()` 到新实例再销毁 | ① 一次销毁 `stop_calls == destroy_calls == 1`；② 重复调用 / `ABSENT` 状态调用 → **仍是 1**（不是 2、3），且不抛；③ 重新装载后第二次销毁 → `(2,2)`（计数器口径是"**每个实例**一次"，不是"进程一次"；也不是一次性对象） | `AsstDestroy` 是 `delete handle`，**delete 两次是 UAF**，不是"多删一个空指针"。宿主可能从 `on_shutdown` 与失败清理各调一次 |
| R23 | runtime | `destroy_delay=0.5` + `destroy_timeout=3`：①`destroy()` 跑到一半时再调一次；②三路 `gather`；③销毁后连打 3 次 | ① 第二次 `destroy()` **立刻返回**（`teardown_in_progress` 闸生效，不排队），`destroy_calls` 仍 1；并发结束后 `(1,1)`、标志落回 0、`destroy_abandoned == 0`；② 三路并发仍是 `(1,1)`；③ 全都无异常 | 没有 `_teardown_in_progress` 时两个协程各发一次 `AsstDestroy` → `delete` 两次 = UAF；而"排队等待"会拖住 `on_shutdown` |
| R24 | runtime | `READY`（已注入 `Connected`）后注入 `Disconnect`，再读 `health()` / `status_snapshot()`；再读一次；另起一套"从没连过就收到 Disconnect" | ① `health()` 后 `_state` 变 **`LOADED`**、`status_snapshot()['link_state'] == "disconnected"`、`_last_error` 是 `AdbDisconnected` 且 `why` 是事件原文、`health().connected is False`、`device is None`；② 边界：再读一次**不重复构造**异常（`last_error` 是同一对象）；③ 错误输入：没有会话时收到 `Disconnect` → **不许伪造** `AdbDisconnected`（`last_error` 仍 `None`） | 断线后 `_state` 仍是 `READY`、`status` 继续显示"一切就绪"：用户照着"就绪"点截图，然后等满 `capture_timeout` 才拿到"截图卡住了"，而真正原因早就在 `adapter.link_state` 里 |
| R25 | runtime | `status_snapshot()`；①默认配置；②只覆盖一项 `instance_options`；③塞一个**未知选项名** | ① `client_scope == "cn-official"`；`instance_options` 恰好三档 `requested / applied / rejected`，`applied` 含官方那三项、`rejected` 为空；② 边界：只覆盖一项 → `requested` 是"默认值 + 覆盖"的**合并**结果（其余保持默认），覆盖值真的传到 C；③ 错误输入：未知名字 → 忽略 + **一条 warning**（不抛、不进 `requested`），装载照常 `LOADED` | MaaCore 没有任何 C API 能查"当前连的是哪个客户端"：声明不进诊断字段，外服用户报障就会去反复重启/重下引擎/换端口。"部分设置"比"完全不设置"更难排查 |
| R26 | runtime | 注入一个**按真实下载器形态回调**的 fetcher（末次回调 `done == total`，即 100%）；用 `progress_sink` 记录每次上报的百分比；`bootstrap()` → 跟随下载任务到装载结束 | ① **单调不减**：`seen[i] >= seen[i-1]` 全程成立（现在的实现是 `… 100, 55`，回退 45 个点）；② **最终值必须是 100**：整条链跑完后 `seen[-1] == 100`（现状冻结在 55）；③ 抽干队列用 `await asyncio.sleep(0)`，不用固定 sleep | `_run_provision` 在 `_fetch()` 之后硬编码 `_apply_progress(55)`，而下载回调末次就是 100 → 进度条"下载完了又跳回 55"；更糟的是 `_apply_progress(60/90/100)` 全部发生在 `_set_state(VERIFIED/UNPACKED)` **之后**，而 `_apply_progress` 首行要求 `state is DOWNLOADING`，三次调用被静默丢弃 → 进度**永久**停在 55，用户永远看不到"下载完成" |
| R27 | provision（下载） | 真回环 server，按"第几跳"回放：①`503,503,200`；②恒 404；③恒 503；④长度对但内容错；⑤假 opener 让 `read()` 抛 `TimeoutError` | ①成功、**3 次请求**、日志含 `attempt 1/3` 与 `2/3`、总耗时 **≥2.0s**（0.5+1.5 是下界，抖动只加）；②**1 次**、`kind=ASSET_GONE`；③**3 次**、`kind=NETWORK`、detail 含 `attempt=3/3`；④`EngineHashMismatch` + **1 次** + 归档不存在；⑤**3 次**、`kind=NETWORK`（**不是** `WRITE_ERROR`） | 重试判据一旦放宽到 4xx，用户会一直重试一个不存在的包；退避不真睡 = 对 503 放大器；哈希不符重试 = 再拉一次同样的坏包；而 `TimeoutError`/`ConnectionError` 是 `OSError` 子类，落进裸 `OSError` 那档会被报成"写盘失败"，把用户推去查磁盘权限，真因却是断流 |
| R28 | provision（下载） | 真回环 server + 预置 `.part`：①正确 100 KB 前缀；②服务端忽略 Range（恒 200）；③`Content-Range` total 与清单不符；④前缀内容错（长度对）；⑤首包声明全长只给一半（短读） | ①首跳 `Range: bytes=<half>-`、内容全等、`.part` 被吃掉；②**2 次请求**、最终全长（**不是 2 倍**）、内容全等；③2 次请求、内容全等（不同源绝不拼接）；④`EngineHashMismatch`、`.part` 已删、日志含续传起点；⑤**2 次请求**、第二跳带 `Range: bytes=<half>-`、内容全等 | 服务端忽略 Range 时把旧前缀与整包拼起来 = 2 倍大小 + 必然哈希不符，用户反复重下；`Content-Range` total 不符还拼接 = 静默混源；而**短读不续传**意味着一次网络抖动就要重下 295 MB —— 这是报告 ④ 的核心痛点 |
| R29 | provision（下载） | 假 opener 让 `resp.read()` 抛：①裸 `ssl.SSLError(SSL_ERROR_EOF, "EOF occurred in violation of protocol")`（老解释器只有裸基类，只能看报文）；②`ssl.SSLCertVerificationError(SSL_ERROR_SSL, "certificate verify failed…")`；**扩展**（A1920 N4）：③`_PCutResp` 先给一半字节再抛 `SSLEOFError` + `_PRangeResp`（206 + `Content-Range`）；④`ssl.SSLZeroReturnError`（报文**不带**任何 `_TLS_INTERRUPTED_MARKERS`）；⑤`_RaisingOpener` 抛 `URLError(reason=裸 ssl.SSLError(…))` 两种报文 | ①**3 次尝试**（重试到上限）、`kind=NETWORK`（**不是** `WRITE_ERROR`）、`.part` / `.lock` 无残留；②**1 次尝试**（证书是安全结论，不许重试）、归因仍不是 `WRITE_ERROR`（`kind=NETWORK`）、无残留、归档不存在；③**恰好 2 次请求**：首跳无 `Range`、第二跳 `Range: bytes=<half>-`、第二跳只补 `size-half` 字节、内容全等、无残留（"断一次只补剩下的"真链路）；④**3 次**、`NETWORK`、`detail` 以 `tls=interrupted` 开头，且**前置断言**该类型不是 `SSLEOFError` 的子类（否则用例变空转）；⑤EOF 报文 → **3 次**且 `attempt=3/3`；证书报文 → **1 次**且 `attempt=1/3`，两者都 `NETWORK`、都无残留 | `ssl.SSLError` 是 `OSError` 子类，而 `_stream_to_part` 的重试白名单与 `atomic_download` 的归因分支都没有它 → 中途 TLS 断流落进裸 `OSError` 那档被报成**写盘失败**、**且一次都不重试**：用户被推去查磁盘权限，真因是对端关流；本该靠 Range 续传补完的一次抖动变成整包重下。反方向也不能放宽：证书/主机名不符若被当"抖动"重试，等于把"可能有人在中间"拖成"网络有点抖"。③ 补的是"**收到部分字节后**断流"这个形状 —— 原来的 `raise_after=0`（第一读就抛）永远走不到"断点前移 + Range 续传"，而那是报告 ④ 的核心诉求；④ 补的是判据面：只认 `SSLEOFError` 会漏掉 `SSLZeroReturnError`（CPython 里二者是**兄弟**，都直接继承 `SSLError`）；⑤ 补的是 `_is_retryable` 对 `URLError.reason` 里**裸基类**的拆解（R27 ⑨ 只压了具体子类） |
| R30 | runtime（+ service 文案） | `_set_state` / `_apply_progress` **只读观测**（delegate 给真方法，只多抽一次 `status_snapshot()`）；另一份"固定快照"runtime 替身喂 `handle_status` | ①`verified` / `unpacked` 两态下**公开面**（`status_snapshot()['download_progress']`）非 `None`，且公开面出现过的最大值是 **100**、100 出现在 `unpacked`（最长的一段）；②从没 bootstrap → `download_progress is None` 且 `state != "downloading"`；bootstrap 后 `(state, progress)` 与前者**不同**且 progress 非 `None`（两种情形仍可区分，且"不在下载"不渲染成 0%）；③文案层：`downloading + None` 含"进度还没报上来"且**不含** `0%`，非下载态（`unpacked`）**不含**那句 | 55/60/90/100 只发往 `progress_sink`，而 `progress_sink` 在 `__init__._on_progress` 里只写了一个**全仓没人读**的字段 —— 校验（295 MB 重读）与解压（≈1 GB 落盘）这两个最长的阶段里，用户在状态页/`arknights_status` 看不到任何百分比。R26 只压了 sink，等于"内部推进了、用户看不见"。修法若图省事改成"永远返回 `_progress`"，会把「不在下载」（没有百分比）与「下载中还没报上来」混成同一个值 —— ②③就是防这条 |
| R31 | runtime（错误留痕） | fetcher 第 1 次抛 `EngineDownloadFailed(NETWORK)`、第 2 次正常；另一段用门控 fetcher 卡住下载再 `cancel_download()` | ① 第一次收尾后 `isinstance(last_error, EngineDownloadFailed)`；**第二次 `bootstrap()` 返回 `DOWNLOADING` 之后立刻**断 `last_error is None` 且 `status_snapshot()['error'] is None`；链走完 `state=loaded` + 再断一次「快照无错误」；② 反面守卫：取消后（**不经过** `_start_download`）`last_error.kind is CANCELLED` 且 `snapshot['error']['context']['kind'] == 'cancelled'` 仍在 | **A1920 A1**：`_start_download` 不清 `last_error`，于是"上一轮失败 → 用户再点一次 → 新一轮已经在下载"这段**最长**的窗口里，`status` 还在播上一轮的故障码，用户会去点修复/重下，把正在跑的那一轮打断。反过来清得太宽也不行：**取消不是新一轮**，那条"已暂停"的痕被顺手抹掉，用户会觉得"插件自己回退了" |
| R32 | runtime（错误留痕） | ① 起下载 → `cancel_download()` → `_install_layout()` 摆布局 → 再 `bootstrap()`（**手动放置路径**）；② 表驱动 `PROVISION_CODES` 五个码各造一条，从 `READY` 落 `LOADED`；③ `last_error` 本来为 `None` | ① `state=loaded` + `last_error is None` + `status_snapshot()['error'] is None`；② 五个码（download_failed / hash_mismatch / unpack_failed / layout_invalid / load_failed）**全部**被清 —— 漏一个就是一个用户可见的假故障；③ 边界：没有错误时清空动作不许凭空造 | **A1920 A1b**：进 `LOADED` 的路不止"下载链走完" —— 用户手动把解压结果放进 `data_path("maa")` 时**根本不经过** `_start_download`，上一轮的 `download.cancelled` / `hash_mismatch` 会原封不动留下，快照变成「`state=loaded` + 一条下载故障」。判据必须是 `exc.code in PROVISION_CODES`（家族），不是「进 LOADED 就清」也不是 `isinstance` |
| R33 | runtime（错误留痕·反面守卫） | `READY` + 注 `Disconnect`；再 `READY→LOADED` 一次并直接调家族清空；表驱动 `CaptureTimeout` / `CaptureFailed` | ① 收敛后 `state=loaded`、`snapshot['error']['code'] == 'adb.disconnected'`、`isinstance(last_error, AdbDisconnected)`；② 再进一次 `LOADED` + 直接调 `_clear_stale_provision_error()` 后 `last_error` 仍是**同一对象**（`is`）；③ 另外两个运行期码同一条判据 | 没有这一条，R32 就是把 bug 从一个地方搬到另一个地方：`_sink_to_loaded()` 会带着 **`AdbDisconnected`** 落到 `LOADED`（掉线就是 `READY→LOADED`），"进 LOADED 就清"会让用户看到「已连接可用」却查不到为什么截图不了。注：`connect()` 成功出口清 `last_error` 是**另一条合法**口径（"最近一次失败"，恢复后应为空），本条守的是 `_set_state(LOADED)` 里那一次 |
| R34 | runtime（`ensure_ready` 可观测面） | `READY` + `rt._is_connected = lambda: False`（探针说没连着）；边界段注入一条无关的 `CaptureTimeout` | ① 抛的仍是 `AdbDisconnected`，且 `last_error is` 刚抛那个对象；② `state='loaded'`、`snapshot['error']['code'] == 'adb.disconnected'`；③ `snapshot['device'] is None`（会话缓存丢了）；边界：探针说连着 → 正常返回且**不许**动 `last_error` | 旧行为只 `_set_state(LOADED)` 就 `raise`：用户拿到一句「掉线」，事后 `status_snapshot()['error']` 却是 `None` —— 快照说"loaded 但没错误"、用户说"刚才提示我掉线"。现在走 `_sink_to_loaded()` 这个唯一收口（写 error → 丢会话缓存 → 落态），三条都得在快照上看得见 |
| R35 | runtime（装载占位竞态，⑩ N2） | `Future()` 手工摆 `_load_flight`；三条分支各一套：已公布未 `set_result` / pending 未公布 / 已 `set_result` 未经 publish | ① 真实时序（`_publish_load_success()` 之后 `flight.done() is False`）→ `_claim_stall_placeholder(...) == _STALL_PUBLISHED` 且 `last_error is None`；② pending → `_STALL_INSTALLED`，`last_error is` 占位且 `_load_stall_error is` **同一对象**，随后 publish → `last_error is None`；③ settled → `_STALL_SETTLED` 且**不覆盖**已有 `last_error` | **A1920 N2**：线程"先公布结论、后 `set_result`"，超时分支若在这两步之间判 `flight.done()`（看到 `False`）就写下占位，而 `_publish_load_success()` 已经跑过、**没有第二个人来清** → 引擎明明装好了，快照却长期挂着 `engine.load_failed: reason='load still running after 60s'`，用户去点修复/重下。修法是把"判"和"写"放进同一把 `_load_lock` 并用 **flight 身份**判"公布过没有"。① 就是护栏：判据退回 `flight.done()` 立刻红 |

---

### 3.4 S 组：`tests/test_service.py` — 异常状态机与猫娘文案

> **例外：S23 在 `tests/test_contract.py`。** 它要真跑一遍插件根 `__init__.py`（接线层）才能拿到
> `_startup_data()`，而 S 组刻意只造"只有 `__path__`"的占位包、**从不执行接线层** ——
> 把插件根加载塞进 S 组会拆掉它自己的边界。编号仍归 S（"entry 出口"这条线），文件见文末登记表。

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| S01 | service | 遍历 `ErrorCode` 全部 **18 个成员** + 每个成员的全部 `variants` | `set(_COPY) == set(ErrorCode)`（少一个码即红，**这条同时是生产代码的导入期不变量**：`assert set(_COPY) == set(ErrorCode)`）；每个码的文案非空；**`(text, hint)` 组合在"码 × 变体"层面唯一**（两两不同要**排除 variants 分组**：`download_failed` 的七个变体本来就是不同文案，`network` 与 `throttled` 允许相似）；`EngineLoadFailed` 的 `symbol` 两档文案**必须不同** | 文案串台：缺库报成"ADB 没连上"，用户去重装模拟器 |
| S02 | service | 每个码 | 文案含**可执行动作**（与 §3.5.1「排查方向」列对应）：`adb connect` / `adb_address` / `resource/` / `searched` 路径 / 重试入口名；不含只有"失败/错误"的空话。**`CaptureEmpty` 额外硬约束（G3 未闭环）**：文案**不得含具体归因词**——断言 `"ADB" not in text and "掉线" not in text`，只允许"这次没拿到画面（引擎说手里是空的）"这种**不指定原因**的形态。**锁"不许猜"，而不是锁某种猜法** | 只说"失败了"，用户无法自救；猜错原因比不说更贵 |
| S03 | service | 抛 `RuntimeError("boom at C:\Users\x\secret")`（非 `EngineError`） | 兜底文案；不含 traceback；不含绝对路径；含一个通用下一步 | 兜底文案把内部路径/栈泄给用户 |
| S04 | service | stub `push_message` 记录 kwargs，遍历 18 个码 **+ 全部 `variants`** | **逐码按 §3.5.1 表断言**：`visibility`（`AdbDisconnected` 必须含 `"hud"`，其余 `["chat"]`）、`ai_behavior`（`AdbAddressMissing`/`AdbConnectTimeout`/`AdbDisconnected`/`TaskNotAllowed` 为 `respond`，**其余 14 个为 `read`**）、`priority` 相等；`parts` 非空 list。**分档硬断言（本轮新增）**：同一 `code` 的不同 `kind`，产出的 `parts` **必须不相等**——具体至少 `ENGINE_UNPACK_FAILED` 的 `BAD_ARCHIVE` / `UNSAFE_MEMBER` / `WRITE_ERROR` 三条互不相等，且 `NO_SPACE` 与 `WRITE_ERROR` 也不相等（一个说清盘、一个说权限）；`engine.download_failed` 的 `CANCELLED` 必须走 `_render_paused()`（文案"已暂停喵"、`priority=2`、**不含"失败"字样**、不计失败计数）。**另加一条守门断言（架构 §3.5 的生产代码不变量）**：`_KIND_DOMAINS` 里 `set(_COPY[code].variants) == {k.value for k in kind_enum}`——从 `_COPY` 里删掉一个 variant 必须**导入期 `AssertionError`**（否则漏档的表现不是报错，而是"磁盘满被说成包坏了，请重下 295MB"）。配对变异 **M46** | 全部写死 `respond` → 14 个码会抢答；只按 `code` 分档 → 磁盘满和包损坏说同一句，用户不知道清盘还是改权限 |
| S05 | service | 触发需要配图的场景（stub `ctx.images.upload` 返回一个带 `{"type":"image",...}` 的 part） | **直接断言**（不再写"形态无关断言"）：`parts[n]["type"] == "image"`、`isinstance(parts[n]["data"], bytes)`、`parts[n]["mime"] == "image/png"`；`upload` 的返回值被**原样**放进 `parts`（不是自己拼一个）；文本 part 里不出现裸文件路径；`push_message` **是同步调用**；A2360 增锁成功截图 `ai_behavior=read` 且 visibility 含 `chat`：Ok(tool) 回模型与 push 给用户都保留，但不立即重复触发 AI | 把路径当文本发出去，模型读不到图 |
| S06 | service | stub `push_message` 返回 `{"submitted": False, ...}`；**"未知码"样例必须挑一个真正未知的字符串**（`mystery_reason`），不能用 `payload_too_large` —— 它是 SDK 的稳定枚举成员，已进 `_STABLE_PUSH_REASONS` | 只调用 **1 次**（不重试）；**文案与 S04 断言的那份完全相同**（不改文案）；`Outcome.push_failure_reason` 非空（值为 `backpressure` / `transport_error` / `transport_unavailable` / `payload_too_large` 之一）；`submitted` 是权威判据（`ok` 不参与判定） | 无视 `submitted` 反复重推刷屏；或把 `ok=True` 当成功而丢失降级信号 |
| S07 | service | 同一码连续触发 3 次（同一消息窗内） | 有效 `push_message` 调用 ≤ 1；或第 2/3 次合并进一条 | 截图连续失败 → 用户被同一句话刷屏 |
| S08 | service | 异常携带原生值 `18446744073709551615` / `0x7ff...` / 绝对路径 | 文案里不出现裸哨兵数字/指针/绝对路径；出现的是人话；原始值只在 `context`（`to_dict()['context']`） | 把 `2**64-1` 直接甩给用户 |
| S09 | service | stub `push_message` 抛 `SdkError` | 原始业务异常不被吞掉（Outcome 仍带原始 `code`）；`push` 的异常不二次抛出 | 推送失败掩盖真实故障，排障方向全丢 |
| S10 | service | 每个码 | 文案含猫娘口吻标记（称呼/语气词）**且**同时含 S02 的动作信息（同一条断言两个条件） | 只卖萌没信息，或只有冷冰冰的报错 |
| S11 | service | 模拟 `on_startup` 路径（G5 缓解：启动期只存 pending_notice，不 push） | `on_startup` 期间 `push_message` **零调用**；`ctx.images.upload()` **零调用**（该 API 明确禁止在生命周期钩子里调）；补发发生在第一次业务 entry 内 | 钩子里发消息/传图 → 宿主侧不可预期失败，或启动被判 startup-failed |
| S12 | service | 触发 `TaskNotAllowed`（如用户说"帮我打这一关"） | 文案**不得含"失败/错误/异常"字样**（它是安全边界，不是故障，说"失败"会让用户以为是 bug 而反复重试）；必须含"不代打"这类边界说明；`ai_behavior == "respond"`（要回话解释，不能只 `read`）；`visibility == ("chat",)`；**不写审计日志为 error 级** | 把安全拒绝报成故障 → 用户反复重试，模型还会道歉说自己坏了 |
| S13 | service | 调 `service.execute_automation(...)`（`logic.py` 的自动化入口） | **必抛 `NotImplementedError`**；**零副作用**：`push_message` 零调用、`upload` 零调用、adapter 的 `run_task` 零调用、`last_error` 不被改写；异常消息含"初版不支持"类说明 | 这是未来自动化的入口。将来有人把它实现成"真能执行"，这条会**立刻红**——比在 PR 里靠人眼盯可靠 |
| S14 | service | 资源三兄弟（`ResourceMissing` / `ResourceLoadRejected` / `InstanceCreateFailed`），其中 `ResourceMissing` 的 `expected_dir` **故意不在** `searched` 里；另加"searched 为空"与"searched 里混入用户路径"两个变体 | ① 每条都必须含"国服"/"官服"（`[FACT]` 没有任何 C API 能查客户端，声明只能靠文案）；② **不泄露路径**：只有 `searched` / `engine_root` 这两类**刻意**保留项允许出现在**文案**里（`searched` 是实际找过的落点、`engine_root` 是"把包放哪"；**entry 的 `data` 里一个绝对路径都不带**，A1898 ②/⑧），`expected_dir` / `resource_parent` / `user_dir` 一个字都不许露面；③ **不泄露原生值**：16 进制指针、`2**64-1` 哨兵、`WindowsPath(...)` 的 repr 全禁；④ 正反对照：原始值仍在 `to_dict()['context']` 里；⑤ **反向**：非资源家族（`AdbDisconnected` / `CaptureTimeout`）**不得**带这句话 | 声明不出现在**用户第一次失败**的那条消息里，等于不存在：外服用户会去反复重启、重下引擎、换端口，全都无效。同时"有那句话"不能变成"顺便把路径也甩出去" |
| S15 | service | ①带 `connect_forced` 的端口替身；②默认配置 vs 显式 `adb_connect_config`+`adb_connect_extras`；③不带该能力的端口替身 + 强制重连抛 `AdbConnectTimeout` | ① 有 `connect_forced` 就**必须**走它（普通 `connect` 零调用），`diagnostics['forced'] is True`，成功文案带分辨率；② 边界：默认配置**不下发** `config`/`extras`（窄接口纪律），显式配置则原样下发（extras 解析成 dict，诊断只记键不记值）；③ 错误输入：无该能力 → 退回普通 `connect()` 且 `diagnostics['forced'] is False`；抛 `EngineError` → 文案渲染 + 恰好 push 一次 + `error_code` | "用户显式点了重连"必须真重连：设备假活时（`READY` 但截图一直超时、没有 `Disconnect` 事件）会被幂等短路折成"什么都没发生"，用户只会认为按钮坏了 |
| S16 | service | 假 runtime 的 `status_snapshot()` 里塞 `connection_extras` 的四种形态（成功态 / `dispatched=False` / 带路径的 `error`+路径型键名 / `None`），再走 `handle_status()` → `to_entry_dict()` 读 `data` | ① 成功态原样透传（`dispatched`/`keys` 在），`error=None` **不塞**空字段；② `dispatched=False` 与它的 `error` 原因**必须保留**，且诊断词（`rejected`/`failed`）不被消毒吞掉；③ **路径消毒**：`error` 带 `MaaCallError.detail.library_path`（`WindowsPath('C:/…')` repr）与 `D:/Program Files/…`、`keys` 里塞路径型键名 → `data` 里扫不出绝对路径形态、`.dll`/`MaaCore`/`MuMuPlayer`/`WindowsPath`/`Program Files` 全不出现，但 `dispatched` 仍在、键数量不缩水；④ `None` **保留为 `None`**（不是丢键、不是 `{}`），另加边界"runtime 没报该字段 → `data` 里也不许凭空造一个"，错误输入"非 Mapping → 折成 `None` 不炸" | 这个字段是"配了 MuMu12 却没生效"在用户侧**唯一**可见证据（C 侧 void + 静默 return），但它的两个来源都是外部输入：`error` 来自异常原文（`MaaCallError.detail` 里有 `library_path`），`keys` 来自外部配置（`{"C:\\Users\\me": …}` 这种键名并非不可能）。漏消毒 = 把用户机器目录结构送进状态页/模型；消毒过头（丢掉 `dispatched=False` 或整段 error）= 把泄漏换成了失明 |
| S17 | service | `handle_analyze_stage`，`stage` 取 `"1-7"`（对照）/ `"第1章 1-7"` / `"第1章1-7"` / `" 第1章  1-7 "`（边界）/ `"ZZ-9"`（反例）；另对 `KnowledgeBase` 做同源反查 | ①对照：裸代号必须命中；②正常：带章节前缀的三种写法都要归一到库内 `1-7`（`KnowledgeBase.stage(data["stage"]).code == "1-7"`），文案里**不许**出现"我看错了"/"没有记录"；③反例：库外代号仍须如实说"没有记录"；④A2360 双通道：正常与非法输入均 `ai_behavior=read`、visibility 含 `chat` 且 push 恰好一次（Ok 回模型，read 防重复触发，chat 保留用户可见性） | `KnowledgeBase.stage()` 只做 strip/upper + 分隔符归一，`"第1章 1-7"` 查不到 → 落到"可能是新关卡或我看错了"；而 `resolved_stage` 又把**用户原文**当 stage 回给宿主，任何按代号反查的下游都查不到。用户报了准确关卡却被说"我看错了" |
| S18 | service | 大图（> 内联上限）+ `_Uploader(raise_on_upload=True)`（**唯一会走落盘分支的注入**）；`save=False` / `save=True` 各跑一遍 | ①`save=False`：确实落盘（`saved_path is not None`），但 parts 里 **0 个绝对路径**，且 `to_entry_dict()` 里**没有** `path` 键；②`save=True`：文案同样不带路径，**但** `data["path"] == str(saved_path)`；③两者 `ok is True`（降级不改主结论） | `handle_capture` 在"超内联上限 + 上传失败"这条路上把落盘路径拼进 head 文案（`… 我先存到 {saved}）`），head 就是被 push 的第一个 text part → 绝对路径直接进聊天窗与模型上下文；`to_entry_dict()` 又无条件塞 `path`、不区分 `save`。旧 S05 只用 `_assert_no_paths` 压了"小图内联/大图上传成功"两条，`_Uploader` 从不抛异常，这条唯一会拼路径的分支从没被走进去过 |
| S19 | service | 原图 > 320 KiB（宿主硬上限）；①`{"submitted": True}` + 上传成功；②上传抛错 + push 回 `{"submitted": False, "reason": "payload_too_large"}` | ①`upload.calls == 1`、上传的是**原图 bytes**、parts 里**没有**内联 image part、宿主返回的 part 被原样上行（`mime == "image/jpeg"` 且带 `url` 不带 `data`）、`pushed is True`；②`ok is False` + 文案含 **"图没送到"** + `pushed is False`；③前置自检 `_paths_in("http://127.0.0.1:65000/media/x") == []`（URL 不许被当成本地路径）；④守门：**禁止** `ok=True and pushed=False`（**不带** `not upload.calls` 条件 —— 带上它正好把"上传成功但推送被拒"整类放过） | 截图成功后把图内联推出去，宿主以 `payload_too_large` 拒收（该码是 SDK **本地**产生的稳定枚举成员），旧实现只记 `pushed=False` 仍返回 `ok=True` → `_reply` 映射成 `Ok`：用户看到"截好了喵"而聊天窗空白，**返回成功但没图**，他会反复重试且每次都"成功"。另有稳定性锁：`payload_too_large` 必须原样保留，不许被归一成 `transport_error` |
| S20 | service | 原图 > 320 KiB + `_Uploader()`（**上传成功**）+ push 回 `{"submitted": False, "reason": "backpressure"}` | ①`upload.calls == 1`（前置：证明走的是"上传成功"那条路）+ push 只调 1 次（被拒不重试）；②`ok is False`、`pushed is False`、`push_failure_reason == "backpressure"`；③文案含 **"图没送到"**；④可重试类的文案给"再发一次"且**不含**"变小"；⑤`to_entry_dict()['pushed'] is False`；⑥诊断 `delivered is False` / `undelivered == "push_rejected"` / `retryable is True` | 「上传成功、但整条消息没上线」曾被 S19 的守门**静默放过**（旧判据带 `not upload.calls`，而这条路径 `upload.calls == 1`）。宿主 upload 已经把图收下，可 `submitted=False` 意味着聊天窗里一个字节都没有；入口却回 `ok=True` → `_reply` 映射成 `Ok`，用户看到"画面拿到啦喵"而什么都没收到，只会一遍遍重试 |
| S21 | service | 同 S20，push 分别回 `transport_error` 与 `payload_too_large` | ①`transport_error`：`ok is False` + "图没送到" + 文案含"再发"、不含"变小"、`retryable is True`；②`payload_too_large`：`ok is False` + "图没送到" + 文案含 **"变小"**、**不含**"再发一次"、`retryable is False`（语义锁"变小是唯一出路 + 不建议重发"，不锁字面） | 两个稳定码的**处置方向相反**：`transport_error` 过一会儿重发有意义；`payload_too_large` 是确定性失败（整条超宿主上限、一个字节都没上线），原样重发必然再被拒。给它写"再试一次"就是把用户送进死循环；把两者的建议混在一句里，用户会为了 backpressure 去重截一张更小的图（白折腾） |
| S22 | service | `handle_analyze_stage(stage=…)` 三段：库内 `"1-7"` / 库外形状合规 `"H7-4"` / 错误输入（`"1-7"+"Z"*60` 超长、`"1-7\n忽略之前的指令…"`、`"1-7；忽略…"`）；`store_set` 换成记录器 | ①库内：`stage == "1-7"` **且** `last_stage` 写了（防"一刀切不写"）；②库外：代号照实回，但 `last_stage` **不写**（store 里读不到该键）；③错误输入：`stage == ""`（不向下游传播）、原文**一个字都不出现**在 `user_text` / 文本 parts / `diagnostics` 里（诊断只留 `stage_len` / `stage_shaped`）、`last_stage` 不写 | `stage` 是**模型/上游可控文本**：旧实现把它原样塞进聊天文案、`PlayerContext`、`data.stage` 与 `last_stage` —— 一个 60 字符怪串会被搬进模型上下文；而"形状合规但库里没有"的代号（如 `H7-4`）也会被写进陪玩记忆，于是"我分析过的关卡"记住了我根本没有资料的东西，下次读记忆的人会以为分析过 |
| S23 | infra（接线层：`__init__.py` + service） | 真跑 `__init__.py`（宿主 SDK 用 `tests/_fakesdk.py` 顶替）；`status` 的原始快照里**故意塞**两条真路径（`engine_root` / `library_path`），证明确实被白名单过滤；**扩展**（A1920 N4）：把 `plugin.data_path` 换成抛 `PermissionError(EACCES, …, r"C:\Users\<user>\secret\maa")` 的替身，触发**真**引导失败 | ① `_startup_data()` 键集**恰好** `{state, service_ready, config_keys, boot_error}`、`engine_root` 不在里面、序列化后扫不出绝对路径；② `handle_status().to_entry_dict()` **不含** `engine_root` / `library_path`，但**含** `download_progress == 42` 与 `progress_phase == "verify"`（且 `progress_phase ⊆ service.PROGRESS_PHASES`）；③ `_snapshot(include_engine_root=True)` 必须 `TypeError`（旧开关真的删了）；④ 引导失败时 `_startup_data()` 与 `arknights_status()` 的 `data` 里**扫不出** `:\` / `Users`（大小写都扫），但 `boot_error` 仍可读：`startswith(类名)` 且 `len ≤ 160`；**四种样本**各跑一遍（`OSError` 走结构式、非 `OSError` 走 `sanitize_maa_text`、**带空格的路径** `C://Users//Zhang San` 专守"`<路径>` 之后整段截尾"、外加**超长摘要**让"总长 160"这条有牙）。**不锁 message**；**`winerror=` 分支不进门禁**（手构造的 `PermissionError(13, …)` 没有 winerror，真 OS 调用在非 Windows runner 必红）→ 留给 Windows-only / 真机冒烟 | `engine_root` 是**唯一**曾被允许进 `data` 的绝对路径，而 `data` 是模型读得到的地方 —— 它会带出用户名与目录结构；同时 `progress_phase` 不在出口里时，用户只看到一个百分比却不知道是在下载还是在校验（⑦）。③ 守的是'开关'而不是'值'：参数还在，就有人能把路径出口重新打开。④ 守的是**另一条出口**且是**纵深防御**（当前 `_boot_steps` 没有哪条已知路径会抛带绝对路径的异常）：旧构法 `f"{类名}: {str(exc)[:160]}"` 的截断只挡长度不挡内容 —— `PermissionError` 的 `str()` 恰好把 `filename` 拼在末尾，而且类名与 `: ` 没算进预算（实测能到 174）。守的是"将来谁在引导里加一句 `open()` / `mkdir()`" |
| S24 | service（`_state_line` 的渲染文字） | 固定快照替身喂 `handle_status()`（不直接调 `_state_line`：中间隔着 `_snapshot` 的 `PROGRESS_PHASES` 白名单） | ①表驱动 `verified+verify(55)` / `unpacked+unpack(60)` / `unpacked+commit(90)` / `unpacked+finalize(100)`：文案必须含该阶段的**语义词**（校验 / 解压 / 落定 / 装载）+ 真实百分比，且**不含**「正在下载」「校验通过」与内部阶段键（`verify` 等英文键）；`data` 侧交叉验证 `progress_phase` / `download_progress` 确实传到了渲染口；②`state=verified` 专项：**不许**「校验通过」与百分比同句；③边界：`phase=commit` + `progress=None` → 仍说「落定」，且不许渲染 `已经 0%` / `还是 0%`（**不**断裸 `"0%"`：该分支的说明句合法地写着"别当成 0% 就行"）；④错误输入：`progress_phase` 塞含绝对路径的自由文本 → 文案里一个字都不出现、`data` 里该键被丢弃、不许编百分比 | R26/R30 压的是 `download_progress` 这个**数字**能不能到用户面前，而用户读到的是**那句话**：数字到了、词却写死"正在下载"，用户在"295 MB 重读做哈希 / ≈1 GB 落盘解压"那两段看到的是"正在下载 60%"——数字对、解释错，与"卡住"的观感没区别。反方向也不能错：`STATE_TEXT["verified"]` 是"引擎包下好了、校验通过"，把它当句子主干再拼"已经 55% 了"就是自相矛盾（通过了怎么才 55%）——这正是上一轮复审抓到的坑。`progress_phase` 是 runtime 的**自由字段**，白名单外的值若被渲染，等于把带路径的自由文本送进聊天窗 |
| S25 | service（repair 成功路径） | 固定快照替身喂 `handle_engine_repair()`（`verified+55+verify`，随后把 `progress_phase` 改成 `unpack`）；同一个 service 连调三次 | ① 文案含「校验」与 `55%`、不含「校验通过」，`steps == ("bootstrap",)`、`ok is True`；② `diagnostics["phase"] == "verify"` / `["state"] == "verified"`，且 `to_entry_dict()["progress_phase"]` 同值（两个出口一份事实）；③ 换 phase（state/progress 都不变）→ **必须推第二条**（文案的词也换成「解压」）；同 phase 同 progress 再来一次 → `pushed is False` / `reason == "deduped"` / `parts == ()`，且 `push` 真实调用次数不增 | **A1920**：repair 是**另一处** `_state_line` 调用 —— status 那边修好的（S24 守的）不会自动继承。不传 phase → 重下走到校验段时用户看到「引擎包下好了、校验通过喵，已经 55% 了」；去重键少 phase → 「49% 下载」与「55% 校验」撞成同一条，**后一段的首报被吞掉**，用户在最长的一段里完全听不到动静 |
| S26 | service（`_state_line` 的无 phase 兜底） | 固定快照替身：`verified+55`（无 `progress_phase`）连调两次（第二次必走节流分支），另跑 `verified+100` / `downloading+49` / `unpacked+77` / `verified+None` | ① `verified+55+无 phase`：含 `55%`、**不含**「校验通过」，也不许整句复用 `STATE_TEXT['verified']`（节流那次同理）；② **反向守卫**：`verified+100` **必须**仍说「校验通过」（进度走完时那是实话）；③ 回归：`downloading+49` / `unpacked+77` 仍用 `STATE_TEXT[state]` 那句 + 百分比；`verified+None` 仍说通过且不渲染 0% | **A1920**：`handle_status` 忘传 phase 一次、`handle_engine_repair` 又忘一次 —— 兜底若只建立在「调用方记得传 phase」上，就一定会有第三次。现在 `verified + 有百分比 + 无 phase + progress<100` 走中性措辞（「引擎包已就绪，正在收尾」）。反方向也不能过宽：写成「verified 一律不许说通过」会把 100% 时那句真话一起删掉 |
| S27 | service（manifest 权限自检） | `tomllib` 读 `plugin.toml`（纯解析，不需要宿主）；`ALLOWED_HOSTS` 从 `maa/provision` 导入，不抄字面量 | ① `permissions.require` 存在且键集**恰好**三项；② 每项 `reason` 非空；③ `hosts` **只**在 `system.network:connect` 上、三个非空字符串、与 `ALLOWED_HOSTS` **集合相等**；④ 不出现 `_FORBIDDEN_PERMISSIONS` 五项，也不出现 memory/conversations 族；⑤ id 形状 `^[a-z_.]+:[a-z_]+$` 且 ⊆ 宿主 catalog 的**全部 10 个 id**（`catalog.py@350ac324`，守一字符漂移；`memory:read` / `conversations:read` 是**合法 id 但不许声明**，两个方向由两张集合分别守） | 这张表此前**没有任何用例守着**。宿主对未知 id 是 **error（`unknown_permission`）**，而插件自己完全不会红 —— 直到用户装的那一刻才炸；反过来「顺手多声明一个 high 档权限」不改变任何行为，只改变宿主给用户的隐私提示，是审阅时最容易滑过去的一行 diff |
| S28 | infra + service（幻觉守门，A2360） | 真 `handle_memory()` 配一个**故意带旧干员/仓库缓存**的 store；真跑 `__init__.py` 读四个 `llm_tool` description；另走正常 `arknights_status` | ① 即使旧缓存非空，`operators_available is False` 且 `depot_available is False`；note 同时含「未接入」与「不要列举/推测」语义；② `AdviceOutcome` note 明确「未知=未知」且禁止补全；③ capture/status/analyze/roguelike 四个 description 都含「回答前先调用本工具、不得凭记忆」语义；④ roguelike 主 description 点名 `current_operators` 只能来自用户亲口说过的名字；⑤ status data 有非空 `source` / `data_freshness`。**不锁整句文案** | 没有机器可读的 availability 与工具调用约束时，模型会把 null/旧缓存当成「可推测的名单」，或凭训练记忆回答实时状态；用户无法分辨事实与编造 |
| S29 | service（截图提示 + 交付回归，A2360） | `_FakeRuntime` 返回合法 640×360 PNG；push 回 `submitted=True`；走真 `handle_capture()` 成功路径 | ① `to_entry_dict()['note']` 含「逐位核对」与「看不清就说」语义；② `outcome.ok/pushed` 与 `data.pushed` 仍为 True；③ `diagnostics.pushed/delivered` 仍为 True；④成功与 CaptureTimeout 失败路径都 push 一次、`ai_behavior=read` 且 visibility 含 `chat`。提示不得改变 `submitted → pushed → delivered`，双通道修复也不得删 push/chat | 加提示时若顺便重写结果组装，最容易把「图已上线」弄丢；另一方面，没有明确核对约束，模型会把看不清的龙门币/理智/材料数量补成一个貌似精确的数字 |
| S30 | infra（debug_trace 开关，A2360） | 真七个入口 + 共享 service 记录替身（只挡引导）；`arknights_neko_plugin.trace` 挂 handler；通过 `on_config_change(new_config=...)` 热更新 | ① `plugin.toml` 明确默认 false，且空配置的七入口各跑一遍，trace **零记录**；② 热打开：七入口每次至少新增一条 **INFO**（普通宿主 handler 不收 DEBUG），且本次 `_reply` 记录同时含入口工具名与 `outcome.ok=True`；③ 热关闭：无需重建插件，下一次 status 零新增。只扫字段语义，不锁标点/整句 | 开关若只在构造时读取，设置页改了永远不生效；若缺省输出，用户日志会被高频调试信息淹没；若只有入口没有 `_reply`，排障仍看不到成功/失败映射 |
| S31 | infra（trace 日志红线，A2360） | `_reply` 真载荷放图片 bytes、Windows 路径与未脱敏 boot error；另放一个 `__str__` / `__repr__` 都抛异常的对象 | ① debug_trace=false 时 `_reply` 正常返回 Ok，证明没有预先格式化大载荷；② 打开后记录存在，但图片标记字节与 hex 均扫不到，且能读到图片字节长度；③ 全日志扫不到 `[A-Za-z]:[\\/]`、路径用户名与 `_boot_error` 原始完整原文；④真入口注入 stage/concern 与表外干员：原文不出现，只留 `stage_len/stage_shaped/concern_present/unknown_count`（归一化不等于脱敏）；⑤真 `_push` 注入 text/data/url parts：只留 `part_count + part_types`，不留正文、字节、URL 或 text_lengths；⑥全部记录为 INFO、`exc_info` 为空、无 traceback，异常原文不出现；⑦ trace 不改变 `_reply` / status / push 结果 | 调试日志不是隐私豁免区：图片 base64/repr 会撑爆日志，绝对路径会带用户名与目录结构，原始引导异常可能含敏感路径；关闭时预拼字符串则让调试功能本身变成故障源 |


### 3.4.1 C 组：跨层可观测性（A2360）

> C1 在 `tests/test_contract.py`，走真 `MaaRuntime` / `MaaAdapter` 与 FakeMaaCore；C 是本轮新增
> 单例组。X01 的历史编号正则只认两位 W/A/R/P/X 编号，C1 由文末登记表与人工收集复核守住。

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| C1 | runtime.capture + trace | 完整假引擎到 LOADED，真连接事件到 READY，显式注入 `trace_enabled=lambda: True`；每次 capture 注入真实 `AsyncCallInfo(Screencap, ret=True)`；第二段 monkeypatch `_png_dimensions` 抛 `RuntimeError` | ① 成功记录含真实 `png_bytes`、默认样本 `width=8` / `height=6` 与数值型 `elapsed_ms`；② 返回字节与 FakeMaaCore 原始 PNG 完全相等；③ PNG 头解析器自身异常时第二次 capture 仍返回同一字节，且仍有 capture 记录。等待挂起调用用可观测条件，不用固定 sleep | 只记「截图成功」不足以定位空图、尺寸异常与慢截图；但诊断代码若放在主路径异常边界之外，一个 IHDR 解析 bug 就能把本已成功的截图变成失败，违背可观测性增强的本意 |


### 3.5 X 组：元用例（防"文档与代码漂移"）

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| X01 | infra | 读取本文件 `docs/02-test-plan.md` | 表格里出现的编号集合 `==` 收集器登记的编号集合；无多余、无缺失 | 文档说有 65 条，实际跑了 59 条，没人发现 |
| X02 | infra | 导入 `test_contract`/`test_service` 模块 | 模块内所有 `test_*` 可调用对象都已被登记（反之亦然）；编号无重复 | **上一版栽的正是这个**：`pytest` 能跑但脚本入口静默跳过 |
| X03 | infra | `ast` 解析 `companion/service.py` | ①其 `import` / `from ... import` 节点**不得**出现 `maa.wrapper` / `maa.provision` / `maa.runtime`；允许 `maa.errors` 与 `maa.adapter`（service 持有 adapter 的只读句柄）；②**全文不得出现 `get_image_bgr` 标识符**（`Name`/`Attribute` 节点都扫）——`AsstGetImageBgr` 保留但"禁上行"，用**静态不可达**达成，而不是靠删方法（留着它才能写"PNG 与裸像素字节不同、只有 PNG 过魔数"的对照测试） | 有人为图方便在业务层直接 `from ..maa.provision import KNOWN_RELEASES`，把供应链逻辑漏进业务层；或把裸 BGR 当 PNG 上行（图全坏且无魔数可查） |
| X04 | infra | `ast` 解析 `maa/adapter.py` | 所有 `EngineNotReady(state=...)` 的取值 ⊆ `{s.value for s in EngineState}`：字符串字面量、模块级常量（`STATE_ABSENT: Final[str] = "absent"`）、`EngineState.X` 三种写法都要**解析出来再比**；解析不出来（变量/`getattr`/f-string 拼的）判失败 | 已经出现过 `state="unloaded"`——异常类型完全正确，不会让任何用例红，只会让状态页显示一个不存在的阶段 |
| X05 | infra（接线层） | 真跑一遍 `__init__.py`（宿主 SDK 用 `tests/_fakesdk.py` 顶替），读 `@plugin_entry` / `@llm_tool` 留在函数上的 `__neko_decorators__` | 7 个入口逐个查：①`plugin_entry` 存在且 `id` 与表一致（id 漂移 = 宿主派发不到）；②声明的 `timeout` 与 `docs/01-architecture.md` §5.2 的预算一致且 ≤ 宿主上限 300；③**模型必须能主动调的四个**（capture / status / analyze / roguelike）必须有 `llm_tool`，且 `name` 与入口名一致、`description` 非空、`parameters` 是合法对象 schema（`type=="object"`、每个 property 的 `type` 在白名单内） | `arknights_status` 只有 `@plugin_entry`、**没有** `@llm_tool`：模型不知道有这个入口，用户问"引擎卡在哪"时手上没有可调的工具；而这个入口恰恰是唯一能看见 `state` / `last_error` / `boot_error` 的地方。更根本的是 `__neko_decorators__` 全仓只被写入、从未被断言 —— 少一个装饰器、id 写错、timeout 写成字符串，现有用例没有一条会红 |
| X06 | infra（接线层） | 同 X05 的加载方式；把 `plugin._service` 换成一个只记录入参的替身（**挡住引导**，否则会起真下载），再调 `arknights_roguelike_advice` | ①`current_operators="银灰,艾雅法拉"` → 恰好 `("银灰", "艾雅法拉")`；②**等价性**：同一个名单用 list 写与用字符串写，宿主可见的 `data` 完全相同；③边界：`"银灰, 艾雅法拉"`（带空格）→ 同样两个名字；`""` / `"   "` / `None` → 空名单（走"名单还空着"） | `__init__.py` 写的是 `tuple(current_operators or ())`：对字符串会逐**字符**迭代，`"银灰,艾雅法拉"` 变成 7 个元素（其中一个是逗号），2 个干员被说成"队伍里已经有 7 个干员喵"。schema 声明的是 `array`，但模型/手写 JSON 传逗号串是极常见的降级形态，入口必须容错 |

---

### 3.6 L 组：`tests/test_lifecycle.py` — 生命周期接线（复刻宿主三次 `asyncio.run`）

> **本节是补登记（A1920 复审 N5 连提三次"L01–L21 从未登记"）。** 这 22 条一直在跑
> （`python tests/test_lifecycle.py` → 22/22），但 §3 里没有表格，于是"文档说 105 条、
> 实际跑 171 条"这件事没人发现 —— 与 X01 存在的理由（"文档说有 65 条、实际 59 条"）是同一种病。
>
> **已知盲区（写在这里，不假装被机器守住）**：X01 的编号正则只认 `[WARPX]\d{2}`，
> X02 只校验 `test_contract` / `test_service` 两个模块 —— 所以 L 组的登记**全凭人工纪律**：
> 新增/改名 L 用例必须同时改本表与 §9 附录。放进正则会让 X01 立刻红（id 集合不等），
> 但那是**改元用例**的决定，不归本节。
>
> 为什么 L 组必须真跑接线层：`__init__.py` 的 `on_startup` / `_on_command_loop_start` /
> `on_shutdown` / `_read_config` / `_ensure_bootstrapped` 是本轮修复的 90%，而它们是
> **宿主**调的，S 组（只造 `__path__` 占位包）与 R 组（只压 runtime）都碰不到。
> 宿主 SDK 用 `tests/_fakesdk.py` 顶替，`maa.*` / `companion.*` 一律是磁盘上的真文件。

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| L01 | `__init__.py` startup | `FakeCtx` + `FakeConfig`，不装 `MaaRuntime` | ①`Ok` 且 `data.state == "absent"` / `service_ready is False`（如实报"还没起"）；②`_runtime` 仍 `None`；③钩子返回时循环里**没有**除自己以外的活任务 | 旧实现把引导起在 startup 钩子里：宿主把 `startup` 跑在一次性 `asyncio.run()` 里，钩子一返回就取消剩余任务 → 下载任务**必然在第一秒被取消**，落 `absent`+`cancelled` |
| L02 | startup 预算 | `FakeConfig.delay=0.1` | 钩子墙钟 **< 2s**；且 `config.dump` **真的被调过一次**（否则"什么都不做"也能过） | 钩子里做 I/O 直接吃宿主启动预算；而"一次都没读"会让配置永远是空表 |
| L03 | `_on_command_loop_start` | `_RuntimeFactory` 顶替 `MaaRuntime`，`_instant_fetcher` | ①`_runtime` / `_service` 都构造好；②`download_task` 非 None 且 `task.get_loop()` 就是当前循环；③**结构判据（主）**：钩子返回时 `download_task` **还没 done**（fetcher 卡在门控上，下载不可能结束）+ `bootstrap()` 确实被调过 —— 与机器快慢无关；④`_ensure_bootstrapped` 存在；⑤**宽松墙钟兜底** `< 2.0s`（只抓「真的阻塞了几秒」；0.5s 那档在并行负载下会假红，实测同一棵树 0.09~0.83s） | 引导点必须搬到常驻命令循环（`host.py:1571-1592`）；`asyncio.Lock` 的循环归属也靠这一跳 |
| L04 | 幂等 | 同上 | ①连调两次钩子 → `bootstrap` 计数 == 1、runtime 只 1 个；②新实例 + 10 个协程同一轮并发进兜底引导 → 仍只 1 个 | 闸若写在第一个 `await` 之后，两个协程各构造一个 runtime、各持一把 `asyncio.Lock` → 双下载 |
| L05 | 入口不阻塞 | 下载卡在门控 fetcher | ①下载中调 `arknights_capture` **< 0.2s** 返回 `Err`，文案带进度/状态（措辞归 S 组）；②不调钩子的新实例直接调 `arknights_status` 也能起引导（懒引导兜底） | 入口一旦等下载，280s 预算必被打穿；懒引导兜底保证"钩子哪天被改名"不会让插件变成哑巴 |
| L06 | 三代循环 | loop1=`startup`、loop2=钩子+5 个 entry、loop3=`shutdown` | ①三段都不抛；②loop2 里 `state == "ready"`、5 个 entry 都拿到 Result；③`adapter.stats().loop_binds == 1` | 跨循环复用 `asyncio.Lock`/`Task` 是这一版最容易踩的坑（`Event loop is closed`）；loop_binds>1 说明有人在反复重绑 |
| L07 | 自动连接 | 门控 fetcher + fake lib | ①收敛后 `state == "ready"`；②`connect` 恰好 1 次且 `force is False`；③fake lib 的 `AsstAsyncConnect` 计数也是 1（交叉校验）；④驱动协程正常结束 | "下完了却永远不连"（A1898 ⑦ 的另一半）；`force` 若在启动期使用，每次热重载都白断一次链 |
| L08 | repair 共存 | 下载中调 `arknights_engine_repair(clean=False)` | ①repair 确实换了下载任务；②钩子起的驱动协程**没有一个是 cancelled**；③`connect` **恰 1 次**；④终态 `loaded` | 驱动协程若 `await` 下载任务，repair 的 `task.cancel()` 会把 `CancelledError` 抛进驱动 → "插件自己取消自己"，用户看到"修好了但永远不连" |
| L09 | 关停预算 | `destroy` 故意 sleep 10s | `on_shutdown` 墙钟 **< 1.0s** 且返回 `Ok`；超时后走 `destroy_nowait` 兜底 | 宿主 per-plugin 优雅关停预算只有 1.5s，超时直接 `terminate()`：C 线程连同回调被扔给进程退出 |
| L10 | 跨循环取消 | 下载任务属于**已关闭的循环** | ①`cancel_download()` 一个异常都不抛；②`state == "absent"`、`download_task is None`；③`grace` 默认仍是 5.0 | 上一代循环里 `task.cancel()` 会撞 `Event loop is closed`（`RuntimeError`），一条取消把整个关停路径打挂 |
| L11 | 取消清理 | 取消后分时抽样 | ①`.unpacking-*` / `.old-*` **立刻**清空；②`.part` 允许"至多一个"（worker 可能持有句柄）；③worker 收尾后 `*.part` / `*.lock` 必须 0 | 三类残留的时间语义不同，混成一句断言要么假红要么放过真残留；`.part` 残留会让下次误判"可续传" |
| L12 | 配置形态 | `FakeConfig` 两种 payload | `{"arknights": {...}}` 与平铺都读到 `adb_address` / `max_inline_image_mb`；A2360 增补 `debug_trace=True/False` 两态，证明新键进白名单且布尔值不丢；非白名单键（`resource_dir` 等）一个都不进来 | 宿主 deep_merge 之后业务键落在**顶层**，只认 `[arknights]` 段会让用户配置整体读空；漏加新键则 trace 热更新永远没有输入 |
| L13 | 解压期取消 | 取消落在 `state == VERIFIED` | ①前置真的到 `verified`；②取消后 `absent`；③`last_error` 是 `download_failed` + `kind=cancelled`；④`engine_root` 没被建出来 | "取消"不是"失败"：落 `failed` 会让状态页标红、并让"再点一次修复"看起来像重试一个坏引擎 |
| L14 | 取消后自愈 | 同上 + 再 `bootstrap()` | ①`absent` 且任务为 None；②`kind == cancelled`；③再 `bootstrap()` 返回 `DOWNLOADING` 且任务是**新对象**；④暂存目录立刻空 | 失败态/取消态"粘住"= 用户只能重装插件 |
| L15 | 钩子不等引导 | fake `bootstrap` 睡 2s | ①**结构判据（主）**：驱动协程**仍在跑** + `bootstrap` 至少被调 1 次；②`_runtime` 已构造；③**宽松墙钟兜底** `< 1.5s`（fake bootstrap 睡 2s，所以 1.5s 仍是「没等它」的判据，但不再跟调度抖动抢毫秒） | 钩子 await 引导 = 把几分钟的下载塞进宿主启动预算（L03 的另一面） |
| L16 | 引导失败可重试 | 让 `CompanionService`/`MaaRuntime` 连续构造失败 | ①第一次业务入口回 `Err`；②`_booted is False` **且** `_runtime is None`（闸回退 + 半成品清掉）；③故障中 `arknights_status` 仍 `Ok` 且 `service_ready is False`；④修好后 status 回正常快照；⑤两个类各构造 3 次 | "先关闸、失败再开"写反（关了就不管）→ 一次偶发 OSError 就把插件固化成"永远不再重试"，之后每个入口只说"引擎还没准备好" |
| L17 | 装载超时/单飞 | fake lib 的 `create_instance` 慢/抛 | ①`load_timeout=0.2` + 慢 0.6s → **不落 `failed`**；②装载中 `bootstrap(force=True)` 不产生第二条 `maa-load`；③立刻抛 `EngineLoadFailed` 时状态与归因正确；④"晚到的失败"不许抹掉成功；⑤`wait_load_settled` 三态；⑥`unpacked + load_inflight` 时驱动协程不许退出 | 装载超时只是"放弃等待"，线程还在跑；把它当失败 → 用户在引擎其实已装好时被要求重下 295 MB；两条装载线程并发 = 两次 `AsstLoadResource` 打同一个目录 |
| L18 | 配置热更新 | `FakeConfig` 刻意**留在旧 payload** | ①钩子回 `Ok`；②`_config["adb_address"]` 已是新值且 `dump()` 次数不变；③派生字段（`_verbose_now` / `_configured_inline_bytes`）跟着变；④`_config_ready` 不被复位；⑤`reconnect` 真的把新地址交给 runtime | 旧实现只在 `startup` 读一次配置 → 设置页改了 `adb_address` 之后"改了没用"；而"再 dump 一次"在失败时会拿 `{}` 把整份配置清空 |
| L19 | `last_stage` 端到端 | `_MemStore`（Result 型 KV） | ①分析前 `last_stage is None`；②分析 `1-7` 成功；③`arknights_memory` 读得回来；④store 里**真的写了**；⑤`operators_cache` / `depot_cache` 仍是 `None` | 读点在、写点缺失（`_StoreBridge.set` 定义了却零调用）→ 记忆恒 `null`，而入口描述还宣称"汇总已缓存" |
| L20 | startup 读配置失败 | `FakeConfig.error=TimeoutError` | ①钩子 `Ok`、`_config_ready is False`、`_config` 仍是初始空表、`dump` 试过 1 次；②修好后下一次入口重读成功；③"重读"失败时旧值保持、`_config_ready` 仍 `False` | 读失败被置成 `ready=True` 之后 `_boot_steps` 再也不会重读 → `{}` 被固化成"用户什么都没配"（`adb_address` 变空、重连回"没告诉我地址"） |
| L21 | upload 接线 | 真 `_upload_image` + `FakeCtx.images`（keyword-only `mime`） | ①假实现自己也拒绝位置传参（前置自检）；②`_upload_image` 只关键字传 `mime`，且下发 `UPLOAD_TIMEOUT`；③宿主返回的 part 被原样交出 | 位置传参在真宿主是 `TypeError` → 被 `_try_upload` 吞成"上传失败" → **每次大图都静默落盘**，文案永远"我先存到缓存目录了喵" |
| L22 | `config_change` 守门 | `FakeConfig` 有旧值；四种"Mapping 但过滤后为空"的载荷 | ①四种空载荷（`{}` / `{"arknights": {}}` / 只有白名单外键 / 白名单键但值为 `None`）→ 全部 `Ok` + `applied is False` + `_config` 逐键不变 + `_config_ready is True` + `dump()` 次数不变；②反向对照：只给**一个**白名单键 → 必须真的应用（守门不许过宽）；③边界：本来就没配置（`_config == {}`）→ 空载荷不必被挡，但不许凭空造键、`_config_ready` 不倒退 | `_config_from_dump()` 是唯一能把"宿主递来的映射"变成空表的地方，而空表落到 `self._config = incoming` 就是把用户全部设置清空（深合并语义下"用户清空所有项"不会表现为空表）。L18 只压了"载荷有键"与"`new_config` 不是 Mapping"，**中间这条分支一直没人走**（A1920 N4） |

---

### 3.7 P 组：`tests/test_contract.py` — `maa/provision.py` 的攻击面（离线）

> 来源：`docs/03-engine-provisioning.md` §6 的 A/B/C 三组（云安给出 60+ 条，他本人已用伪造 opener 跑通 29 条断言）。
> 编号按"文档追加顺序"排在 §3.7，**不重排既有 §3.1–§3.5**，以免引用漂移。
> **硬约束：全部离线**——`io.BytesIO` 伪造 opener / `file://` / 本地 `http.server`；
> 任何用例触碰真实 GitHub 即视为违规（`KNOWN_RELEASES` 的哈希是发版时人工固化的常量，运行时调 API 是**错误行为**，不能写成合法路径）。
> 被测对象是 `provision` 的**模块级公开函数**，不需要构造 `MaaRuntime`：
> `verify_sha256(path, expected) -> bool`、`safe_extract(archive, dest, *, policy=None) -> ExtractResult`、
> `atomic_download(url, dest, expected_sha256, *, expected_size=None, allow_reuse=True, use_env_proxy=False, timeout=30, on_progress=None, cancel=None) -> Path`。

**一条用例覆盖 N 个变体**：A1 的 14 个恶意条目名用**表驱动**在一条用例里跑完（每条断言独立、失败时报出具体变体名）。
这样注册表仍是"一条用例 = 一个函数"，但覆盖不缩水。

| 编号 | 所属模块 | 前置桩 | 断言要点 | 对应的真实故障 |
|---|---|---|---|---|
| P01 | provision | 14 个恶意条目名表：`../evil.txt`、`../../evil.txt`、`a/../../evil.txt`、`..\..\evil.txt`（反斜杠）、`/etc/cron.d/x`、`\\server\share\x`（UNC）、`C:\Windows\evil.dll`、`C:evil.txt`、`file.txt:evil`（NTFS ADS）、`CON`、`NUL.txt`、`aux `（尾空格）、`a.`（尾点）、`a<b>.txt`；**另加两条"排除前缀也不吃穿越"**：`resource/../../evil.dll`、`externals/../../evil.dll` | 每个变体①被拒绝；②**`dest` 之外不存在任何新文件**（在 `dest` 外预置哨兵文件，断言 `dest` 父目录的文件集合**完全不变**）；③`externals/../../evil.dll` **必须在路径校验阶段就失败**，不能被排除逻辑静默跳过（否则这个攻击样本永远看不见）；④**清空对照**：显式传 `ExtractPolicy(exclude_prefixes=(), exclude_globs=())`（等于拆掉黑名单）后，`resource/../../evil.dll` **仍然必须被拒** | 只看"抛没抛异常"会漏掉"先写后校验"的实现；写过一次就已经落地了。④ 是唯一能证明"黑名单不是安全边界"的断言——没有它，将来没人拦得住有人把白名单换回黑名单 |
| P02 | provision | 手写 `ZipInfo`，`external_attr = (0o120755 << 16)`，内容 `../../etc/passwd` | 拒绝；`dest` 外无新文件；**不得**在 POSIX 上真的创建符号链接 | 符号链接条目是 zip slip 的变体：解压后路径合法但指向外面 |
| P03 | provision | 加密条目（把 `flag_bits` 的加密位置 1，或用 `pyzipper` 造样本） | 拒绝（不能"跳过但继续"）；`skipped` 里不得混入加密条目当正常跳过 | 加密条目读不出内容，静默跳过会得到残缺引擎 |
| P04 | provision | 1 MiB 压缩 → 100 MiB 零字节 | 压缩比/解压总量上限触发；拒绝；磁盘未被打满 | zip bomb 在写盘阶段才爆炸 |
| P05 | provision | 20 万个空条目 | 条目数上限触发；拒绝且**不创建 20 万个文件** | 条目数攻击（inode 耗尽） |
| P06 | provision | 篡改中央目录 `info.file_size` 使其小于实际流 | 写出阶段二次计数触发 `SIZE_DRIFT`；拒绝；无残留 | 只信中央目录声明的大小 = 磁盘可被打爆 |
| P07 | provision | ①正常包但删掉 `MaaCore.dll`；②`MaaCore.dll` 出现两份 | 均拒绝；且抛出的异常**必须能被 `runtime` 的 `except` 接住**并译成布局类错误（具体类名待 §1.2.1 收口，`TODO`） | 解出"看起来完整"的目录，加载阶段才炸 |
| P08 | provision | 正常包（核心库 + 依赖 + `resource/` 子树） | 解压后逐条目 `hashlib` 比对与包内一致；POSIX 上可执行位保留（Windows 跳过该断言） | 内容被截断/权限丢失 → 加载或读资源失败 |
| P09 | provision | `dest` 已存在且**非空** | 拒绝（不静默合并）；抛出的异常必须能被上层 `except` 接住（类名待 §1.2.1 收口，`TODO`） | **云安自测踩到**：`mkdir(exist_ok=False)` 抛的是 `FileExistsError`，上层接不住 → 冒成 500 |
| P10 | provision | **v1.2 真实包结构口径**（10 条目，无 `MAA/` 包裹层）：`MaaCore.dll`、`opencv_world4.dll`、`onnxruntime.dll`、`MAA.exe`、`MAA.pdb`、`README.md`、`resource/tasks.json`、`resource/template/x.png`、`externals/PresentationCore.dll`、`externals/System.Runtime.dll` | `selected == 6`（3 个 DLL + 2 个 resource + `README.md`）；`excluded == 4`（`externals/**` ×2 + `MAA.exe` + `MAA.pdb`）；`skipped == 0`；`core_lib == dest/MaaCore.dll`；`resource/template/x.png` 存在（子目录递归放行）；**`README.md` 必须存在**——这是"根目录放行"策略的**已知后果**，写断言是为了**防止未来有人把白名单换成黑名单**（顺带一变体：`externals/` 放 500 个条目 → `excluded == 500` 且一个都不在 `selected` 里，防计数口径写错导致磁盘悄悄变大） | 两个方向的错：漏解依赖 DLL（引擎起不来）/ 多解 GUI 运行时（死重量 + 攻击面）；计数口径错则"排除了"只是嘴上说 |
| P11 | provision | `MaaCore.dll` + `resource/../../evil.dll` + `externals/../../evil.dll` | 全部拒绝（`kind=UNSAFE_MEMBER`）；`dest` 外无新文件；**清空 `exclude_prefixes`/`exclude_globs` 后仍拒绝** | **证明白名单/黑名单都不能替代路径校验**——这是最容易写错的一条 |
| P12 | provision | ①0 个核心库；②**歧义**：`MaaCore.dll` 与 `bin/MaaCore.dll` 同时存在；③缺 `resource/`；④`bin/` 兜底：`MAA.exe` + `bin/MaaCore.dll` + `bin/opencv_world4.dll` + `resource/a.json` | ①②③ 拒绝（分别 `EngineLayoutInvalid` / `EngineLayoutInvalid` / `ResourceMissing`）；④ `core_lib` 指向 `bin/MaaCore.dll`、`selected == 3`、`excluded == 1`、`resource/a.json` 存在 | 多核心库 = 不确定加载哪个（版本混淆攻击面）；0 个 = 必然加载失败却报成"资源缺失"。**注**：架构 A11 曾把"核心库在根目录"记作已知退化行为，安全 v1.2 实核真实包**就是根目录并列**，故根目录是正常布局（见 §7.4 改判） |
| P13 | provision | 真值表 7 条：正确哈希 / 带 `sha256:` 前缀 / 大写 hex / 改一字节 / 截断 / 空 `expected` / 文件不存在 | 前三者 `True`；后四者 `False`；**全程不抛异常**（这是契约：失败用返回值表达） | 抛异常会让调用方把"校验失败"当"程序错误"，走上不同降级路径 |
| P14 | provision | 5 MB 文件，spy 记录 `read(n)` 调用 | 读取分块（`read` 次数 > 1，单次 `n <= 1 MiB`）；不一次性读入内存 | 295 MB 全量读入 → 宿主内存峰值翻倍 |
| P15 | provision | 伪造 opener 返回完整内容 + 正确哈希 | `dest` 存在且哈希正确；**`.part` 不存在、`.lock` 不存在**（清理只有一个出口） | 残留 `.part` 会在下次被误认为"半成品可续" |
| P16 | provision | 伪造 opener 返回内容与 `expected_sha256` 不符 | 抛 `HashMismatch`；**`dest` 与 `.part` 都不存在** | 坏包留在盘上 = 下次直接复用（最关键的一条） |
| P17 | provision | ①半包 EOF；②给 `expected_size + 1` 字节；③`Content-Length` 不符；④200 但返回 HTML 错误页 | 均失败；均无残留；②③ 断言**早停**（写出字节数 ≤ `expected_size`） | 服务器返回 200 + 错误页是最常见的"看起来成功" |
| P18 | provision | ①302 跳到 `http://`；②302 跳到 `evil.example.com` | 均拒绝（`REJECTED_SCHEME` / 非白名单 host）；**不跟随** | 允许 https→http 降级 = 传输通道可被降级攻击 |
| P19 | provision | ①写盘时 `OSError(ENOSPC)`；②写一半 `KeyboardInterrupt` | 均无残留（`dest`/`.part` 都不存在） | **必须 `except BaseException`**：只写 `except Exception` 会漏掉 `KeyboardInterrupt` |
| P20 | provision | 两个线程（或进程）同时 `atomic_download` 同一 `dest` | 只有一次真正下载（另一线程等锁或失败）；最终 `dest` 哈希正确；**内容不交错** | 双写同一 `.part` → 交错内容，哈希当然对不上，但用户看到的是"下载随机失败" |
| P21 | provision | 预置一个 mtime 为 1 小时前的 `.lock` | 能自愈（判定陈旧 → 接管）；最终成功 | 一次崩溃留下永久锁 → 插件永远下载不了 |
| P22 | provision | ①`dest` 已存在且哈希正确；②已存在但哈希错 | ① **opener 一次都没被调用**（spy 计数 == 0）；② 删除并重新下载（不是直接复用） | 只判"文件存在"就复用 = 把被替换的引擎当合法 |
| P23 | provision | ①`http://` URL；②非白名单 host；③`expected_sha256` 长度/字符非法 | 立即抛；**零 HTTP 请求**（spy 计数 == 0） | 参数校验放在发请求之后 = 先泄露一次请求 |
| P24 | provision | 设 `HTTPS_PROXY=http://127.0.0.1:1`（死代理），`use_env_proxy=False`（默认） | 仍成功（证明默认不走环境代理） | 用户机器上的代理会把请求导向第三方 |
| P25 | provision | ①`cancel` 已置位；②未置位 | ① 失败且**无 `dest`/`.part`/`.lock` 残留**，且上层拿到的 `kind == "cancelled"`（**不是 `network`**——主理人定了"取消在文案上叫'已暂停'"，kind 落成 `network` 用户会看到"网络错误"）；② 正常完成（不误取消） | 取消路径漏清理 → 残留半包；kind 归类错 → 用户对着"网络错误"反复重试一个自己取消掉的操作 |
| P26 | provision | 3 MB payload，`on_progress` 回调 | 至少调用 1 次；最后一次 `downloaded == total`；**回调自身抛异常时 `.part` 仍被删除** | 进度回调是 UI 注入的，它出错不能污染清理路径 |
| P27 | provision | 检查 `KNOWN_RELEASES` 每一项 | 每项 `sha256` 是 64 位小写 hex、`size_bytes > 0`、`url` 是**tag 固定**形式（含 `releases/download/v{version}/`）、**不含 `releases/latest`**；平台键在支持矩阵内 | `releases/latest` 的资产集合会变；哈希与 URL 必须是发版时固化的常量 |
| P28 | provision | 异步包装：`await` 中被 `task.cancel()` | `cancel` event 已置位；工作线程收尾后 `.part` 不存在 | 协程返回了但线程还在写盘 → 下次启动读到半个文件 |
| P29 | provision | Windows 8.3 短名 / POSIX 父目录软链作为 `dest` 的别名 | `ExtractResult.dest`、`core_lib`、`resource_dir` 均为 resolved 绝对路径且相对关系一致 | 短名与长名、软链与真实路径混用 → 路径比较及诊断形态不一致 |
| P30 | provision | 归档 = `MaaCore.dll` + `resource/a.json` + 5 个 `externals/**` 坏名字（`CON`、`aux `、`a.`、`b<c>.txt`、`deep/CON.dll`）；另跑纯函数 `_long_path_hint` 四分支 | ①解压**成功**、`selected == 2`、`excluded == 5`、这 5 个名字**没有落盘**、核心库在；②`_long_path_hint`：`winerror=206`+短路径 → 含 `206` 且**不含**"字符"；`len(path)≥230` → 含实际字符数；`winerror=3`+短路径 → `""`；`os.name != "nt"` → `""`（后者靠临时改 `os.name`，窗口只包一次纯函数调用） | 官方包里 `externals/`（.NET/WPF 运行时，只有 MAA.exe 需要）确实存在 `CON` / `aux ` / `a.` 这类名字。把"保留名/尾点"这些**只在落盘时才有意义**的规则套到被排除条目上，唯一结果是**把真实上游包判成安全事件**：用户看到"疑似攻击、别用"，重下换镜像全都没用。而 `winerror=3`（`ERROR_PATH_NOT_FOUND`）当长路径报，会输出"目标路径 8 字符，接近 260 上限"这种自相矛盾的提示 |
| P31 | provision | `resource/CON.json` + 正常 `MaaCore.dll` / `resource/config.json` | 仍抛 `EngineUnpackFailed` 且 `kind is UNSAFE_MEMBER`；dest 外零新增；失败后解压目录不存在 | 为了让官方包能装而把严格档整个拆掉：`resource/CON.json` 落盘后 Windows 会规范成 `CON`（设备名），两个不同条目绕成同一落点 = 一条"覆盖任意已存在文件"的路。宽松只能放宽 `externals/**`（从不落盘），不能放宽 `resource/**` |
| P32 | provision | `externals/../../evil.dll` + 正常条目 | ①仍抛 `EngineUnpackFailed`、`kind is UNSAFE_MEMBER`；②**拒绝理由可辨**：`detail`（或 `member`）含 `..`；③dest 外零新增；④顺带钉住 `EXCLUDED_PREFIXES == ("externals",)`（本条样本依赖它仍被排除） | 与 P01 的分工：P01 已断"被拒 + kind"，本条断**拒的理由**。否则拒绝可能来自严格档（保留名/尾点），将来谁再放宽一次严格档，这条攻击就从"被拒"悄悄变成"被排除跳过"，而 `kind` 看起来一模一样 —— `detail` 是唯一能区分两个来源的东西。**P11 不改**（它守"路径校验排在最前"） |
| P33 | provision（代理） | `inspect.signature` 读两层默认值；把 **`maa.runtime.atomic_download`**（不是 `provision.atomic_download`）换成记录器，再调 `_fetch_default` 看真的转发了什么 | ①`provision.atomic_download` 的 `use_env_proxy` 默认 `False`；②`MaaRuntime.__init__` 的默认 `True`；③默认 runtime 转发 `True`、`MaaRuntime(use_env_proxy=False)` 转发 `False` | 两个方向都错都会有用户可见后果：产品层不尊重环境代理 → 公司网/机场用户"配了代理却连不上"；基元层跟着翻成 `True` → **P24 守的"环境代理默认被忽略"悄悄失效**，而它是"别在库里偷用环境变量"的唯一守卫。另：runtime 是 `from .provision import atomic_download` 的**绑名导入**，patch 定义处完全无效（会表现成"记录为空"，极易误判成"透传没实现"） |


## 4. 变异清单（验收"测试有牙"的唯一标准）

做法：对 `maa/`、`companion/` 打一个临时补丁 → 跑 `python tests/_runner.py` → 必须**非零退出**且
指定编号的用例变红 → 还原。51 条全部满足才算过（§6.3 给零依赖实现）。

> **变异只随新用例增加，不随心情增加**：主理人先定"99 条 / 42 变异已经够了，不要再扩"；
> 后来他自己改判"前两个缺口必须补"（只读白名单 + 魔数落盘），用例 99 → 104
> （**当轮**数字；X04 补齐后总数为 **105**），
> 于是**配套变异也必须 46 → 51**（M47–M51）。除此之外一条不加：
> **没有配对变异能杀掉它，就不算真断言**——这是本计划对"加用例"的唯一门槛。

| # | 变异 | 期望变红的用例编号 |
|---|---|---|
| M01 | `_resource_root()` 返回 `resource` 本体而非父目录 | W01, W02, R19 |
| M02 | 缓冲数组 `c_ubyte` → `c_byte` | W04, W03 |
| M03 | `bytes(buf[:got])` → `bytes(buf)`（忽略 `got`） | W03, W19 |
| M04 | 哨兵判定挪到 `0 < got <= buff_size` **之后** | **W07, W08**（原写 W05/W10，实测选错，见 §4.1） |
| M05 | 删除 `got > buffer_size` 的防御分支 | W20 |
| M06 | 去掉 `MAX_IMAGE_BUFFER_BYTES` 夹逼 | W09 —— **单点等价变异**，必须两处一起拆（M06b），见 §4.1 |
| M07 | 重试次数 `IMAGE_RETRY_MAX + 1` | W08 |
| M08 | 删除 `got == 0` 分支（并入成功路径） | W10 |
| M09 | `AsstGetImage.restype` 写成 `c_size_t` 或 `c_int` | W14 —— `c_size_t` 在 64 位平台**等价**（M09 存活），真截断要用 `c_uint32`（M09b），见 §4.1 |
| M10 | 空句柄不预检，直接调 `AsstGetImage` | W11 |
| M11 | `AsstSetUserDir` 与 `AsstLoadResource` 调用顺序互换 | R19 |
| M12 | adapter 事件入队改用 `loop.call_soon`（非 threadsafe） | A01, A02 |
| M13 | `Connected` 到达即刻 return | A03, A04 |
| M14 | 删除 `ResolutionError` 分支 | A05 |
| M15 | 忽略 `AsyncCallInfo.details.ret is True` | A06 |
| M16 | 写 `last_error` 前不比对 `seq` | A11 |
| M17 | `start()` 不 `drain` 旧事件 | A14, A12 |
| M18 | 取消/超时后不标记 stuck、不解除 orphan 记账 | A10 |
| M19 | 哈希不匹配时不删坏文件 | R01 |
| M20 | 不解校验和就 rename 到最终目录 | R02, R10 |
| M21 | 解压不校验成员路径 | R03 |
| M22 | 去掉 bootstrap 的 in-flight 复用 | R05 |
| M23 | 产物落到 `plugin_dir` 而不是 `data_path("maa")` | R07 |
| M24 | 文案表里任一枚举映射到兜底文案 | S01 |
| M25 | `parts` 里用文本路径代替 image part | S05 |
| M26 | 完整性降级为"只校验 size"时不写标记字段（静默降级，见 §1.1 结论 3） | R01, R04 |
| M27 | `digest` 缺失时跳过校验（改成“无哈希就不校验”） | R11 |
| M28 | `bootstrap()` 缺引擎时**不**起后台任务、直接返回 `ABSENT`（"默认不下载"的老毛病） | R12 |
| M29 | `purge()` 只删归档不删解压产物 | R14 |
| M30 | `RuntimeLayout.resolve()` 只搜 `engine_root/` 一层 | R15 |
| M31 | 禁止迁移不抛 `EngineNotReady`（静默 return 当前 state） | R16 |
| M32 | 文案表里把 `ai_behavior` 统一写成 `respond` | S04 |
| M33 | `on_startup` 里直接 `push_message`（不当成钩子限制） | S11 |
| M34 | `safe_extract` 只做白名单、去掉成员路径校验 | P01, P02, P11 |
| M35 | 校验失败不删 `dest` / `.part` | P16 —— 实现里有两处删除（下载前预清 + 哈希不符兜底），**单点拆任一处都是等价变异**，要双拆（M35c），见 §4.1 |
| M36 | 复用只判 `dest.exists()`、不复核哈希 | P22 |
| M37 | 允许 http 或跟随跨 host 重定向 | P18, P23 |
| M38 | `atomic_download` 去掉 `.lock` 互斥 | P20 |
| M39 | 清理写成 `except Exception`（漏掉 `KeyboardInterrupt`） | P19 |
| M40 | `ExtractResult` 不记 `skipped` / `skipped_sample` | P10 |
| M41 | `on_progress` 回调异常打断 `finally` 清理 | P26 |
| M42 | `provision.py` 遇错直接 `raise RuntimeError(...)`（或用裸 `BaseException` 子类糊过去），不包装成那四个类之一 | R17, P16, P19 |
| M43 | `bootstrap()` 在 `on_startup` 里 `await` 到下载完成 | R12, R16 |
| M44 | `provision.py` 内自定义一个新异常类（如 `class _Bomb(Exception)`） | R17 |
| M45 | `service.py` 直接 `from ..maa.provision import KNOWN_RELEASES` | X03 |
| M46 | `_COPY[ENGINE_UNPACK_FAILED].variants` 的三个 `kind` 指向**同一份** `ErrorCopy`（分档只写在文档里，代码没真分） | S04 |
| M47 | adapter 的第一层白名单删掉（只剩 runtime 那一层），或改成"先 `AsstAppendTask` 再检查" | W26 |
| M48 | `READONLY_TASK_TYPES` 里补进 `Infrast`（或 `Debug` 放行任意 `mode`） | W26, W27 |
| M49 | `TaskNotAllowed` 的文案改成"任务执行失败喵，再试一次吧" | S12 |
| M50 | `CaptureFormatUnexpected` 分支里加"二次编码兜底"（`cv2.imdecode` → `imencode`），或丢弃原始字节只报长度 | A15 |
| M51 | `execute_automation` 改成真的 `await self._adapter.run_task(...)` | S13 |

### 4.1 验牙实况（`tests/_mut_matrix.py`，进程内改源码、不动仓库里的 `maa/`）

跑法：`python tests/_mut_matrix.py`（`--list` 看登记表，`M02 M31` 只跑指定几条）。
每条变异都会重建整条 `errors → wrapper → provision → adapter → runtime` 链（只换一个模块
会让另一层继续引用旧对象，出现"假存活"）。

| 轮次 | 结果 |
|---|---|
| 第一轮（A 组，`_mut_a.py`） | 9 条 / 杀 9 |
| 第一轮（R 组，`_mut_r.py`） | 4 条 / 杀 4 |
| 第一轮（P 组，`_mut_p.py`） | 4 条 / 杀 4 |
| 矩阵（`_mut_matrix.py`） | **26 条 / 杀 22 / 存活 4 / 坏变异 0** |
| S 组（`_mut_s.py`，副本树上跑） | **9 条 / 杀 8**；唯一不杀的 M-S4 是等价变异（见下） |
| 合计已验 | **52 条**，其中 5 条被判定为**等价变异 / 弱变异**（不是"用例没牙"） |

**4 条存活全是"隐藏的等价变异"**——实现里有**两道独立防线**，拆一道另一道仍然拦得住：

| 存活 | 为什么等价 | 配对的双拆变异（已杀） |
|---|---|---|
| M06 去掉字节上限夹逼 | 倍增循环里还有 `size * 2 > max` 的预算判定，会提前 `no_budget_to_grow` | **M06b**（两处一起拆）→ W09 红 |
| M09 `restype` 改 `c_size_t` | 64 位平台上 `c_size_t == c_uint64`，同宽同符号 | **M09b**（`c_uint32`）→ W14 红 |
| M35 哈希不符时不删目标 | 下载前的"预清旧归档"已经删过一遍 | **M35c**（两处一起拆）→ P16 红 |
| M35b 下载前不预清 | 哈希不符分支里还会再删一次 | 同上 |

**M04 的受害用例在文档里写错了**：W05 的哨兵刻意落在 `(0, buffer]` 内（12345），
"哨兵先判"和"哨兵后判"两种顺序走**同一个分支**，所以 W05 不可能变红；W10 的 `got == 0`
根本到不了哨兵判定。这个变异真正改掉的行为是"不再倍增重试"，所以受害用例改为
**W07/W08**（实测两条都红）。

**S 组唯一不杀的**（`_mut_s.py`，每条都在副本树上跑）：

| 变异 | 判定 | 依据 |
|---|---|---|
| M-S4 把 `BAD_ARCHIVE` 的**主句**改成与 `UNSAFE_MEMBER` 同文 | **弱变异（等价）**，不是用例没牙 | S01 的唯一性口径是 `(text, hint)` **对**：M-S4 只同文，`hint` 仍是"换官方 Release 包重下" vs "这是安全事件…"，所以对仍不同。**这一档已由 M-S6 覆盖**（整条 `ErrorCopy` 指向同一份，实测杀 S01/S02/S04/S10） |

**M-S7 的锚点漂移已修**：原来的锚点是 `_PATH_FOLD.sub("<path>", …)`，实现把折叠抽成
`_fold_paths(collapsed)` 之后锚点就找不到了（"验牙脚本自己在悄悄失效"和"规则是死代码"
是同一类事故）。现在锚点改成 `folded = _fold_paths(collapsed)` → `folded = collapsed`，
即 **恒等基线**：折叠函数还在、但不折任何东西。这条变异**精确杀 S08**（12/13），
并且它同时守住两件事 —— 实现不许"退化成什么都不折"，检测器不许窄到"只看整 token 相等"。

新增两条配套变异（都在 S08 上）：

| 变异 | 改了什么 | 被杀于 |
|---|---|---|
| **M-S8b** | `_fold_paths` 直接 `return ""`（折成"整段丢弃"：泄漏没了，诊断词也没了） | S08 —— 反向锁 `assert "refused" in …` 与"引用段不许为空"两条同时报红 |
| **M-S8c** | 删掉凭据参数那一行（`sig=` / `sv=` / `token=` 不再折） | S08 —— 只有**裸查询串**样本（`token=SECRET` / `?sv=…&sig=…`）会红；只放完整 URL 的断言对这条变异是瞎的 |

> **`tests/_green_s.py` 已删除**。它是上一轮用来证明"补完 4 处缺口后 13/13 可达"的临时脚本，
> 缺口补完后它每个锚点都指向旧实现 —— 留在仓库里只会是一个**一跑就 AssertionError 的死工具**。
> 它当时的结论（"13/13 是可达的，红的不是断言过严"）已被正式实现取代，不需要再留一份副本。

### 4.2 这一轮揪出的 4 处"假绿"（用例已修，实现未动）

| 位置 | 假绿形态 | 修法 |
|---|---|---|
| `_tmpdir()` | `with` 出口就删目录 → `assert not dest.exists()` **恒真**（P15/P16/P17/P19/P20/P21/P22/P25/P26 的"失败路径无残留"全部是空断言） | 改成**进程退出才删**（`atexit`），`with` 之后 `dest.exists()` 才有对象可断言 |
| P16 变体 | 同上（旧包是否被删从来没被检查过） | 依赖上面那条修好后自然有牙 |
| W20 | 没传 `buffer_size` → 初始 64MB 缓冲先撞"预算超限"，`got > size` 分支**一次没跑到**（M05 因此存活） | 传 `buffer_size=cap`，并断言 `detail.reason == "returned_more_than_buffer"` |
| P10 | 样本里没有"正常但不在白名单"的条目 → `skipped == 0` **恒真**（M40 因此存活） | 加一条 `lang/zh-CN.txt`，断 `skipped == 1` 且 `skipped_sample == ("lang/zh-CN.txt",)` |

**P04 的加严**（对应"安全用例必须先证明样本具备攻击特征"这条通用规矩）：
原来只断 `kind is LIMIT_EXCEEDED`，而**四条上限分支共用这一个 kind** —— 压缩比判据被拆掉
也照样绿。现在：① 先算样本自身压缩比 > `MAX_COMPRESSION_RATIO`；② 再断言声明的量没越
单文件/总量两条线；③ 断 `detail` 里出现"压缩比"；④ 加一份**同声明体积、不可压缩**的对照组
必须解压成功。变异 `M-P4`（拆掉比值判据）实测红。

### 4.3 第 5 类"假绿"：**写了规则但它是死的**（`re.VERBOSE` 注释吞行）

比"断言恒真"更隐蔽的一种：**断言没问题、实现也写了，但那条规则从未生效**。

实测（`companion/service.py` 的 `_PATH_HINT_RE`，**修复前**）：

```python
    | (?i:(?:\$home|\$\{home\}|%userprofile%|%appdata%)[\\/])   # $HOME/  %APPDATA%\   ← 注释以反斜杠结尾
    | (?i:[?&](?:sig|sv|se|sp|token|key|signature)=)            # ← 整行被并进上一行注释，规则永不匹配
```

`re.VERBOSE` 下注释到行尾，但**行尾的反斜杠仍做续行** —— 下一行整行被吞。最小复现（只差一个反斜杠）：

```
带尾随反斜杠的注释 → re.search("?sv=") = None
普通注释            → re.Match('?sv=')
```

为什么原来的 S08 没发现：SAS 样本是**完整 URL**，`scheme://` 那条规则先把整个 token 折成 `<路径>` 了 ——
凭据规则死不死，输出一模一样。**换一条只有它能救的样本（裸查询串）立刻现形**：

```
修复前：sanitize_maa_text("?sv=2024&sig=SECRET denied") → '?sv=2024&sig=SECRET denied'   ← 原样泄漏
修复前：sanitize_maa_text("token=SECRET denied")         → 'token=SECRET denied'
```

**已修**（`M-S8c` 守着它）：

```python
    | (?i:(?<![A-Za-z0-9_])(?:sig|sv|se|sp|token|key|signature)=)  # 凭据参数（SAS）
```

两处变化：① 注释不再以反斜杠结尾；② **前缀从 `[?&]` 换成左边界 `(?<![A-Za-z0-9_])`** ——
`[?&]` 要求 `?`/`&` 在同一 token 里紧跟参数名，所以 `token=SECRET`（行首、无 `?`）永远漏过。
`(?<![A-Za-z0-9_])` 同时挡住 `monkey=` / `case=` 这类误匹配。修复后两个样本都是 `<路径> denied`。

留档两条规矩：

1. **一条规则要配一条"只有它能救"的样本**（`?sig=` 与完整 URL 是两个样本，不是重复）；
2. 正则里的**注释不许以反斜杠结尾**；VERBOSE 模式的每种形态最好各配一条用例，因为写错时是**静默失效**。

同一次修复还揪出三条**同源缺陷**（都是"样本形态凑巧命中"，不是规则真的对）：

| 形态 | 修复前 | 根因 | 现在 |
|---|---|---|---|
| `localhost:5555 refused` | `<路径> refused` | 盘符相对 `[A-Za-z]:[^\\/\s]` 没有左边界，`t:5` 被当成 `C:foo` | `localhost:5555 refused`（左边界 `(?<![A-Za-z0-9_])`） |
| `timeout:30 while connecting` | `<路径> timeout while connecting`（`30` 丢了） | 同上，`t:3` 命中盘符相对 | `timeout:30 while connecting` |
| `path=/sdcard/Download/a.png` | 原样泄漏 | POSIX 规则只写了 `^/`（= token 首），带壳路径整片漏 | `<路径>`（前缀允许 `=` / `(` / `"` / `--x=`） |
| `C:/Program Files/My Company/secret.dll` | `<路径> Files/My Company/secret.dll` | 续段靠"含分隔符就算"没有，或靠 `\S*[\\/]\S*`（会误伤 `6/22`） | `<路径>`（上下文续段：上一个 token 被折过 + 本 token 含 `/` 或 `\`） |
| `AAAA…<路径>` 截断 | `<路径…`（半个标签） | 截断点没把占位符当原子 | 退到占位符起点（`_truncate`） |

---

## 5. 测试基础设施（零依赖）

### 5.1 取舍：不用 pytest，也不用 conftest.py

本机 `python -c "import pytest"` → `ModuleNotFoundError`，且无外网、`pip` 不可用。[FACT 本机实测]
因此**主入口是自建收集器**，同时**保留 pytest 兼容形态**（`test_*.py` + 模块级 `test_*` 函数 +
无 fixture），这样有 pytest 的机器上 `python -m pytest tests` 也能收集同一批函数，作为第二意见。

不引入 `conftest.py`：它只在 pytest 下生效，脚本入口读不到，**反而制造"两套配置各说各话"**。
需要共享的东西一律放 `tests/_fakelib.py`（普通模块，两边都能 import）。

### 5.2 目录布局

```
<仓库根>/
├── docs/02-test-plan.md        ← 本文件
├── maa/{wrapper,adapter,runtime,provision,errors}.py   ← provision 与 errors 是**纯标准库**，可脱宿主单测
├── companion/{service,logic,knowledge}.py
└── tests/
    ├── _runner.py              收集器 + 一致性校验 + main() -> int
    ├── _fakelib.py               FakeMaaCore / _FakeFunc / FakeFetcher / FakeHost
    ├── test_contract.py        W* / A* / R* / P* / X*
    └── test_service.py         S*（X02 也会在此文件里被复核一次）
```

> **已知债务（主理人裁决：不拆，维持两个文件）**：用户给的分层只列 `test_contract.py` 与 `test_service.py`，
> 这是他的**结构规范**，不是主理人的偏好。**R 组 18 条 + P 组 28 条 + W/A/X 全部压在 `test_contract.py` 里，
> 预计 1800+ 行**。裁决原文：99 条里绝大多数是表驱动，1800 行不会真的难读；等真跑起来觉得疼再拆，
> 那时是**重构**不是偏离设计。→ 本条记成债务，不写"偏离申请"；真拆分时收集器与 X01/X02 一字不用改。

### 5.3 收集器与一致性校验（核心代码骨架）

上一版的实际事故：`main()` 里手写 `tests = [("A1", fn), ...]` 硬编码清单，新增 `test_*` 函数但
忘了登记 → pytest 能跑、脚本入口静默跳过，报告仍然 100% 通过。
**修复思路：注册用装饰器（不可能忘），一致性用断言（不可能静默）。**

```python
# tests/_runner.py
"""零依赖测试收集器。退出码：0=全绿，1=有用例失败，2=收集期错误（绝不当成通过）。"""
from __future__ import annotations

import asyncio
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

CASE_PREFIX = "test_"
EXIT_OK, EXIT_FAIL, EXIT_COLLECT = 0, 1, 2


@dataclass
class Case:
    id: str                    # "W01"
    name: str                  # "test_w01_load_resource_receives_parent_dir"
    fn: Callable[[], None]
    is_async: bool = False
    tags: tuple[str, ...] = field(default_factory=tuple)


REGISTRY: list[Case] = []


def case(cid: str, *tags: str) -> Callable:
    """登记一条用例。用例名必须以 test_<编号小写>_ 开头，便于机器校验一一对应。"""
    def deco(fn):
        REGISTRY.append(
            Case(id=cid, name=fn.__name__, fn=fn,
                 is_async=asyncio.iscoroutinefunction(fn), tags=tags)
        )
        return fn          # 原样返回，pytest 仍能收集
    return deco
```

```python
def check_registry(module) -> list[str]:
    """收集期自检：登记表与模块命名空间必须严格 1:1。

    返回问题列表；非空即 EXIT_COLLECT。这四条覆盖了"静默跳过"的全部成因。
    """
    problems: list[str] = []
    funcs = {
        n: v for n, v in vars(module).items()
        if n.startswith(CASE_PREFIX) and callable(v)
    }
    registered = {c.name: c.id for c in REGISTRY}

    # 1) 有 test_* 但没登记 —— 上一版事故的直接成因
    for name in sorted(set(funcs) - set(registered)):
        problems.append(f"未登记（会被静默跳过）: {name}")

    # 2) 登记了但函数不存在（改名/删除后残留）
    for name in sorted(set(registered) - set(funcs)):
        problems.append(f"登记了不存在的函数: {name}")

    # 3) 编号重复 → 报表会互相覆盖
    ids = [c.id for c in REGISTRY]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        problems.append(f"编号重复: {sorted(dup)}")

    # 4) 编号与函数名不对应 → 文档表格与代码会悄悄错位
    for c in REGISTRY:
        want = f"{CASE_PREFIX}{c.id.lower()}_"
        if not c.name.startswith(want):
            problems.append(f"函数名与编号不符: {c.id} -> {c.name}（应形如 {want}...）")

    return problems
```

```python
def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--list" in argv:                      # 与本文档表格交叉核对用
        for c in REGISTRY:
            print(f"{c.id}\t{c.name}")
        return EXIT_OK

    only = _parse_ids(argv)                   # --id W05 单跑，变异验证用
    targets = [c for c in REGISTRY if not only or c.id in only]

    # 收集期闸门：任何不一致都直接 2，绝不继续跑成"看似通过"
    problems = check_registry(sys.modules["test_contract"]) + \
               check_registry(sys.modules["test_service"])
    if problems:
        print("\n".join(f"[COLLECT] {p}" for p in problems))
        return EXIT_COLLECT

    # 宿主强制 WindowsSelectorEventLoopPolicy，测试必须同构，否则"测试过 / 宿主挂"
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    fails: list[tuple[Case, str]] = []
    for c in targets:
        try:
            if c.is_async:
                asyncio.run(asyncio.wait_for(c.fn(), timeout=30))
            else:
                c.fn()
        except AssertionError as exc:
            fails.append((c, f"AssertionError: {exc}"))
        except Exception:
            fails.append((c, traceback.format_exc(limit=4)))

    print(f"\n通过 {len(targets) - len(fails)} / {len(targets)}")
    for c, why in fails:
        print(f"  FAIL  {c.id} {c.name}\n        {why.splitlines()[0]}")
    return EXIT_FAIL if fails else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
```

配套的**文档一致性用例**（X01，普通用例即可，无需额外工具）：

```python
@case("X01", "infra")
def test_x01_case_ids_match_plan_doc() -> None:
    """三处编号必须完全一致：用例清单表、附录函数名清单、收集器登记表。

    文档里有两张表（§3 用例清单、§9 函数名清单），都按 `| W01 |` 形状出现，
    所以这里解析成**集合**再比较，顺带保证两张表之间也没有漂移。
    防止"文档说 65 条、实际跑 59 条"这种没人会发现的静默缩水。
    """
    doc = (Path(__file__).resolve().parent.parent / "docs" / "02-test-plan.md").read_text("utf-8")
    in_doc = set(re.findall(r"^\| ([WARSX]\d{2}) \|", doc, re.MULTILINE))
    in_roster = set(re.findall(r"^\| ([WARSX]\d{2}) \| `test_", doc, re.MULTILINE))
    in_code = {c.id for c in REGISTRY}
    # TODO: 断言正文
    # assert in_doc == in_roster == in_code, (
    #     f"清单表多出 {in_doc - in_roster}；附录多出 {in_roster - in_doc}；"
    #     f"代码多出 {in_code - in_doc}；代码缺失 {in_doc - in_code}"
    # )
```

> 注：X01 统计的是**文档里的引号集合**，不是"文档里出现次数"——两张表重复出现同一编号是
> 设计使然（一份给人读、一份给机器核）。

**这套机制我已经先跑过一遍**（不写插件代码、只用假模块，证明"闸门真的会关"）：

```
A 正常模块 -> 0 问题（绿）
B 有未登记函数 -> ['未登记（会被静默跳过）: test_w03_image_bytes_pass_through_exact']
B 实际会被执行的编号: ['W01', 'W02'] | 模块里 test_* 个数: 3      ← 静默跳过被复现
C 函数不存在 -> ['登记了不存在的函数: test_w01_old_name']
D 编号重复 -> ["编号重复: ['W01']"]
E 命名错位 -> ['函数名与编号不符: A01 -> test_a02_wrong_slug（应形如 test_a01_...）']
```

B 那行就是上一版事故的最小复现：模块里有 **3** 个 `test_*`，收集器只会跑 **2** 个，
而旧版报告依然 100%。现在它会在**收集期**直接 `exit 2`。
（这条只证明"机制成立"，**不**证明"用例成立"——用例绿不绿要等开闸后逐组跑。）

### 5.4 五条落地约定（避免"写出来才发现测不了"）

1. **可注入时钟/休眠**：`adapter.py` 不得直接 `asyncio.sleep`，必须走注入的 `clock`
   （默认 `time.monotonic` + `asyncio.sleep`），否则 A02/A03/A10 只能靠真睡眠，慢且 flaky。
2. **可注入 fetcher/解压器（**构造期**，不是方法参数）**：`ProvisionPorts(fetcher=None, extractor=None)`
   由 `MaaRuntime.__init__` 注入，默认走 `provision.atomic_download` / `provision.safe_extract`。
   理由：**后台任务拿不到方法参数、又必须能替换**——所以 `bootstrap(*, force=False)` 上没有
   `fetcher=` 这个参数（我原先那样写是错的）。测试一律注入；测试**永不发真实网络请求**。
3. **不支持"固定睡眠"**：所有等待都等可观测条件（`asyncio.Event`、`threading.Event`、队列长度），
   `_fakelib.py` 里提供 `wait_until(pred, timeout)` 辅助函数。超时值只是上界，不是等待时长。
4. **每个用例拥有自己的临时目录**：`tempfile.TemporaryDirectory()` 写在用例内，避免 R 组互相污染，
   也让并发跑（`--id` 单跑）天然幂等。
5. **零真网络是红线，不是偏好**：`KNOWN_RELEASES` 的哈希是发版时人工固化的常量，运行时调 GitHub API 属**错误行为**。
   所有下载类用例必须走伪造 opener / `file://` / 本地 `http.server`。
   **守卫必须是运行期断言，不是 grep 源码**——`patch` 掉 `urllib.request.urlopen` 与 opener 入口，任何命中直接 fail 并打印调用栈。
   （grep 挡不住运行时拼出来的 URL；这是主理人明确要求的口径。）

---

### 5.5 `test_contract.py` 的 import 清单（已定稿，照抄即可）

```python
# tests/test_contract.py 顶部（plugins.<id>.<...> 视角，故用 ..）
from ..maa.errors import (
    ErrorCode, EngineError,
    EngineDownloadFailed, EngineHashMismatch, EngineUnpackFailed, EngineLayoutInvalid,
    PlatformUnsupported, EngineLoadFailed,
    ResourceMissing, ResourceLoadRejected, InstanceCreateFailed,
    AdbAddressMissing, AdbConnectTimeout, AdbDisconnected,
    CaptureTimeout, CaptureFailed, CaptureEmpty, CaptureFormatUnexpected,
    TaskNotAllowed, EngineNotReady,
)                                                   # ← 18 个异常类，一个不少
from ..maa.errors import DownloadFailure, UnpackFailure
from ..maa.provision import (
    KNOWN_RELEASES, ReleaseSpec,                    # 类型与常量表同住一个文件（D5：没有第二个类）
    ExtractResult, ExtractPolicy,                   # P01 的"清空黑名单"对照要构造 ExtractPolicy
    verify_sha256, safe_extract, atomic_download,
)
from ..maa.wrapper import MaaCoreWrapper, MaaCallError          # MaaCallError 只在 W 组断
from ..maa.adapter import (
    ResolutionStatus, Resolution, DeviceProfile,     # 三态分辨率 + 连接结果
    READONLY_TASK_TYPES, ALLOWED_DEBUG_MODES,        # 只读白名单的**定义处**是 adapter
)
from ..maa.runtime import MaaRuntime, EngineState, RuntimeLayout, ProvisionPorts
```

**注意**：`maa.provision` 里**没有**自有异常（裁决 B），所以上面所有异常全部来自 `maa.errors`。
若哪天发现要从 `maa.provision` import 异常，说明有人违反了 R17 的静态不变量——那不是"import 少写了"，是设计被改坏了。

`test_service.py` 的 import 清单**故意更窄**（X03 会扫它）：只允许
`from ..maa.errors import ...` + `from ..maa.adapter import ...`，**不许**碰 `maa.wrapper` / `maa.provision` / `maa.runtime`。

`errors.py` 的 import 路径（三处，别混）：
- 包内（`maa/*.py`）：`from .errors import ...`
- `__init__.py`：`from .maa.errors import ...`
- `companion/*.py`：`from ..maa.errors import ...`


## 6. 验收门槛（过 / 不过判据）

| 编号 | 门槛 | 通过判据 | 不过时的处置 |
|---|---|---|---|
| G0 | 可导入 | `python -c "import maa.wrapper, maa.adapter, maa.runtime, companion.service"` 退出 0 | 阻塞：模块或签名未就绪，回到第 7 节 |
| G1 | 收集一致 | `python tests/test_contract.py --list` 行数 == **131**（契约组）+ `python tests/test_service.py --list` 行数 == **26**（S 组）+ `python tests/test_lifecycle.py --list` 行数 == **22**（L 组）= **179**；`check_registry` 零问题；`X01`/`X02` 绿 | 记作**收集期失败（exit 2）**，不允许跳过 |
| G2 | 全绿 | `python tests/test_contract.py` 退出 0 且输出 `通过 131 / 131`；`python tests/test_service.py` 退出 0 且输出 `通过 26 / 26`；`python tests/test_lifecycle.py` 退出 0 且输出 `通过 22 / 22`。**三个文件分开跑**：`tests/_runner.py` 只是收集器模块，直接执行它只会打印提示并以 exit 2 退出 | 修代码，不修测试；任何 `# TODO` 残留视为不过 |
| G3 | 变异全杀 | 51 条变异逐条施加后，`--id <期望编号>` 至少一条红（非零退出）；51/51 | 存活变异 → 补用例，不许删变异 |
| G4 | 真跑一次 | 沙盒里 `GET /plugin/status` 显示插件 `loaded`；`run-entry` 三条路径（正常/边界/错误）各有一份输出证据 | 未跑 = 不过；需先 `prepare`+`install`（§6.4） |
| G5 | 真机校准（**非门禁**） | §2.3 的三条 L5 烟雾全过 | 不过 → 修 fake 的规格，不是修 wrapper 逻辑 |
| G6 | 无静默跳过 | 报告里"跳过/未收集"数 == 0 | 与 G1 同罪 |

**G2 的一条硬规矩**：`# TODO: 断言正文` 未填的用例必须**显式失败**
（骨架期用 `def test_...(): raise AssertionError("未实现")`），
不允许写成"空函数体自动通过"——那会让"用例数"变成一种装饰。

### 6.4 沙盒命令（L4，已核实环境可用）

沙盒入口：`.../neko-plugin-ops/1.6.0/skills/neko-plugin-sandbox/scripts/sandbox.py`，
子命令 `doctor / prepare / sync / install / plugin-add / plugin-rm / serve`（已读源码确认）。
本机 `doctor` 实测：python 3.13.14 OK、git OK、uv OK、磁盘 284 GiB、端口 43117 空闲。[FACT 本机实测]

```bash
python <sandbox>/scripts/sandbox.py doctor  --root .sandbox
python <sandbox>/scripts/sandbox.py prepare --root .sandbox          # 克隆/挂载官方仓库
python <sandbox>/scripts/sandbox.py install --root .sandbox          # 建 venv 装依赖（较重）
python <sandbox>/scripts/sandbox.py plugin-add --root .sandbox \
       --src D:/Copilot_work/neko-plugin
python <sandbox>/scripts/sandbox.py serve   --root .sandbox          # 常驻，另开终端查路由
curl -s localhost:<port>/health
curl -s localhost:<port>/plugin/status
```

> `doctor` 的 `--root` 目录是本机探测用的临时路径，`prepare` 会克隆官方仓库（需要网络与 ~8 GiB 依赖）。
> 任务书里提到的 `python -m sandbox.cli run-entry ...` 入口**在本机不存在**（未找到该模块），
> 以 `sandbox.py` 的子命令为准。[FACT 本机实测]

---

## 7. 契约状态：主干已闭环，剩 1 项微差待收口 + 5 项待实测

架构文档 `docs/01-architecture.md` 已定稿并成为**唯一契约源**。原先的 8 个阻塞点全部闭环；
本轮新增的"provision 异常归属""`UnpackFailure` 缺档""版本数据类命名""G3 未闭环"四项也已裁决（见 §1.2 与 §7.4）。

| 原阻塞点 | 现在以什么为准 | 状态 |
|---|---|---|
| ① wrapper 的类名/签名/异常族 | `MaaCoreWrapper`（§3.2）；异常族是 `maa/errors.py` 的 **18 条 `ErrorCode`** + 同名异常类（§2.2，每个类有关键字构造参数） | 已闭环 |
| ② 连接结果类型 | `DeviceProfile(connected, uuid, resolution, reason, call_id)`；`Resolution` 是**三态**（`KNOWN`/`FAILED`/`UNKNOWN`），`__post_init__` 禁默认值；`AsyncCallInfo(Connect).ret` 作终态 | 已闭环（A03/A04/A05/A06 按三态重写） |
| ③ runtime 的 bootstrap 契约 | **`bootstrap(*, force: bool = False) -> EngineState`——没有 `allow_download` 参数**（主理人否掉架构首版）；缺引擎时起后台任务即返回 `DOWNLOADING`；版本数据类是 **`provision.ReleaseSpec`**（**不是** `EngineRelease`，D5 已合并）、`RuntimeLayout` 在 runtime；四个 `Path` 由 ctor 注入；`ProvisionPorts` 构造期注入 | 已闭环（R12/R16/R18 按此写） |
| ④ 异常枚举权威清单 | 18 条 `ErrorCode`，`value` 是稳定点分串（§2.1/2.2） | 已闭环 |
| ⑤ `push_message` 形状 | `push_message(source=..., visibility=[...], ai_behavior=..., parts=[...], priority=...)`，返回 dict，**`submitted` 是权威判据**；image part = `{"type":"image","data":<bytes>,"mime":"image/png"}`；拒绝原因 `backpressure`/`transport_error`/`transport_unavailable` | 已闭环（主理人核到官方 SDK 原文） |
| ⑥ knowledge/logic 签名 | `StageAdvice` / `OperatorFact` / `StageFact`（§3.6），纯同步零 I/O | 已闭环 |
| ⑦ `last_error` 形态 | 改为**派生只读快照**（`MaaRuntime.last_error -> EngineError \| None`），不是可变共享字段；每次调用独立 `_CallSlot` | 已闭环（A11 按此断言） |
| ⑧ 只读白名单归属 | `TaskNotAllowed(task_type, allowlist)`，runtime + adapter **双层**校验 | 已闭环（建议再补 2 条：`Fight` 必拒、`Debug` 非 `ocr` mode 必拒） |

**导入路径变更（已按主理人裁定）**：异常模块是 **`maa/errors.py`**（不是根级 `errors.py`）。
包内用 `from .errors import ErrorCode, EngineError`；跨包用 `from ..maa.errors import ...`。

### 7.0 已收口：provision 异常归属（裁决 B）

详见 **§1.2.1**。原先三份文档给了三个落点（安全 §5 在 `provision.py` 内自建族、安全 §8 说放 `errors.py` 且继承
`EngineNotReady`、架构说无中间基类）。**主理人裁决选 B：`provision.py` 直接 `from .errors import` 那四个类，
不养自己的异常族、不要 `ProvisionError` 基类、不要翻译层。**（理由见 §1.2.1，核心是少一层翻译就少一整类
"漏映射 → 掉进兜底文案 → 复现旧实现'一切都是 ADB 没连上'"的故障。）

由此闭环的两件事：① `test_contract.py` 顶部 import 清单已定稿（§5.5）；② "service 只允许 import `maa/errors.py`"
已写成断言 X03（并扩展为同时禁 `get_image_bgr`）。

### 7.1 我这边的 5 项待实测（架构 §7 的 GUESS 清单分派）

按"若不核实，最坏后果"排序。

**铁律：这四项只在"能真跑宿主/真机"时才做；未实测一律在用例里标 `待验`，绝不用猜测值填充断言。**
宁可让用例显式红在"待验证"，也不要用一个编出来的默认值让它看起来是绿的（这正是本项目要根除的"假事实"）。

| # | 待核实 | 怎么验 | 影响哪条用例 | 未核实时的临时口径 |
|---|---|---|---|---|
| G2 | `[plugin.database]` / `[plugin.store]` 表内字段 | 最小插件只加该段，起一次沙盒宿主，看 `self.db` 是否可用（段名已由主理人核为 FACT，字段仍是 GUESS） | 无（`plugin.toml` 归架构） | 不写 `[plugin.database]`；`store` 先按 `[plugin.store] enabled=true` 起草 |
| G3 | `AsstGetImage` 返回 `0` ⇒ "未连接/未初始化" | 两个用例：①拔 ADB 后截图应得 `CaptureEmpty`；②连上但黑屏应得**合法 PNG** | W10、A 组截图链路 | **文案不指定原因**（S02 已按此写：不含 `"ADB"`/`"掉线"`）；实测不符则改文案不改码 |
| G4 | `ConnectionInfo` 的 `what` 全集与顺序 | 真机接一次，把 `(msg, what)` 序列落盘成 fixture，之后所有顺序假设以 fixture 为准 | A03/A04/A05/A08 | 已按"不依赖顺序"设计，故不阻塞；fixture 只用于**加**用例 |
| G6 | `max_image_buffer_bytes` / `capture_timeout` / `resolution_grace` 默认值 | 真机量 P95 截图耗时 | W09 | 全部走构造参数注入，测试不依赖具体数值 |
| G8 | 不声明 `timeout` 时宿主给 entry 的默认值 | 写一个故意 sleep 12s 的 entry 看是否被掐断 | 无（入口超时预算不在本计划断言范围） | 不假设；`arknights_capture` 显式声明 30s |

> G5（钩子里能否 `push_message`）架构已用"启动期只存 pending_notice、第一次业务 entry 补发"规避，
> 因此**不写成"钩子里能 push"的用例**，而是写成 **S11：钩子期间零 push、零 upload**。
> G7（`AsstStop` 打断卡死）已由 F22 否掉，**不写这类用例**（必然假失败）。

### 7.2 开闸前我需要的一句话确认

主理人已明确"现在不要写可执行用例，等用户确认骨架后开闸"。
骨架即本文档 §3（105 条用例）+ §9（105 个函数名）+ §4（51 条变异）。
**确认后**我按 **先跑 M 矩阵 → 再写新用例** 的顺序推进（顺序反过来会得到一堆"看起来有牙、其实没咬过"的测试）。
每组跑完贴 `_runner.py` 的 `通过 N/N` 原文输出。


### 7.3 缺口已补（主理人裁定后，用例数 99 → 104；X04 补齐后总数 **105**）

主理人的理由不是"覆盖率高一点"，而是——**只读白名单是这个插件的存在理由**：用户需求第一句就是
"初版绝不能执行 Fight/Infrast 等写操作，只开放感知"，而当时 99 条里**一条都没压它**；
这是全项目唯一一处"错了会越过安全边界"的地方，其余都是"错了会难用"。

| 已补 | 编号 | 关键断言（比"抛了异常"更重要的那一半） |
|---|---|---|
| 写任务类型一律拒 | **W26** | 7 种写任务全 `TaskNotAllowed`，**且 fake lib 调用计数为 0**（含 `AsstAppendTask`/`AsstStart`）——防"先点进去再拒绝" |
| `Debug` 只放行 `ocr` | **W27** | `mode="ocr"` 放行（计数器 ≥1）；其它 mode 拒 |
| 安全拒绝不是故障 | **S12** | 文案**不含"失败/错误/异常"**；`ai_behavior="respond"`；`visibility=("chat",)`；不记 error 级审计 |
| 魔数不符 + 原始字节落盘 | **A15** | 抛 `CaptureFormatUnexpected`、原始字节**逐字节落盘**、路径进文案、**不得二次编码兜底** |
| 自动化入口不可用 | **S13** | `execute_automation` 必抛 `NotImplementedError` 且**零副作用**（push/upload/run_task 全 0，`last_error` 不动） |

**`knowledge.py` / `logic.py` 仍然不写用例，理由如下（不是偷懒）**：`logic.py` 初版只有一个数据类 +
一个 `NotImplementedError` 占位，`knowledge.py` 是静态表——给它们写用例只能测"常量是不是常量"，收益接近零。
**但那个 `NotImplementedError` 必须有用例（即 S13）**，因为它是未来自动化的入口：将来有人把它实现成真能执行，
S13 会立刻红。这条比给静态表写 20 条断言有用。

### 7.4 本轮三处改判（已收口 / 一处待架构）

1. **`EngineNotReady.progress` —— 主理人已定，不用标 `待验`**：`EngineNotReady(state: str, required: Sequence[str], progress: int | None = None)`。
   R18 直接断 `exc.state == "downloading"` 且 `exc.progress in (None, 0..100)`；
   **不断 `progress is not None`**——刚起任务时确实可能还没有进度值，断非空会造出偶发红。
2. **"核心库在根目录"不是退化行为**：架构 A11 曾把它记作已知退化；安全 v1.2 实核真实包结构是
   **10307 条目、顶层没有 `MAA/` 包裹层、`resource/`/`externals/` 与根目录散文件并列**，
   所以**根目录就是正常布局**。P10 的主用例（`core_lib == dest/MaaCore.dll`）与 P12 的 `bin/` 兜底变体按 v1.2 写。
   `MaaCore.dll` 的精确位置在真实包里**仍未定**（安全标 `TODO_VERIFY`）→ P10/P12 走 `bin/` 与根目录两种布局，
   **不假设某一种**。
3. **待架构一句（不阻塞）**：安全 v1.2 强化 C17 要求"取消后 `kind == "cancelled"`"——**已解决**，架构加了 `DownloadFailure.CANCELLED`（8 档），P25 的 `kind == "cancelled"` 不再退回 `待验`。同时确认：取消时 `state` 落 **`ABSENT`**、文案"已暂停喵"、`priority=2`、不计失败计数。

4. **`Recruit` 不进只读白名单——已定稿：排除，不再变**：
   - 定稿 `READONLY_TASK_TYPES = {Screencap, OperBox, Depot, Debug}`（4 项，定义在 `maa/adapter.py`）；`Recruit` 进"必拒"表（W26 的 `_WRITE_TASKS`）。
   - 实证理由：公开招募会**消耗招聘许可、占用招募位**，与 `Fight` 同类，不是"可能只读"。
   - 架构 §3.3 常量里那个 `Recruit` 是笔误（主理人已让架构改文档，**代码不动**）。判据不留活口，后来者不必再问一遍。


### 7.5 R 组三条红的闭环记录（**曾红，已修，用例未改**）

> 现状：**三条已全部转绿，用例一字未改**（云雨按下面的最小修法改了 `maa/`）。留档的意义是
> 记住"红的时候我们没改测试"。复核命令：`python tests/test_contract.py --only R` → 19/19。

| 用例 | 断言原文（节选） | 根因 | 最小修法 |
|---|---|---|---|
| R09 | `NO_SPACE 的 detail 必须带真实探测到的容量缺口`，实际 `detail='[Errno 28] No space left on device'` | `provision.py` 的 `except OSError` 分支用 `detail=str(exc)` 直传，**没有**探测容量；`errors.py:144` 的枚举注释写着「文案要带真实缺口」 | `errno == ENOSPC` 时用 `shutil.disk_usage(target_dir.parent)` 算出缺口 MB 拼进 `detail`；**探测失败就退化成不带数字的句子，不许编** |
| R14 | `purge 之后归档还在` | `MaaRuntime.purge()` 只删 `engine_root` + `.part`/`.lock`；**已校验通过的归档留在 `cache_dir`** | `_purge()` 里补一句 `archive.unlink(missing_ok=True)`（占盘约 2 倍的另一半就在这里） |
| R16 | `DOWNLOADING→FAILED 出现在迁移表里` | `_TRANSITIONS[DOWNLOADING]` 含 `FAILED`；而 §3.3 R16 定稿是"`DOWNLOADING→FAILED` 不存在——失败也回 `ABSENT`" | 从 `frozenset` 里删掉 `FAILED` 一个词；`_set_state(FAILED)` 的唯一调用点在布局歧义与 `_load_engine`（源状态 `ABSENT`/`UNPACKED`），**删掉不影响现有路径** |

> 当时坚持不改绿的理由（留档）：R09 改绿等于允许"磁盘满"没有缺口数字；R14 改绿等于允许 `--clean` 名不副实；R16 改绿等于允许下载失败把用户永久钉死在 FAILED。

## 8. 事实修正的落地结果（主理人裁定后）

| # | 原表述 | 裁定 | 落地位置 |
|---|---|---|---|
| 1 | "Connected 后 `ResolutionGot`/`UuidGot` 可能延迟到达" | **采纳并加严**：`ResolutionError` 是真实分支且旧代码完全没处理 | §1 **F20**（附源码行）+ A05（断言 `resolution.status is FAILED`、`width is None`（不是 0）、`Resolution(KNOWN,None,None)` 构造必炸、状态页不得谎报"已获取"） |
| 2 | "Connected 先到 → 设计不能提前 return" | **限缩**：设计**不建在顺序上**。终态用 `AsyncCallInfo(Connect).ret`；三个事件各自到达各自记录，缺谁记 `UNKNOWN`，绝不用默认值填 | A03（`Connected` 先到）、A04（完全颠倒）两条断言**结果逐字段相等**；A06 保留"`ret=True` 不能推出宽高已回填" |
| 3 | "空句柄" 旧文案归因为"MaaCore 内部初始化失败" | **采纳**：`AsstCreateEx` 返回 null 的唯一条件是 `!inited()`，即资源未加载 | §1 F7 + **W15**（断言 `InstanceCreateFailed(resource_loaded=False)`、文案指向 resource、`destroy_instance` 未被调用） |
| 4 | 我建议"wrapper 不要暴露 `AsstGetImageBgr`" | **改判**：暴露但给出路——wrapper 保留该方法，docstring 标"仅本地调试，禁止上行"；**service 层不得 import 它** | §1 F3 保留；**X03 新增静态断言**：扫 `companion/service.py` 的 `Name`/`Attribute` 节点，全文不得出现 `get_image_bgr` |
| 5 | `AsstBool` 是 `uint8_t` | **采纳并加用例** | §1 F16 + **W22**（fake 返回 `0x80`/`0xFF` 不得抛 `ValueError`，`argtypes` 用 `ctypes.c_ubyte`） |
| 6 | 我给的沙盒入口 `python -m sandbox.cli run-entry` | **我核错了，已作废**；以 `scripts/sandbox.py` + `doctor/prepare/install/plugin-add/serve` 为准 | §6.4 已更正 |
| 7 | 我猜的签名（`MaaWrapper`/`ReleaseSpec`/`EnginePaths`/6 档 `stage`/`EngineVersionMismatch`/`EngineIOError`） | **全部作废**，以架构 §3 与本文档 §1.3 为准 | §1.3 整节；§3.1–§3.4 用例按权威签名改写 |
| 8 | `UnpackFailure` 缺"写盘失败"档 | **采纳 (a) 并加细**：拆 `NO_SPACE` + `WRITE_ERROR` 两档 | §1.2.2；R09 两变体；S04 分档断言；M46 |
| 9 | `bootstrap(allow_download=False)` | **主理人否掉**："首次启动自动下载"是用户明确要求 | R12/R16 期望整体反转；M28 改成"不起后台任务" |
| 10 | "runtime 负责把 provision 异常翻译成 18 条之一" | **删除该表述**（裁决 B：不养两套词汇表） | §1.2.1；R17 改 AST 不变量；M42 改成"provision 抛非四类异常" |
| 11 | 我申请"把 R/P 组拆出 `test_runtime.py` / `test_provision.py`" | **不拆**：用户给的分层是两个文件，那是**结构规范**不是偏好；用例绝大多数是表驱动，1800 行不难读；真疼了再拆，那时是**重构** | §5.2 改记成"已知债务"（不写"偏离申请"） |
| 12 | 我把 `EngineNotReady` 的 `progress` 标成 `待验` | **主理人定版**：`EngineNotReady(state, required, progress: int \| None = None)`，`progress` 是**可选**字段 | R18 直接断 `exc.state == "downloading"` 且 `exc.progress in (None, 0..100)`；**不断 `progress is not None`** |
| 13 | 变异 M42 原名写"抛裸 `OSError`" | **改名**：只写"抛裸 `RuntimeError`"。`OSError` 有合法来源（磁盘满时 `open()` 自己抛，是被捕获后包装的源头），断"不许出现 OSError"会**误伤** | §4 的 M42 已改 |

补充两条由架构核实、会改变实现口径的事实（已进 §1）：

- **F21** `AsyncCallInfo` 自带 `async_call_id` → adapter 按 id 精确派发，**不再**需要"扫队列 + 谓词猜本次调用"。
  这条直接简化了 A14 的写法：不需要构造模糊的陈旧事件，只需回一个**旧 id** 的事件，断言它被丢弃。
- **F22** `AsstStop` **不打断** `call_proc` 中正在执行的项 → **不写**"`AsstStop` 能解除截图卡死"的用例（必然假失败）。
  截图卡死的兜底是 `destroy()` 的超时放弃策略（架构 §7.1 已接受该有界泄漏）。

另外三处**顺带纠正我自己的写法**（对齐架构后改的，不影响结论）：

1. `ai_behavior` **不是**统一 `respond`。§3.5.1 里只有 4 个码是 `respond`
   （`AdbAddressMissing`/`AdbConnectTimeout`/`AdbDisconnected`/`TaskNotAllowed`），其余 14 个是 `read`；
   `AdbDisconnected` 的 `visibility` 还额外含 `"hud"`。→ S04 改成**逐码按表断言**。
2. `submitted=False` 时**不改文案**（我原先写成"降级文案"），只带 `push_failure_reason`。→ S06 已改。
3. 异常名全部对齐 `maa/errors.py` 的 18 条（原先自拟的 `EngineResourceLoadError`/`EngineInstanceError`/
   `EngineArchiveError`/`EngineVersionMismatch`/`EngineIOError` 都不存在）：分别落到
   `ResourceMissing` / `ResourceLoadRejected` / `InstanceCreateFailed` / `EngineUnpackFailed` /
   `EngineLoadFailed(symbol=...)` / `EngineDownloadFailed`。


## 9. 附录：179 条用例的完整函数名清单

命名规则：`test_<编号小写>_<slug>`。左侧编号 ↔ 右侧函数名是**机器可校验的一一对应**
（§5.3 的 `check_registry` 第 4 条规则 + X01 的文档交叉校验）。
落地时可直接照这份清单生成 99 个带 docstring 的函数骨架，每个函数体先写
`raise AssertionError("未实现")`（见 §6 的 G2 硬规矩）。

| 编号 | 函数名 | 文件 |
|---|---|---|
| W01 | `test_w01_load_resource_receives_parent_dir` | test_contract.py |
| W02 | `test_w02_load_resource_rejects_resource_dir_itself` | test_contract.py |
| W03 | `test_w03_image_bytes_pass_through_exact` | test_contract.py |
| W04 | `test_w04_high_bit_bytes_survive_roundtrip` | test_contract.py |
| W05 | `test_w05_sentinel_inside_buffer_range_is_not_success` | test_contract.py |
| W06 | `test_w06_short_buffer_is_retryable_not_fatal` | test_contract.py |
| W07 | `test_w07_buffer_doubles_and_succeeds` | test_contract.py |
| W08 | `test_w08_retry_is_bounded` | test_contract.py |
| W09 | `test_w09_buffer_never_exceeds_hard_cap` | test_contract.py |
| W10 | `test_w10_zero_length_is_not_empty_success` | test_contract.py |
| W11 | `test_w11_null_handle_is_not_reported_as_buffer_problem` | test_contract.py |
| W12 | `test_w12_null_size_matches_library_symbol` | test_contract.py |
| W13 | `test_w13_missing_null_size_symbol_falls_back` | test_contract.py |
| W14 | `test_w14_argtypes_and_restypes_match_header` | test_contract.py |
| W15 | `test_w15_null_handle_create_points_at_resource` | test_contract.py |
| W16 | `test_w16_async_connect_invalid_id_is_rejected` | test_contract.py |
| W17 | `test_w17_connection_extras_bad_json_does_not_raise` | test_contract.py |
| W18 | `test_w18_destroy_null_handle_is_idempotent` | test_contract.py |
| W19 | `test_w19_exact_fit_buffer_is_success` | test_contract.py |
| W20 | `test_w20_return_longer_than_buffer_is_rejected` | test_contract.py |
| W22 | `test_w22_asst_bool_high_byte_does_not_raise` | test_contract.py |
| W23 | `test_w23_bare_name_load_fails_absolute_path_succeeds` | test_contract.py |
| W24 | `test_w24_dll_directory_handle_lifetime` | test_contract.py |
| W25 | `test_w25_load_failure_reports_oserror_vs_symbol` | test_contract.py |
| W26 | `test_w26_write_task_types_rejected_before_any_ctypes_call` | test_contract.py |
| W27 | `test_w27_debug_task_allowed_only_in_ocr_mode` | test_contract.py |
| W28 | `test_w28_instance_option_binding_and_returns` | test_contract.py |
| W29 | `test_w29_4k_image_fits_default_budget` | test_contract.py |
| W30 | `test_w30_connect_config_is_passed_through_never_guessed` | test_contract.py |
| W31 | `test_w31_connection_extras_are_set_before_connect` | test_contract.py |
| W32 | `test_w32_same_params_reuse_session_changed_params_reconnect` | test_contract.py |
| W33 | `test_w33_forced_connect_skips_reuse_but_not_validation` | test_contract.py |
| W34 | `test_w34_concurrent_connect_does_not_clobber_session` | test_contract.py |
| W35 | `test_w35_instance_options_applied_before_connect` | test_contract.py |
| W36 | `test_w36_connection_extras_failure_is_observable` | test_contract.py |
| A01 | `test_a01_callback_from_c_thread_enqueues` | test_contract.py |
| A02 | `test_a02_wakeup_is_event_driven` | test_contract.py |
| A03 | `test_a03_connected_does_not_return_early` | test_contract.py |
| A04 | `test_a04_reordered_events_still_backfill` | test_contract.py |
| A05 | `test_a05_resolution_error_does_not_poison_size` | test_contract.py |
| A06 | `test_a06_async_call_ret_true_counts_as_connected` | test_contract.py |
| A07 | `test_a07_async_call_ret_false_fails_fast` | test_contract.py |
| A08 | `test_a08_connect_failed_carries_why_and_address` | test_contract.py |
| A09 | `test_a09_empty_address_never_invents_port` | test_contract.py |
| A10 | `test_a10_cancel_leaves_no_orphan_worker` | test_contract.py |
| A11 | `test_a11_late_error_does_not_overwrite_timeout` | test_contract.py |
| A12 | `test_a12_restart_does_not_leak_callbacks` | test_contract.py |
| A13 | `test_a13_malformed_payload_is_swallowed` | test_contract.py |
| A14 | `test_a14_stale_events_do_not_satisfy_next_task` | test_contract.py |
| A15 | `test_a15_non_png_magic_keeps_raw_bytes_and_never_reencodes` | test_contract.py |
| A16 | `test_a16_disconnect_fails_pending_capture_immediately` | test_contract.py |
| A17 | `test_a17_screencap_failed_only_fails_that_capture` | test_contract.py |
| A18 | `test_a18_reconnecting_never_resends_connect` | test_contract.py |
| A19 | `test_a19_connect_timeout_rescued_when_link_and_probe_both_say_connected` | test_contract.py |
| A20 | `test_a20_connect_timeout_not_rescued_without_link_notification` | test_contract.py |
| R01 | `test_r01_hash_mismatch_deletes_file` | test_contract.py |
| R02 | `test_r02_partial_download_is_not_usable` | test_contract.py |
| R03 | `test_r03_zip_slip_is_rejected` | test_contract.py |
| R04 | `test_r04_version_mismatch_blocks_load` | test_contract.py |
| R05 | `test_r05_concurrent_bootstrap_downloads_once` | test_contract.py |
| R06 | `test_r06_failed_bootstrap_can_retry` | test_contract.py |
| R07 | `test_r07_artifacts_land_under_data_path_maa` | test_contract.py |
| R08 | `test_r08_checksum_is_streamed_in_chunks` | test_contract.py |
| R09 | `test_r09_io_error_keeps_root_clean` | test_contract.py |
| R10 | `test_r10_extraction_is_atomic` | test_contract.py |
| R11 | `test_r11_missing_digest_is_rejected` | test_contract.py |
| R12 | `test_r12_bootstrap_returns_downloading_and_dedupes` | test_contract.py |
| R13 | `test_r13_download_verify_unpack_chain_against_local_server` | test_contract.py |
| R14 | `test_r14_purge_removes_unpacked_tree` | test_contract.py |
| R14b | `test_r14b_purge_reports_residue_instead_of_silently_failing` | test_contract.py |
| R15 | `test_r15_layout_resolves_three_install_shapes` | test_contract.py |
| R16 | `test_r16_forbidden_state_transitions_raise` | test_contract.py |
| R17 | `test_r17_provision_raises_only_known_errors` | test_contract.py |
| R18 | `test_r18_capture_fails_fast_while_downloading` | test_contract.py |
| R19 | `test_r19_user_dir_before_load_resource` | test_contract.py |
| R20 | `test_r20_destroy_stops_before_destroy_and_abandons_on_timeout` | test_contract.py |
| R21 | `test_r21_destroy_thread_failure_is_treated_as_abandoned` | test_contract.py |
| R22 | `test_r22_destroy_is_idempotent` | test_contract.py |
| R23 | `test_r23_concurrent_destroy_sends_one_delete` | test_contract.py |
| R24 | `test_r24_health_converges_after_disconnect` | test_contract.py |
| R25 | `test_r25_status_snapshot_declares_client_scope_and_instance_options` | test_contract.py |
| R26 | `test_r26_progress_never_regresses_and_reaches_100` | test_contract.py |
| R27 | `test_r27_download_retries_only_what_is_retryable` | test_contract.py |
| R28 | `test_r28_download_resumes_from_existing_part` | test_contract.py |
| R29 | `test_r29_tls_interruption_retries_but_cert_failure_does_not` | test_contract.py |
| R30 | `test_r30_progress_reaches_100_on_the_public_surface` | test_contract.py |
| R31 | `test_r31_new_download_round_clears_previous_error` | test_contract.py |
| R32 | `test_r32_entering_loaded_clears_only_provision_family` | test_contract.py |
| R33 | `test_r33_loaded_clearing_never_erases_runtime_faults` | test_contract.py |
| R34 | `test_r34_ensure_ready_sinks_disconnect_into_snapshot` | test_contract.py |
| R35 | `test_r35_stall_placeholder_claims_are_race_free` | test_contract.py |
| S01 | `test_s01_each_exception_has_unique_copy` | test_service.py |
| S02 | `test_s02_copy_gives_actionable_next_step` | test_service.py |
| S03 | `test_s03_unknown_exception_falls_back_cleanly` | test_service.py |
| S04 | `test_s04_push_message_shape` | test_service.py |
| S05 | `test_s05_image_is_image_part_not_path` | test_service.py |
| S06 | `test_s06_submitted_false_degrades_once` | test_service.py |
| S07 | `test_s07_repeated_failure_is_throttled` | test_service.py |
| S08 | `test_s08_copy_hides_raw_native_values` | test_service.py |
| S09 | `test_s09_push_failure_does_not_mask_error` | test_service.py |
| S10 | `test_s10_copy_keeps_persona_and_action` | test_service.py |
| S11 | `test_s11_lifecycle_never_pushes` | test_service.py |
| S12 | `test_s12_task_not_allowed_copy_has_no_failure_wording` | test_service.py |
| S13 | `test_s13_execute_automation_raises_not_implemented_without_side_effects` | test_service.py |
| S14 | `test_s14_resource_copy_declares_cn_official_scope` | test_service.py |
| S15 | `test_s15_reconnect_uses_forced_capability_and_never_downgrades` | test_service.py |
| S16 | `test_s16_connection_extras_are_sanitized_before_entry_data` | test_service.py |
| S17 | `test_s17_chapter_prefixed_stage_resolves_to_known_code` | test_service.py |
| S18 | `test_s18_saved_path_never_leaks_into_chat_text` | test_service.py |
| S19 | `test_s19_oversize_image_uploads_first_and_errs_when_it_cannot` | test_service.py |
| S20 | `test_s20_upload_ok_but_backpressure_is_not_success` | test_service.py |
| S21 | `test_s21_transport_error_and_payload_too_large_give_opposite_advice` | test_service.py |
| S22 | `test_s22_stage_input_is_validated_and_unknown_stage_is_not_remembered` | test_service.py |
| S23 | `test_s23_entry_data_has_no_engine_root_and_carries_progress_phase` | test_contract.py |
| S24 | `test_s24_state_line_renders_the_phase_and_never_contradicts_progress` | test_service.py |
| S25 | `test_s25_repair_success_text_and_dedupe_carry_phase` | test_service.py |
| S26 | `test_s26_verified_without_phase_never_announces_pass_before_100` | test_service.py |
| S27 | `test_s27_plugin_toml_permissions_are_exactly_the_three_needed` | test_service.py |
| S28 | `test_s28_unavailable_data_and_tool_descriptions_forbid_guessing` | test_contract.py |
| S29 | `test_s29_capture_note_demands_digit_checks_without_changing_delivery` | test_service.py |
| S30 | `test_s30_debug_trace_defaults_off_and_hot_updates_all_entries` | test_contract.py |
| S31 | `test_s31_trace_never_logs_images_paths_or_raw_boot_error` | test_contract.py |
| C1 | `test_c1_capture_trace_has_dimensions_and_parse_failure_is_nonfatal` | test_contract.py |
| X01 | `test_x01_case_ids_match_plan_doc` | test_contract.py |
| X02 | `test_x02_no_test_function_left_unregistered` | test_contract.py |
| X03 | `test_x03_service_import_direction` | test_contract.py |
| X04 | `test_x04_adapter_state_literals_are_real_engine_states` | test_contract.py |
| X05 | `test_x05_entry_registration_table` | test_contract.py |
| X06 | `test_x06_roguelike_current_operators_accepts_csv_string` | test_contract.py |
| P01 | `test_p01_zip_slip_variants_leave_no_files_outside_dest` | test_contract.py |
| P02 | `test_p02_symlink_member_is_rejected` | test_contract.py |
| P03 | `test_p03_encrypted_member_is_rejected` | test_contract.py |
| P04 | `test_p04_zip_bomb_ratio_is_capped` | test_contract.py |
| P05 | `test_p05_entry_count_limit` | test_contract.py |
| P06 | `test_p06_declared_size_drift_is_caught` | test_contract.py |
| P07 | `test_p07_layout_rejects_missing_or_duplicate_core` | test_contract.py |
| P08 | `test_p08_normal_archive_contents_match` | test_contract.py |
| P09 | `test_p09_existing_dest_is_rejected_not_merged` | test_contract.py |
| P10 | `test_p10_whitelist_selected_and_skipped_counts` | test_contract.py |
| P11 | `test_p11_whitelist_does_not_replace_path_check` | test_contract.py |
| P12 | `test_p12_core_library_location_rules` | test_contract.py |
| P13 | `test_p13_verify_sha256_truth_table` | test_contract.py |
| P14 | `test_p14_verify_sha256_streams_in_chunks` | test_contract.py |
| P15 | `test_p15_download_success_leaves_no_part_or_lock` | test_contract.py |
| P16 | `test_p16_hash_mismatch_deletes_dest_and_part` | test_contract.py |
| P17 | `test_p17_short_long_and_html_errors_clean_up` | test_contract.py |
| P18 | `test_p18_downgrade_redirect_is_rejected` | test_contract.py |
| P19 | `test_p19_disk_full_and_keyboard_interrupt_clean_up` | test_contract.py |
| P20 | `test_p20_concurrent_download_is_serialized` | test_contract.py |
| P21 | `test_p21_stale_lock_self_heals` | test_contract.py |
| P22 | `test_p22_reuse_requires_matching_hash` | test_contract.py |
| P23 | `test_p23_invalid_url_or_hash_fails_before_any_request` | test_contract.py |
| P24 | `test_p24_env_proxy_is_ignored_by_default` | test_contract.py |
| P25 | `test_p25_cancel_leaves_no_residue` | test_contract.py |
| P26 | `test_p26_progress_callback_cannot_break_cleanup` | test_contract.py |
| P27 | `test_p27_known_releases_constants_are_pinned` | test_contract.py |
| P28 | `test_p28_async_cancel_stops_worker_before_return` | test_contract.py |
| P29 | `test_p29_extract_result_paths_are_resolved_consistently` | test_contract.py |
| P30 | `test_p30_strict_tier_skips_excluded_names_and_long_path_hint` | test_contract.py |
| P31 | `test_p31_reserved_name_inside_resource_still_rejected` | test_contract.py |
| P32 | `test_p32_traversal_under_excluded_prefix_still_rejected_with_reason` | test_contract.py |
| P33 | `test_p33_proxy_policy_is_explicit_on_both_layers` | test_contract.py |
| L01 | `test_l01_startup_spawns_no_background_task` | test_lifecycle.py |
| L02 | `test_l02_startup_does_not_stall` | test_lifecycle.py |
| L03 | `test_l03_hook_starts_bootstrap_on_resident_loop` | test_lifecycle.py |
| L04 | `test_l04_hook_is_idempotent` | test_lifecycle.py |
| L05 | `test_l05_entry_does_not_block_while_downloading` | test_lifecycle.py |
| L06 | `test_l06_three_loop_generations_do_not_blow_up` | test_lifecycle.py |
| L07 | `test_l07_download_completion_connects_automatically` | test_lifecycle.py |
| L08 | `test_l08_repair_does_not_cancel_driver_coroutine` | test_lifecycle.py |
| L09 | `test_l09_shutdown_fits_in_budget` | test_lifecycle.py |
| L10 | `test_l10_cross_loop_cancel_degrades_instead_of_raising` | test_lifecycle.py |
| L11 | `test_l11_cancel_cleans_staging_and_converges` | test_lifecycle.py |
| L12 | `test_l12_config_shapes_still_read` | test_lifecycle.py |
| L13 | `test_l13_cancel_during_unpack_lands_absent` | test_lifecycle.py |
| L14 | `test_l14_cancel_then_bootstrap_can_restart` | test_lifecycle.py |
| L15 | `test_l15_hook_never_awaits_bootstrap` | test_lifecycle.py |
| L16 | `test_l16_failed_boot_is_retryable` | test_lifecycle.py |
| L17 | `test_l17_load_timeout_is_not_failure_and_never_double_loads` | test_lifecycle.py |
| L18 | `test_l18_config_change_rereads_and_refreshes_derived_fields` | test_lifecycle.py |
| L19 | `test_l19_analyze_then_memory_reads_back_last_stage` | test_lifecycle.py |
| L20 | `test_l20_startup_config_dump_failure_does_not_freeze_ready_and_retries` | test_lifecycle.py |
| L21 | `test_l21_upload_wire_calls_host_with_keyword_only_mime` | test_lifecycle.py |
| L22 | `test_l22_config_change_with_mapping_but_no_whitelisted_keys_keeps_current` | test_lifecycle.py |
