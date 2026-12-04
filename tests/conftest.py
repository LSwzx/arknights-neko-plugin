"""pytest 收集开关：只让 pytest 收集 `test_smoke.py`。

为什么需要这个文件（2026-11-14）
--------------------------------
市场发布检查 `neko_plugin_cli check -r` 会**用 pytest 跑一遍 tests/**。而本仓库的
两套真用例不是 pytest 用例：

* 它们有自己的注册表、收集期闸门与退出码语义（`tests/_runner.py`：0 全绿 /
  1 有失败 / 2 收集期不一致 / 3 有未实现或阻塞），入口是
  ``python tests/test_contract.py``，不是 pytest 的 fixture 模型；
* 其中若干条是 **Windows 专属机制**回归（`LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR`、
  `GetModuleHandle`、`_dll_dir_handle` 生命周期），在 Linux runner 上必然红。

被 pytest 误收集的后果是：check -r 报"tests failed with exit code 1"，
而实际既不是回归、也不是本插件的问题 —— 是入口搞错了（实测 6 failed / 121 passed，
失败的 6 条全是 Windows 专属或按 POSIX 路径断言）。

所以这里显式只保留 pytest 形状的冒烟用例；三套真用例（合计 179 条）仍按文档跑：

    python tests/test_contract.py     # 131 条
    python tests/test_service.py      # 26 条
    python tests/test_lifecycle.py    # 22 条（L 组：复刻宿主三次 asyncio.run）

条数**会随用例增长**，别照抄：先跑 `python tests/test_x.py --list | tail -1`
取真值（A1920 复审时这三个数字已经跟实际对不上了）。

`_mut_*.py` / `_fakelib.py` / `_fakesdk.py` / `_runner.py` / `_bootstrap.py`
不匹配 `test_*.py`，本来就不会被收集，列在这里只是把意图写死，防止将来有人改
文件名时踩回去。`test_lifecycle.py` 与上面两套同理：它有自己的一套注册表与
`--id/--only/--list` 入口，而且 L 组刻意复刻的是**宿主的三个事件循环代际**；
被 pytest 收进来只会得到一份"看着绿、却绕过了收集期一致性闸门"的假保证。
"""

collect_ignore = [
    "test_contract.py",
    "test_service.py",
    "test_lifecycle.py",
    "_bootstrap.py",
    "_fakelib.py",
    "_fakesdk.py",
    "_runner.py",
    "_mut_a.py",
    "_mut_matrix.py",
    "_mut_p.py",
    "_mut_r.py",
    "_mut_s.py",
]
