<#
.SYNOPSIS
    检查本插件仓库的目录名是否满足宿主要求；需要时改名（显式 -Rename）。
    附带一个 -Junction 分支，用于理解宿主为什么不吃 junction。

.DESCRIPTION
【背景：宿主的判据是严格字符串相等】

    plugin/server/application/plugins/project_sources.py:78（2026-11 宿主快照）
        if source_dir.name != source.plugin_id:
            raise ValueError(
                f"Project directory must be named after its plugin ID '{source.plugin_id}', "
                f"not '{source_dir.name}'"
            )

本机宿主没有把 "-" 归一化成 "_" 的兼容逻辑，所以仓库目录叫 neko-plugin
或 arknights-neko-plugin 都会被拒，报：
    Project directory must be named after its plugin ID 'arknights_neko_plugin'

【为什么默认只做预检】

宿主的添加入口在比名字之前先 resolve 路径：

    plugin/server/application/plugin_projects.py:148-158（2026-11 宿主快照）
        def _existing_directory(path, code, label):
            directory = Path(path).expanduser()
            ...
            directory = directory.resolve(strict=True)

Windows 上 Path.resolve() 会穿透 junction。本机实测（宿主 venv + Python 3.13.14，
直接调宿主自己的 inspect_source_directory）：

    inspect_source_directory(<junction>)            -> REJECT … not 'neko-junction-test'
    inspect_source_directory(<junction>.resolve())  -> REJECT … not 'neko-plugin'
    inspect_source_directory(<真实同名目录>)         -> OK   arknights_neko_plugin

即 junction 无论是否被解析都过不了名字检查 —— 本机唯一可行解是
**让仓库目录本身叫 arknights_neko_plugin**。所以本脚本默认只报告 + 给命令，
不替用户移动目录。

【三种用法】
    （默认）     只读预检：打印目录名 / plugin.id / 判定 / 可直接复制的改名命令。
    -Rename      真的改名。前置条件全部满足才动，且只调 Rename-Item：
                 · 源目录必须含 plugin.toml，且其 id == 目标目录名；
                 · 目标名已被占用 -> 拒绝（exit 2），不删除任何东西；
                 · 改名失败（编辑器/终端占用目录等）-> 明确提示并 exit 6；
                 · 绝不删除、绝不复制、绝不移动用户文件（只改自己这一层目录名）。
    -Junction    建一个名字正确的 junction（原实现保留）。注释见下方分支：
                 本机宿主会 resolve 穿透，**不会被接受**，仅供理解机理/其它工具使用。

【退出码】
    0 通过 / 改名成功 / junction 就绪或创建成功
    2 目标路径已被占用（真实目录或文件）—— 不做任何删除
    3 junction 指向别处且未加 -Force
    4 junction 创建后自检不通过
    5 找不到 plugin.toml（不像插件仓库根）
    6 改名失败（目录被占用 / 权限不足）

.PARAMETER Rename
    实际把仓库目录改名为 plugin.toml 里的 id。不加则只预检。

.PARAMETER Junction
    改为创建同名 junction（默认 <仓库父目录>\<plugin.id>）。仅机理参考。

.PARAMETER Path
    仅 -Junction 时有效：联接路径，默认 <仓库父目录>\<plugin.id>。

.PARAMETER Force
    仅 -Junction 且目标已是同名 junction 时有效：先移除该链接（只删链接）再重建。
#>

