# 明日方舟陪玩插件（内置 MAA 引擎 · 不代打）

为 [N.E.K.O](https://project-neko.online)（猫娘计划）开发的**只读**明日方舟陪玩插件。
插件进程内通过 `ctypes` 加载 [MaaAssistantArknights (MAA)](https://github.com/MaaAssistantArknights/MaaAssistantArknights)
的 `MaaCore` 动态库，提供当前画面截图、引擎状态、关卡分析、肉鸽建议与陪玩记忆。

> ⚠️ **安全边界：本插件不代打。**
> 不执行战斗、不改客户端、不注入、不修改内存，**也不调用** `LinkStart` / `Fight` /
> `Infrast` / `Recruit` / `Mall` / `Award` / `Copilot` 等任何"会改变账号状态"的任务。
> 代码里的只读白名单只有四项：`Screencap` / `OperBox` / `Depot` / `Debug`。
> `Recruit` 被**显式排除**——它的参数可以触发游戏内确认动作，属于"能改行为"的一类。
>
> **关于"点击"的准确说明**：`OperBox`（干员列表）与 `Depot`（仓库）的任务链由 MAA 在
> 游戏内**点击或滑动**，用来打开对应页面并翻页识别。它们只做页面浏览与识别，不进入
> 战斗、不消耗理智、不改动账号数据。如果你要求"零触摸"，只用截图 / 肉鸽建议即可
> （本轮 OCR 尚未接线，见「已知限制」）。

## 插件身份

| 项 | 值 |
|---|---|
| plugin_id | `arknights_plugin` |
| 名称 | 明日方舟陪玩插件 |
| version | `0.2.0` |
| SDK recommended | `>=0.1.0,<0.2.0` |
| SDK supported | `>=0.1.0,<0.3.0` |
| 入口 | `plugin.plugins.arknights_plugin:ArknightsNekoCompanion` |

三个身份串必须完全一致，任一处不一致宿主就会拒载：

```
目录名                            = arknights_plugin
[plugin].id                       = arknights_plugin
[plugin].entry 的模块路径          = plugin.plugins.arknights_plugin
```

`id` 必须匹配 `^[a-z][a-z0-9_]*$`——不能用连字符。

## 从旧版升级：五处会踩到的行为变化

0.2.0 是**重写**，不是增量更新。装过旧版的用户请先看这张表：

| # | 变化 | 旧版 | 新版 | 你要做什么 |
|---|---|---|---|---|
| 1 | **引擎改为自动下载** | 引擎库放 `native/`、资源放 `resource/`，随仓库分发 | 两者都已删除；首次启动从官方 Release 下载并按 SHA256 校验 | 不用再手动准备 `native/`、`resource/`；网络受限请按 Q2 手动放置 |
| 2 | **配置键变了** | `adb_path` / `adb_address` / `resource_dir` / `maa_log_dir` | `adb_address` / `adb_path` / `verbose_diagnostics` / `max_inline_image_mb` | 删掉旧配置里的 `resource_dir`、`maa_log_dir`（现在不生效）；引擎路径不再可配置 |
| 3 | **入口 ID 全换，且没有 `sync_*` 了** | `arknights_engine_status` / `arknights_sync_operators` / `arknights_sync_depot` / … | `arknights_status` / `arknights_memory` / … 共 7 个（见下文「7 个入口」） | 引用旧入口 ID 的提示词、快捷指令、Agent 配置都要改；**干员/仓库同步这一轮没有实现**，别指望它们还能调 |
| 4 | **`auto_start` 必须为 `true`** | 旧清单是 `false`，需手动启动 | 新清单是 `true`，且这是**功能正确性要求** | 不要改回 `false`：宿主不会给"未启动"的插件跑命令循环，也就不会调 `_on_command_loop_start`、不会派发入口，改回 `false` 会让每个入口恒回"引擎还没准备好"。另外**首次安装**即使写了 `true` 也要在插件中心手动打开一次自动启动（宿主安装安全闸，见下文「首次安装请手动打开自动启动」） |
| 5 | **目录结构回到扁平** | 插件目录 = 仓库根 | 插件**就在仓库根**（`plugin.toml`、`__init__.py`、`maa/`、`companion/` 全部在根，`docs/`、`tests/` 同层） | 「加载源码目录」要选**目录名等于 `arknights_plugin` 的目录**；默认 clone 出来的 `neko-plugin` 会被宿主拒绝（见下文「源码目录加载的两个限制」）。仓库里没有 `plugin/plugins/arknights_plugin/` 这一层了 |

一处**没变**：`store` 的三个键名仍然是 `operators_cache` / `depot_cache` / `last_stage`，
所以升级后老用户的干员/仓库记忆不会被清空。

## 仓库结构

**仓库根的内容就是插件内容**：`plugin.toml`、`__init__.py`、`maa/`、`companion/` 都在根，没有中间层。
但**宿主要求的目录名**是 `arknights_plugin`（= `plugin_id`），而仓库默认 clone 下来叫 `neko-plugin`
——名字不等就会被拒，处理方式见下文「源码目录加载的两个限制」：

```
neko-plugin/                                  # ← 仓库根 = 插件内容（默认目录名 ≠ plugin_id）
├── plugin.toml                               # 插件清单
├── config.example.toml                       # 配置模板（[arknights] 八键，随插件一起分发）
├── __init__.py                               # 宿主接线层：7 个入口纯路由 + 3 个 lifecycle 钩子
├── maa/                                      # 引擎侧（纯标准库，可脱离宿主单测）
│   ├── errors.py                             # 稳定错误码 + 异常族 + 脱敏渲染
│   ├── wrapper.py                            # 纯 ctypes 绑定（不含业务判断）
│   ├── adapter.py                            # 只读任务白名单 + 队列/回调桥接
│   ├── provision.py                          # 下载 → 校验 → 解压 → 定位核心库
│   └── runtime.py                            # 七态状态机 + 引导/装载/连接
├── companion/                                # 业务层
│   ├── service.py                            # 业务编排与推送入口
│   ├── copy.py                               # 错误文案表、状态词表与异常渲染（纯函数）
│   ├── sanitize.py                           # 文本消毒、路径折叠与 trace 脱敏折叠
│   ├── logic.py                              # 自动化请求占位（只读三类，绝不执行写任务）
│   └── knowledge.py                          # 静态决策知识（关卡 / 肉鸽规则，零 I/O）
├── tests/                                    # 零依赖测试（不需要 pytest）
├── scripts/                                  # 运维脚本（prepare-plugin-dir.ps1：目录名预检 / 可选改名）
├── docs/                                     # 设计定版、测试计划、供应链方案、进度快照
├── README.md
├── ruff.toml                                 # 仓库级 lint 配置（沿用 Market 模板生成）
├── audit-reports/                            # 本轮审计留档
└── .github/workflows/                        # 必须在仓库根，GitHub 才识别
    ├── verify.yml                            # 复用 N.E.K.O 官方 Verify 工作流
    └── release.yml                           # 打 tag 时发布 Release
```

安装方式三选一：

1. N.E.K.O「插件开发」里**加载源码目录**：必须选择**目录名等于 `arknights_plugin`** 的目录，
   仓库默认的 `neko-plugin` 会被宿主直接拒绝，报
   `Project directory must be named after its plugin ID 'arknights_plugin'`。
   做法：**把仓库目录改名**，或按正确名字 clone：
   ```powershell
   Rename-Item -LiteralPath '<你的路径>\neko-plugin' -NewName 'arknights_plugin'
   ```
   ```bash
   git clone <远程地址> arknights_plugin
   ```
   想先确认当前目录到底能不能装，跑一次**只读预检**（不改名、不删任何东西）：
   ```powershell
   powershell -NoProfile -File scripts/prepare-plugin-dir.ps1
   ```
   它只打印目录名、`plugin.toml` 里的 id、判定结果，以及可直接复制的改名命令；
   确认要它代为改名时加 `-Rename`；
2. 「打包」成 `.neko-plugin` 后导入；
3. `git clone` 后把仓库根直接指向宿主（克隆出来的目录名如果是 `neko-plugin`
   之类，重命名成 `arknights_plugin` —— 宿主按目录名判包名，
   **本机宿主是严格字符串相等，不认连字符**：`n.e.k.o_plugin_arknights_plugin` 一样会被拒）。

> 宿主会把 `plugin.toml` 的 `entry` 归一化成 `plugins.<插件目录名>` 再加载，
> 所以 `entry = "plugin.plugins.arknights_plugin:ArknightsNekoCompanion"`
> **不用改**；仓库根的内容就是插件内容（不是"仓库里再套一层"），
> 只是那个目录名必须等于插件 id。

### 首次安装请手动打开自动启动

宿主的安装安全闸决定了**新装的插件第一次不会自己启动**，这不是插件缺陷：

- 即使 `plugin.toml` 里写了 `auto_start = true`，**首次本地安装保存下来的是"关"**，
  并记一条"待批准"。宿主源码原文（`autostart_approvals.py`）：
  "A first local installation saves auto-start as off and keeps approval pending
  until the user enables the independent switch."
  必须由你在插件中心把「自动启动」开关**手动打开一次**，之后的每次启动才会自动拉起。
  这是宿主的安装安全策略（防止刚装上的代码自行启动），任何清单配置都改不动它。
- 用「加载源码目录」方式装的插件**根本不会自动启动**，每次都要手动点启动（见下一节限制 ②）。
- 两种情况不启动时 `on_startup` 都不跑，表现都是「加进去了但没反应」。

### 源码目录加载的两个限制

1. **目录名必须等于插件 id。** 宿主的判据是严格字符串相等
   （`project_sources.py:78`：`if source_dir.name != source.plugin_id`），
   本机宿主**没有**把 `-` 归一化成 `_` 的逻辑，所以 `neko-plugin`、`n.e.k.o_plugin_arknights_plugin`
   都会被拒，只有 `arknights_plugin` 通过。
   用 junction 绕过命名检查**不行**：宿主添加入口先做 `Path.resolve(strict=True)`
   （`plugin_projects.py:153`），Windows 上 resolve 会穿透 junction，名字又变回真实目录名
   （本机实测：名字正确的 junction 被拒，真实同名目录直接通过）。
   所以**改目录名是唯一确定可行的做法**。
2. **这类项目宿主不会自动启动。** `project_sources.py` 顶部文档注释原文：
   "…except that they never start automatically and they are imported from their own
   directory."（第 7 行）。因此 `plugin.toml` 里的 `auto_start = true` 对源码目录**不生效**，
   加载完必须到插件中心**手动点启动**；不点的话 `on_startup` 不会跑，
   表现就是"加载了、点了没反应"。

> 以上引用的宿主文件与行号（`project_sources.py` / `plugin_projects.py` 等）基于
> **2026-11 的宿主快照**，宿主升级后行号可能移位；判断机理以文件内容为准，不要只认行号。

## 首次启动：引擎不随插件分发，自动下载

从 0.2.0 起，**MaaCore 引擎不进版本库、不随插件分发，也没有 `resource/` 目录**。
插件里只有代码；引擎由首次启动时自动获取。

| 项 | 值 |
|---|---|
| 上游版本 | MAA `v6.22.0`（在常量表里 pin 死，不用 `latest`） |
| 资产 | `MAA-v6.22.0-win-x64.zip` |
| 体积 | `294,969,951` 字节（≈ 295 MB / 281 MiB） |
| 校验 | SHA256 `197e3b4c35f56ca75e3fc7cf0a6dfd5467f8aace613bd44626448cf6f8b4756c`（硬编码在 `maa/provision.py` 的 `KNOWN_RELEASES`） |
| 落点 | `data_path("maa")`——**唯一的权威位置**，没有第二处可配置 |
| 允许的主机 | `github.com` / `objects.githubusercontent.com` / `release-assets.githubusercontent.com`（https，仅此三家） |
| 峰值磁盘预算 | ≈ 1.5 GiB（`PROVISION_PEAK_BYTES = 1536 MiB`；下载包 + 解压树 + 旧版本共存 + 临时层叠加） |

**启动不会被下载阻塞。** `on_startup` **只读配置**，不构造运行时、不发网络请求。
真正的引导发起在宿主的**常驻命令循环启动钩子**里（`_on_command_loop_start`，宿主
`host.py:1571-1592`）：宿主的插件 startup 跑在一次性的 `asyncio.run()` 里（`host.py:1327`），
钩子一返回就取消剩余任务并关循环，`asyncio.run` 收尾还会 join 默认执行器线程，
所以放在 `on_startup` 里的下载任务活不下来——首次下载只有在常驻循环里才活得下去。
进度统一从 `arknights_status` 的 `data.download_progress` 读。
（`host.py` 的行号基于 2026-11 的宿主快照，宿主升级后可能移位。）

**耗时预期**：按带宽粗算，100 Mbps 约 25 秒、20 Mbps 约 2 分钟、5 Mbps 约 8 分钟；
解压另需数十秒。实际耗时受网络与磁盘影响——慢网请以 `arknights_status` 的实际百分比为准。

**下载过程的安全约束**（写在实现里，不是写在文档里）：

- 先落 `.part`，算完 SHA256 再 `os.replace` 成正式文件名——不存在"只写了一半"的中间态；
- 哈希不符**必删**（`.part` 与可疑的旧文件都删），不会把可疑样本留在你机器上缓存；
- 解压是"路径校验 + 白名单"两件事：`externals/`（.NET/WPF 运行时，只有 GUI 需要）、
  `MAA.exe`、`*.pdb` 被硬排除，所以落盘比整包小；
- 核心库只允许在 `engine_root/`、`engine_root/bin/`、`engine_root/lib/` 三处命中**一份**，
  命中两份即判歧义失败——不会"挑第一个"。

### 下载失败了怎么自救

先记住三条，其余都是细节：

1. **失败不是永久失败。** 下载 / 校验 / 解压任一步失败，状态都只回 `absent`（可重试），
   不会把插件困在 `failed`。下次启动会自动重试；也可以立刻点 `arknights_engine_repair`。
   `failed` 只留给"装载失败 / 核心库命中多份"这类必须有人动手的情况。
2. **要手动放置，路径看插件日志里的 `arknights engine root: …` 那一行。** 不要照抄任何
   文档里写死的路径——那个位置取决于宿主的用户数据目录。**它不在任何入口的 `data` 里**
   （绝对路径会带出用户名与目录结构，而 `data` 是模型读得到的地方）；引擎报
   `engine.layout_invalid` / `engine.load_failed` 时，错误文案会把该目录直接写给你。
3. **别放两份同名 `MaaCore.dll`。** 这是新版真正的坑（旧版是"只放单个文件会失败"，
   这条在新版已经不成立了）：`engine_root/`、`engine_root/bin/`、`engine_root/lib/`
   三处只允许命中**一份**，命中两份直接判 `engine.layout_invalid`——
   不会"挑第一个"。

`arknights_status` 返回的 `data.error.code` 是稳定错误码（快照是逐键白名单重建的，
不含绝对路径），另有 `data.missing_pieces` 说明缺哪几件（`library` / `resource` /
`engine.json`）。逐码处置：

| 错误码 | 含义 | 你要做什么 |
|---|---|---|
| `engine.download_failed` | 网络/超时/HTTP 错误 | 检查网络后点一次 `arknights_engine_repair` |
| `engine.download_failed` (`no_space`) | 磁盘放不下 | 清出 ≈1.5 GB，再点修复 |
| `engine.hash_mismatch` | 下到的内容与 pin 住的哈希不符 | 点 `arknights_engine_repair`（带上 `clean=true` 会先清盘再重下） |
| `engine.unpack_failed` | 解压失败（压缩包异常） | 同上，清盘重下 |
| `engine.layout_invalid` | 同一个核心库在三个候选目录里命中多份 | 删掉多余的那一份，只留一份，再点修复 |

`arknights_engine_repair` 只 kick 一次并回报快照，**不接受 URL、不接受路径**——
换源必须改常量表并发版，这是刻意的安全约束。

## ADB 配置

配置只有八个键（`plugin.toml` 的 `[arknights]` 段，或插件设置页）：

```toml
[arknights]
adb_address = ""              # 模拟器地址，如 "127.0.0.1:5555"
adb_path = ""                 # adb 可执行文件；留空用 MAA 内置的 adb
adb_connect_config = "General"  # 连接配置名：General / MuMuEmulator12 / LDPlayer / …
adb_connect_extras = ""       # 连接配置的额外参数，见下面 MuMu12 的例子
verbose_diagnostics = false    # true 时 status 的 data 里多一组 instance_option_keys（只有选项名）
debug_trace = false            # 全链路 DEBUG trace；默认关闭，设置页热更新立即生效
use_env_proxy = true          # 是否沿用系统的 HTTP(S)_PROXY / ALL_PROXY（下载引擎用；ADB 不受影响）
max_inline_image_mb = 2       # 内联图片上限（MB），超过则先上传、失败降级落盘
```

五个必须知道的语义：

- **`adb_address` 留空就是不连。** 不会回落到 `5555`——各家模拟器、同一家不同版本的端口
  都不一样，写死一个数字只会让用户"照抄了还是连不上"。此时会明确告诉你"还没告诉我地址，
  所以我根本没去连"（错误码 `adb.address_missing`）。
- **`adb_connect_config` 决定走哪条连接路径。** 不同模拟器的连接参数完全不同；留空或空串
  回落 `General`。**不做白名单校验**（MAA 上游会新增模拟器，锁清单只会把"上游支持了"
  变成"我们拒了"）。填错的表现不一定"连不上"：按上游配置的差异，可能是"能用但不稳"
  （截图慢、偶发失败），也可能是直接连不上 —— 所以它和 `link_state` 一起出现在
  `arknights_status` 的 `data` 里，方便当场核对是不是填错了。
- **`adb_connect_extras` 只给需要的配置用。** 两种写法等价：
  - 纯路径（MuMu12 的典型写法，等价于 `{"path": <它>}`）：
    `adb_connect_extras = "D:/Program Files/Netease/MuMuPlayer-12.0"`
  - JSON 对象（上游要多个键时）：`adb_connect_extras = '{"path": "D:/…/MuMuPlayer-12.0"}'`

  MuMu12 的完整例子：

  ```toml
  adb_address = "127.0.0.1:16384"        # MuMu12 常见端口（以模拟器里显示的为准）
  adb_connect_config = "MuMuEmulator12"
  adb_connect_extras = "D:/Program Files/Netease/MuMuPlayer-12.0"
  ```

  **填坏了不会让插件起不来**：半截 JSON / 数组这类形态会被丢弃（降级为"不传 extras"）
  并记一条 warning；以 `{` 开头却解析失败的串**不会**被当成路径硬塞给 MAA——
  那会表现成"连上了但截图很怪"，比"没配 extras"难查得多。
- **引擎路径不可配置。** 没有 `resource_dir` / `maa_root` 这类键（旧版有，已删除）。
  引擎只有 `data_path("maa")` 一个位置。这个**绝对路径不会出现在任何入口的 `data` 里**
  （`data` 是模型读得到的地方，路径会带出用户名与目录结构）：插件启动时会把它记进日志
  （`arknights engine root: …`），而"包该放哪"这句话由引擎报错时的文案说出来
  （`engine.layout_invalid` / `engine.load_failed` 那两条会直接给出位置）。
- **`debug_trace` 只用于排查。** 它通过独立 logger `arknights_plugin.trace` 记录入口入参/返回、
  图片路由（只记长度）、存储与推送结果，设置页热更新后立即生效；默认 `false` 时不产生这些 trace。
  **隐私提醒：日志可能含对话与账号信息，默认关闭，排查完就关。** 图片字节永不写入日志，路径按既有口径脱敏。

**资源加载范围：只支持国服官服。** MaaCore 没有任何 C API 能查询"当前连的是哪个客户端"
（客户端类型是识别阶段模板匹配出来的内部状态），所以插件把范围写成**声明**：
`arknights_status` 的 `data.client_scope` 恒为 `cn-official`，而 `resource.missing` /
`resource.load_rejected` / `instance.create_failed` 这三条资源族失败的文案里会直接写明
"只支持国服官服"。外服/渠道服的客户端资源与官服不是同一套，在资源加载这一关一定过不去。

**改配置什么时候生效？** 取决于你从哪儿改：

| 改法 | 生效时机 | 说明 |
|---|---|---|
| 插件设置页的配置项 | **立即**（无需重载） | 宿主发 `CONFIG_UPDATE` → 插件 `config_change` 钩子直接用宿主递进来的**深合并后配置**（不再自己去读一次，省一次 IPC，也避免"读失败就把配置清空"）；`adb_*` 与三个派生项（`verbose_diagnostics` / `debug_trace` / `max_inline_image_mb`）都是**现读**的，下一次入口调用就用新值 |
| 直接编辑 `plugin.toml` | **需要重载插件**（重载会重启插件进程） | 手动改文件不会触发 `config_change`，`startup` 只在进程启动时读一次 |
| **删掉**某个配置项 | **需要重载插件** | 热更新传过来的是"深合并"结果：被删的键仍带着上一份值，钩子看不到"它没了"。想让默认值回来，只能重载（或重载后在设置页显式填默认值） |

一个边角：宿主当前的"永久保存"模式还没实现（会返回 `permanent_not_implemented`），
所以设置页的改动只保证**当前进程内**生效；重启进程后以 `plugin.toml` 为准。
另外**读配置失败不再等于"配置全空"**：读不到时插件保留上一份值并记一条 warning，
第一次入口调用还会再试一次 —— 用户不会因为一次 IPC 抖动就丢掉所有设置。

## 7 个入口

| 入口 ID | 功能 | 超时预算 | 说明 |
|---|---|---|---|
| `arknights_capture` | 截图 | 30 s | 小图内联进聊天窗，大图先上传（上传超时 10 s）；上传不可用时落盘并只说"已存到缓存目录"。**只有图真的进了聊天窗才算成功**：推送被拒（`backpressure` / `transport_error` / `payload_too_large`）时入口返回失败并区分"没图可发"与"发了没上线"，后者会告诉你"过一会儿再发一次"或"只能把图变小"。`save=true` 另存一份，**此时才**在 `data.path` 里给绝对路径（不进聊天窗） |
| `arknights_status` | 引擎状态 | SDK 默认 | 七态 / 下载进度 / 设备连接 / 最近故障码。**恒成功**——查状态本身不会失败。同时注册了 `llm_tool`，模型可直接查进度 |
| `arknights_analyze_stage` | 关卡分析 | 60 s | 给了 `stage`（如 `1-7` / `第1章 1-7` / `CE-5`）就做纯文本分析，不依赖设备；**不给不会截图**（OCR 未接线），只回通用建议 + `ocr_error_code="ocr.not_wired"` |
| `arknights_roguelike_advice` | 肉鸽建议 | 30 s | 集成战略的启发式建议，最多三条。**纯静态知识，不联网、不读设备** |
| `arknights_memory` | 陪玩记忆 | SDK 默认 | 只汇总**最近分析过的关卡**（`last_stage`）；干员 / 仓库识别本轮未接，那两个字段恒为 `null`。读失败一律回落 `null`，不报错 |
| `arknights_reconnect` | 重新连接 | 45 s | 按 `adb_address` + `adb_connect_config` 重连；地址为空会明确说"没去连"，绝不回落 5555。**永远真重连**（`force=True`，不复用旧会话）—— 设备"假活"时点它才有意义；幂等短路只发生在启动期那次连接 |
| `arknights_engine_repair` | 修复引擎 | 280 s | 重试 / 强制重下 / 卡住时恢复；`clean=true` 先 `purge()` 清盘再下 |

宿主对单个入口的上限是 300 s，所以最贵的修复入口取 280 s 留余量。
入口既可以在插件详情「入口点」手动触发，也可以由宿主 Agent 按需调用
（`arknights_capture` / `arknights_status` / `arknights_analyze_stage` /
`arknights_roguelike_advice` 同时注册了 `llm_tool`，可由模型直接调用。
`arknights_reconnect` / `arknights_engine_repair` **故意不注册**：那两条会赋予模型
"强制断链"和"重下 295 MB"的权限，与只读陪玩的边界冲突）。

## 引擎七态

`arknights_status` 返回的 `state` 是下面七个值之一：

| 状态 | 含义 | 下一步 |
|---|---|---|
| `absent` | 本地没有可用引擎（首次运行 / 用户清空 / **下载或校验或解压失败后回退到这里**） | 下次启动会自动重试；也可直接点 `arknights_engine_repair` |
| `downloading` | 正在后台下载归档 | 等；`data.download_progress` 是百分比 |
| `verified` | 归档已落盘且 SHA256 匹配 | 自动继续解压 |
| `unpacked` | 解压完成，核心库 + `resource/` 齐备 | 自动继续装载 |
| `loaded` | 动态库加载 + 符号绑定 + `AsstLoadResource` + 实例创建全部成功 | 还没连设备 |
| `ready` | 以上全部 + ADB 已连接 | 可正常使用 |
| `failed` | 需要人工干预的终态（`last_error` 非空）：装载失败，或核心库在多处命中 | 按错误码处置；手动放置后点修复即可恢复 |

关键区别：**下载类失败回 `absent`（可重试、不会把插件困在 `failed`）**，
`failed` 只留给"装载失败 / 布局歧义"这类必须有人动手的情况。

## 常见问题

**Q1：首次启动后一直显示 `downloading`，进度不动。**
先检查到 `github.com` 的网络。插件**默认沿用**系统的 `HTTPS_PROXY` / `HTTP_PROXY` /
`ALL_PROXY`（`use_env_proxy = true`）—— 国内网络下没有代理基本拉不到 Release；
设成 `false` 才会显式挂空 `ProxyHandler` 只走直连。

> 这个开关走"能力探测"：只有当 runtime 的构造签名支持 `use_env_proxy` 时才会下发
> （旧版 runtime 上这个键不生效、行为等于直连），插件不会因此启动失败。
> 连代理也救不了时，按 Q2 手动放置引擎。

**Q2：我想手动放置引擎（或下载一直失败）。**

1. 找路径：插件启动时会往日志里写一行 `arknights engine root: <绝对路径>`；若之前已经报过
   `engine.layout_invalid` / `engine.load_failed`，那条错误文案里也直接给了这个目录。
   （它**不会**出现在任何入口的 `data` 里——`data` 是模型读得到的地方，绝对路径会带出用户名。）
2. 从 MAA 官方 Release 下载 `MAA-v6.22.0-win-x64.zip` 并**解压到那个目录**，
   也就是让目录里直接出现 `MaaCore.dll` 和 `resource/`（`MaaCore.dll` 放在
   `engine_root/`、`engine_root/bin/` 或 `engine_root/lib/` 都可以，但**只能有一份**）；
3. 调一次 `arknights_engine_repair`，运行时发现"核心库 + `resource/` 齐备"就会补写标记进 `unpacked`，
   不需要任何"导入路径"入口。

注意资源与引擎**必须同版本**：旧版 `resource/` 配新版核心库会以 `resource.load_rejected`
或 `engine.load_failed` 报错。

**Q3：ADB 连不上。**

1. 先确认 `adb_address` 不是空的——空值表示"没去连"，不是"连不上"；
2. 自己跑一次 `adb connect <host:port>` 看是否通；模拟器重启后端口常常会变；
3. 按错误码区分：`adb.connect_timeout`（连接超时，运行时默认 10 秒）/ `adb.disconnected`
   （曾经连上，掉了）/ `adb.address_missing`（没配地址）；
4. 改用 `adb_path` 指定你自己的 adb（留空则用 MAA 内置的那一份）；
5. **MuMu12 / LDPlayer 这类模拟器建议填连接配置**：`adb_connect_config = "MuMuEmulator12"`
   （MuMu12 常见端口 `16384`，以模拟器里显示的为准）+ `adb_connect_extras` 指向模拟器
   安装目录，见上面「ADB 配置」。只填 `General` 也可能连上，但这时走的是通用推断
   （部分模拟器要求指定安装目录才能用自带 adb）；
6. 断线之后 `arknights_status` 会显示 `state=loaded` + `link_state=disconnected`，
   最近故障码是 `adb.disconnected` —— 这时才需要重连；`state` 显示 `ready` 就说明链路是好的。

**Q4：`MaaCore.dll` 手动放进去了还是 `failed`。**
大概率是"命中多份"：同一个核心库同时出现在 `engine_root/` 和 `bin/` 里，运行时会判歧义
（`engine.layout_invalid`）而不是随便挑一个。删到只剩一份再点修复。

**Q5：连拍三张截图都失败，只收到一条提示？**
这是刻意的节流：截图失败路径带 `dedupe_key`（`capture:fail:<错误码>`），同一个故障码
在同一个消息窗里只推一次，避免同一句话刷三屏。成功截图**不做**去重——连拍就是要连拍。
另外只有推送真正成功（`submitted=true`）才会记住 key，所以一次失败的推送不会把后续同类
消息永久节流掉。

## 数据说明

- 引擎本体、MAA 日志与调试图片都落在 `data_path("maa")`（MAA 的 `user_dir` 也指向它），
  不写系统临时目录、不写源码目录。
- `arknights_capture(save=true)` 的另存副本写到 `cache_path("maa")`，可随时整体清理。
- 记忆只有三个键值：`operators_cache` / `depot_cache` / `last_stage`，由宿主 `store` 持久化
  （`plugin.toml` 里 `[plugin.store] enabled = true` 已开启）。**本轮只有 `last_stage` 有
  写入方**（关卡分析且**该关卡真的在内置表里**时；库外的代号不记），另外两个要等干员 /
  仓库识别接上，现在恒为 `null`。读写失败一律回落 `None`，不影响入口成败。
- 仓库里**不含**任何引擎二进制或 `resource/`（见 `.gitignore`）；`data/` / `cache/` /
  `resource/` / `*.zip` / `*.dll` 全部不入库。

### 权限需求

真实能力清单（就这几条，不写"需要网络"这种笼统说法）：

1. **外网下载引擎**：`urllib` 只访问 `github.com` / `objects.githubusercontent.com` /
   `release-assets.githubusercontent.com`（https；白名单写死在 `maa/provision.py:ALLOWED_HOSTS`），
   跟随 302 到资产主机。默认沿用系统代理，因此会读 `HTTP(S)_PROXY` / `ALL_PROXY`
   （`use_env_proxy = false` 可关掉）。
   声明的三个 `hosts` 是**插件自己要访问的 URL 主机**，仅供面板展示，宿主今天不据此校验
   任何连接（门禁未开启）。开启系统代理时，真正建立 TCP 连接的是**代理主机**，因此隐私面板 /
   审计里记录的网络目标可能显示为代理地址而非 `github.com` —— 这不代表连接到了别的服务。
2. **`ctypes` 加载 DLL**：从 `data_path("maa")` 加载 `MaaCore.dll` 及其随包依赖。
   静态扫描把它记为 `native_loader` 盲点——**宿主词表里没有"加载本机库"这个权限 id，声明不了**，
   这一条只能靠盘外手段约束（见下）。
3. **写插件自己的数据目录**：`data_path("maa")`（引擎本体、MAA 日志）与 `cache_path("maa")`
   （截图 / 校验归档）。这两处都在宿主的插件存储目录内，属免声明范围
   （`system.fs:write` 的语义是"写插件数据目录**以外**的文件"，本插件不写那里）。
4. **读用户配置**：走宿主 `config.dump()` 读 `[arknights]` 段的 8 个白名单键（不整包透传），
   不是文件读，同样不需要 `system.fs:read`。

清单里声明了三项（`system.network:connect`、`system.env:read`、
`plugin_sdk.main_agent.messages:push`，均写清 reason；网络带三个 hosts）。
**这套声明今天不拦截任何调用**：宿主的两道执行开关（`capability_gate.REFUSES_CALLS`、
`system_audit.REFUSES_SYSTEM_USES`）都还是 `False`。当前的实际效力只有三条：
`neko-plugin check` / 市场 CI 的"声明 vs 扫描"比对（明确用到却没声明是 error）、
隐私面板里"声明了没用到 / 用了没声明"的比对与 `system_use` 审计留痕、
以及将来门禁打开时"未声明 = 拒绝"。**声明是为了可审计、为了门禁一开就正确，不是今天就挡住了谁。**

**真正的兜底是另外两件事，而且它们今天就在生效**：下载包的 `sha256` 固定值校验
（哈希不符当场删包）与 `https + 主机白名单`（表外主机直接 `REJECTED_SCHEME`，
不降级、不重试、不跟随到白名单外）。

它不需要管理员权限、不注册服务、不监听端口。

## 已知限制

如实列出，不含"计划中"的乐观表述：

- **只支持国服官服**（`client_scope = "cn-official"`）。MaaCore 没有查询客户端类型的 C API，
  所以这条是**声明**而不是检测：外服/渠道服的表现是资源加载失败
  （`resource.missing` / `resource.load_rejected` / `instance.create_failed`），
  那三条文案里会直接写明范围。本版暂不做多服资源分发（体积翻倍）。
- **OCR 链路未接线。** `arknights_analyze_stage` 在不给 `stage` 时会返回
  `ocr_ok=false` + `ocr_error_code="ocr.not_wired"`，**不会假装识别成功**，也**不会截图**
  （截了也没有识别出口，只是白跑一次 ADB 往返）。想分析关卡请显式传 `stage`
  ——这条路径是纯静态知识，不依赖设备。
- **只有 `windows-x64` 走自动安装。** `KNOWN_RELEASES` 里目前只 pin 了这一个平台；
  Linux / macOS 会落到 `engine.platform_unsupported`，只能按 Q2 手动放置
  （语义是"没有自动安装通道"，不是"这机器绝对跑不了"）。
- **进度不主动上报。** 没有接 `report_status`，进度只能通过 `arknights_status` 查询。
- **静态知识里的数值一律留空**（`sanity` / `drops` / `bonus`），宁可少给也不给错；
  文件里用 `TODO_VERIFY` 标了待核实位置。

## 开发与测试

测试**零第三方依赖**，不需要 pytest，在**仓库根**直接跑：

```bash
python tests/test_smoke.py           # 冒烟测试（清单自洽）
python tests/test_contract.py        # 契约测试
python tests/test_contract.py --list # 列出全部用例
python tests/test_service.py         # 业务层文案 / 推送语义测试
python tests/test_lifecycle.py       # 宿主生命周期（L 组）
```

契约测试共 **135** 条（全量清单用 `--list` 看），覆盖供应链模块的
下载 / 校验 / 解压 / 并发锁 / 取消 / 脱敏等不变量，以及实例选项、连接配置透传、
会话幂等、断线事件、销毁生命周期（Stop→Destroy→Detach）与 `debug_trace` 隐私红线；
业务层 **28** 条（S01–S32），覆盖文案分档、推送判据、双通道去重与 `data` 出口消毒；
宿主生命周期 **23** 条（L01–L23），覆盖 startup 不引导、常驻循环钩子引导、跨循环取消降级、
配置热更新与关停预算。
合计 **186** 条（135 + 28 + 23），外加 1 条冒烟测试。

> **发布条件**：上面测试命令的退出码都必须为 0。未实现的用例会被记成"未实现"
> 而不是"通过"——收集器刻意不让新增用例静默跳过，所以只要"未实现"非 0 就不算通过。
>
> **静态检查（`ruff`）由 CI 守**（`verify.yml` 复用官方 Verify，锁定 `ruff==0.12.4`）。
> 本地 `ruff check .` 与 CI **不等价**：CI 带 `--ignore-noqa --isolated`，会报出本地被
> `# noqa` 和 `ruff.toml` 吞掉的告警。等价复验命令与两个 cwd 的坑见
> `docs/STATUS.md` §七；判定标准只有一条——CI 同参命令输出 `All checks passed!`。

lint（本地快查，**不能**代替上面的 CI 同参复验）：

```bash
python -m ruff check .
```

设计文档以 `docs/01-architecture.md` 为准；
供应链安全方案见 `docs/03-engine-provisioning.md`；用例计划见 `docs/02-test-plan.md`。

## 许可证与致谢

- 本仓库采用 MIT 许可证（详见根目录 `LICENSE`）。
- 引擎来自 [MaaAssistantArknights](https://github.com/MaaAssistantArknights/MaaAssistantArknights)，
  版权归 MAA 项目及其贡献者所有，具体条款以其仓库内的 `LICENSE` 为准。
- 本仓库**不分发** `MaaCore` 二进制、`resource/`、原始 GameData JSON 或游戏图片（见 `.gitignore`）：
  引擎与知识库数据均在运行期按需下载并缓存在插件数据目录中。
- **知识库数据来源与合规声明（仅供非商业、内部学习交流）**：
  - 干员/技能/关卡/材料/敌人结构化数据来自 `Kengxxiao/ArknightsGameData`（热备 `ArknightsAssets/ArknightsGamedata`），
    底层游戏数据与文本版权归**上海鹰角网络科技有限公司**所有；
  - 干员档案、语音、世界观与术语设定文本来自 [PRTS Wiki](https://prts.wiki)，
    遵循 **CC BY-NC-SA 4.0** 协议（非商业、署名、同协议共享；「泰拉大典」「黑话」「衍生作品」等特殊版块以页面创作者单独授权为准）；
  - 关卡自动作战打法参考来自 [MAA 作业站](https://prts.maa.plus) 社区上传作业，回答中标注作者与出处，仅作社区参考、不代表官方最优配队。
- 感谢 N.E.K.O 猫娘计划提供的插件运行时与 Marketplace 工作流。