[CmdletBinding()]
param(
    [switch]$Rename,
    [switch]$Junction,
    [string]$Path,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'

$DefaultPluginId = 'arknights_neko_plugin'

# ---- 定位仓库根（不写死任何绝对路径） --------------------------------------
$RepoRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$RepoRoot = $RepoRoot.TrimEnd([char[]]@('\', '/'))
$RepoName = Split-Path -Leaf $RepoRoot
$RepoParent = Split-Path -Parent $RepoRoot

$Manifest = Join-Path $RepoRoot 'plugin.toml'
if (-not (Test-Path -LiteralPath $Manifest -PathType Leaf)) {
    Write-Host ("[错误] {0} 里没有 plugin.toml，无法确认这是插件仓库根。" -f $RepoRoot) -ForegroundColor Red
    exit 5
}

# 以 plugin.toml 的 id 为准；读不到才回落到脚本默认值。
$PluginId = $DefaultPluginId
$IdFromManifest = $false
$manifestText = Get-Content -LiteralPath $Manifest -Raw -Encoding UTF8
$idMatch = [regex]::Match($manifestText, '(?m)^\s*id\s*=\s*"([^"]+)"')
if ($idMatch.Success) {
    $PluginId = $idMatch.Groups[1].Value
    $IdFromManifest = $true
}
$TargetName = $PluginId
$TargetPath = Join-Path $RepoParent $TargetName

function Write-StartupReminders {
    Write-Host
    Write-Host '启动相关的两条硬事实（不是插件缺陷）：' -ForegroundColor Cyan
    Write-Host '  * 源码目录方式加载的插件宿主不会自动启动：加载后到插件中心手动点「启动」；'
    Write-Host '  * 首次安装即使 plugin.toml 写了 auto_start = true，也要在插件中心手动打开一次'
    Write-Host '    「自动启动」——宿主安装安全闸（autostart_approvals.py），清单配置改不动它。'
    Write-Host '  * 不启动时 on_startup 不跑，表现就是「加进去了但没反应」。'
}

function Write-NextSteps {
    param([Parameter(Mandatory = $true)][string]$Directory)
    Write-Host
    Write-Host '下一步：' -ForegroundColor Cyan
    Write-Host ("  1) 在 N.E.K.O「插件开发 → 加载源码目录」里选择：{0}" -f $Directory)
    Write-Host ("  2) 目录名必须是 {0}（= plugin.toml 的 plugin.id），宿主严格相等、不认连字符。" -f $TargetName)
    Write-Host '  3) 加载后到插件中心手动点「启动」（源码目录不会自动启动）。'
}

function Get-JunctionTarget {
    param([Parameter(Mandatory = $true)][string]$LinkPath)

    $item = Get-Item -LiteralPath $LinkPath -Force
    if (-not ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) { return $null }
    $raw = $item.Target
    if ($null -eq $raw) { return $null }
    if ($raw -is [array]) { $raw = $raw[0] }
    $raw = [string]$raw
    if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
    # PS 5.1 可能带 \??\ 前缀，去掉后按完整路径比较。
    $raw = $raw -replace '^\\\?\?\\', ''
    try { $full = [System.IO.Path]::GetFullPath($raw) } catch { return $null }
    return $full.TrimEnd([char[]]@('\', '/'))
}

# ===========================================================================
# 分支一：预检（默认）
# ===========================================================================
if ((-not $Rename) -and (-not $Junction)) {
    $NameOk = ($RepoName -eq $TargetName)

    Write-Host ("仓库根        ：{0}" -f $RepoRoot)
    Write-Host ("目录名        ：{0}" -f $RepoName)
    if ($IdFromManifest) {
        Write-Host ("plugin.toml id：{0}" -f $PluginId)
    }
    else {
        Write-Host ("plugin.toml id：<未读到，回落默认值> {0}" -f $PluginId) -ForegroundColor Yellow
    }
    Write-Host

    if ($NameOk) {
        Write-Host ('判定          ：通过 —— 目录名 = plugin.id，可以直接在「加载源码目录」里选它。') -ForegroundColor Green
        Write-NextSteps -Directory $RepoRoot
        Write-StartupReminders
        exit 0
    }

    Write-Host ('判定          ：必须改名 —— 目录名「{0}」≠ plugin.id「{1}」；' -f $RepoName, $TargetName) -ForegroundColor Yellow
    Write-Host '                宿主是严格字符串相等，不认连字符，也不吃 junction（会被 resolve 穿透）。'
    if (Test-Path -LiteralPath $TargetPath) {
        Write-Host ("注意          ：目标名已被占用：{0}" -f $TargetPath) -ForegroundColor Yellow
        Write-Host '                直接用 -Rename 会被拒绝（脚本不删任何东西）；请先自行处理该目录。' -ForegroundColor Yellow
    }
    Write-Host
    Write-Host '可直接复制的改名命令：' -ForegroundColor Cyan
    Write-Host ("    Rename-Item -LiteralPath '{0}' -NewName '{1}'" -f $RepoRoot, $TargetName)
    Write-Host '或按正确名字重新 clone：' -ForegroundColor Cyan
    Write-Host ("    git clone <远程地址> {0}" -f $TargetName)
    Write-Host
    Write-Host '（本脚本默认只报告：不改名、不建链接、不删任何东西。要它代做改名就加 -Rename。）'
    Write-StartupReminders
    exit 0
}

# ===========================================================================
# 分支二：改名（-Rename）
# ===========================================================================
if ($Rename) {
    if ($Junction) {
        Write-Host '[错误] -Rename 与 -Junction 不能同时用（一个是改名，一个是建链接）。' -ForegroundColor Red
        exit 1
    }
    if (-not [string]::IsNullOrWhiteSpace($Path)) {
        Write-Host '[提示] -Rename 的目标恒为 <仓库父目录>\<plugin.id>，忽略 -Path。' -ForegroundColor Yellow
    }

    Write-Host ("仓库根        ：{0}" -f $RepoRoot)
    Write-Host ("目录名        ：{0}" -f $RepoName)
    Write-Host ("plugin.toml id：{0}" -f $PluginId)
    Write-Host

    if ($RepoName -eq $TargetName) {
        Write-Host ('[已通过] 目录名已经等于 plugin.id，不需要改名。') -ForegroundColor Green
        Write-NextSteps -Directory $RepoRoot
        exit 0
    }

    # 前置校验：源目录必须是插件仓库根（上面已查 plugin.toml）；id 必须与目标名一致。
    if ($IdFromManifest -and ($PluginId -ne $TargetName)) {
        Write-Host ("[错误] plugin.toml 的 id（{0}）与预期目标名（{1}）不一致，拒绝改名。" -f $PluginId, $TargetName) -ForegroundColor Red
        exit 5
    }
    if (Test-Path -LiteralPath $TargetPath) {
        Write-Host ("[错误] 目标名已被占用：{0}" -f $TargetPath) -ForegroundColor Red
        Write-Host '       本脚本不删除、不移动已有内容。请先自行确认/处理该目录，或手动改名。' -ForegroundColor Red
        Write-Host '       未做任何改动。' -ForegroundColor Red
        exit 2
    }

    Write-Host ("[改名] {0}" -f $RepoRoot)
    Write-Host ("    -> {0}" -f $TargetPath)
    try {
        Rename-Item -LiteralPath $RepoRoot -NewName $TargetName -ErrorAction Stop
    }
    catch {
        Write-Host '[错误] 改名失败。' -ForegroundColor Red
        Write-Host ("       原因：{0}" -f $_.Exception.Message) -ForegroundColor Red
        Write-Host '       最常见的原因是目录正被占用：' -ForegroundColor Red
        Write-Host '         · 当前终端/Shell 的工作目录就在该目录里面（先 cd 出去再跑）；' -ForegroundColor Red
        Write-Host '         · 编辑器/IDE 打开了该目录（关闭 VS Code 工作区窗口或切到别的文件夹）；' -ForegroundColor Red
        Write-Host '         · 资源管理器停在该目录，或其中某个文件被别的程序打开。' -ForegroundColor Red
        Write-Host '       关闭占用后再跑一次；目录名与内容都保持原样，未发生半截改名。' -ForegroundColor Red
        exit 6
    }

    if (-not (Test-Path -LiteralPath $TargetPath -PathType Container)) {
        Write-Host ("[错误] 改名后校验失败：{0} 不存在。" -f $TargetPath) -ForegroundColor Red
        exit 6
    }

    Write-Host ('[成功] 已改名：{0}' -f $TargetPath) -ForegroundColor Green
    Write-Host
    Write-Host '改名后的注意事项：'
    Write-Host '  · git 仓库在 .git 里，随目录一起移动，不需要重配 remote；'
    Write-Host '  · 旧路径的书签、快捷方式、IDE 工作区、写死旧路径的脚本都要改成新路径；'
    Write-Host '  · 本脚本的位置也变了：以后从这里跑。'
    Write-NextSteps -Directory $TargetPath
    exit 0
}

# ===========================================================================
# 分支三：junction（-Junction）
#
# 保留这个分支只是为了"看懂机理"，不是推荐做法：
#   宿主添加入口先 Path.resolve(strict=True)（plugin_projects.py:153），
#   Windows 上 resolve 会穿透 junction，名字又变回真实目录名，
#   于是 project_sources.py:78 的严格相等检查仍然失败（本机实测已确认）。
# 真要用就先想清楚为什么宿主要求"目录名 == plugin.id"。
# ===========================================================================
$Target = $Path
if ([string]::IsNullOrWhiteSpace($Target)) {
    $Target = $TargetPath
}
elseif (-not [System.IO.Path]::IsPathRooted($Target)) {
    $Target = Join-Path (Get-Location).ProviderPath $Target
}
$Target = [System.IO.Path]::GetFullPath($Target).TrimEnd([char[]]@('\', '/'))

Write-Host ("仓库根：{0}" -f $RepoRoot)
Write-Host ("目标  ：{0}" -f $Target)
Write-Host

$Existing = Get-Item -LiteralPath $Target -Force -ErrorAction SilentlyContinue
if ($null -ne $Existing) {
    $IsLink = [bool]($Existing.Attributes -band [System.IO.FileAttributes]::ReparsePoint)

    if (-not $IsLink) {
        Write-Host ("[错误] {0} 已存在，而且它不是一个 junction（是真实目录或文件）。" -f $Target) -ForegroundColor Red
        Write-Host '       本脚本不删除、不移动任何已有内容（-Force 也不删真实目录）。' -ForegroundColor Red
        exit 2
    }

    $LinkTarget = Get-JunctionTarget -LinkPath $Target
    if ($null -eq $LinkTarget) {
        Write-Host ("[错误] {0} 是 junction，但读不出它指向哪里，无法安全判定。" -f $Target) -ForegroundColor Red
        exit 3
    }

    if ($LinkTarget -ieq $RepoRoot) {
        Write-Host ('[已就绪] {0} 已是指向本仓库的 junction，无需改动。' -f $Target) -ForegroundColor Green
        Write-Host ('         指向：{0}' -f $LinkTarget)
        Write-Host '         （提醒：本机宿主会 resolve 穿透 junction，这个链接不会被接受，见 -Junction 注释。）' -ForegroundColor Yellow
        exit 0
    }

    if (-not $Force) {
        Write-Host ("[错误] {0} 已存在，但指向别处：{1}" -f $Target, $LinkTarget) -ForegroundColor Red
        Write-Host '       本脚本不删除任何东西。确认要替换这条链接时加 -Force（只删链接本身）。' -ForegroundColor Red
        exit 3
    }

    # 只移除链接本身：对 junction 调用 Delete() 不会递归删除目标内容。
    $Existing.Delete()
    Write-Host ("[覆盖] 已移除旧的 junction 链接（{0}），其指向的内容未被触碰。" -f $LinkTarget) -ForegroundColor Yellow
}

$TargetParent = Split-Path -Parent $Target
if (-not (Test-Path -LiteralPath $TargetParent -PathType Container)) {
    New-Item -ItemType Directory -Path $TargetParent -Force | Out-Null
    Write-Host ("[创建] 父目录 {0}" -f $TargetParent) -ForegroundColor Yellow
}

New-Item -ItemType Junction -Path $Target -Target $RepoRoot -ErrorAction Stop | Out-Null

$Created = Get-Item -LiteralPath $Target -Force
$CreatedIsLink = [bool]($Created.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
$CreatedTarget = Get-JunctionTarget -LinkPath $Target
if ((-not $CreatedIsLink) -or ($null -eq $CreatedTarget) -or ($CreatedTarget -ine $RepoRoot)) {
    Write-Host ("[错误] junction 创建后自检未通过：{0} -> {1}" -f $Target, $CreatedTarget) -ForegroundColor Red
    exit 4
}

Write-Host ('[已创建] {0}  ->  {1}' -f $Target, $RepoRoot) -ForegroundColor Green
Write-Host '（提醒：本机宿主会 resolve 穿透 junction，因此这个链接**不会被接受**；' -ForegroundColor Yellow
Write-Host '  真要让宿主加载，请用默认模式看判定，再按上面的改名命令处理。）' -ForegroundColor Yellow
exit 0
