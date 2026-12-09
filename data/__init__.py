# -*- coding: utf-8 -*-
"""data/__init__.py

【V26.88+10-8 修复】`data/` 原本是 namespace package (无 __init__.py), 旧代码
`import data.data_fetcher as ...` 在某些解析路径下会因为 namespace 解析找不到
`data_fetcher` 子模块而 ModuleNotFoundError. 实际 data.data_fetcher 是
data.fetcher 包内部通过 sys.modules 别名注册出来的, 但 namespace package 不会
主动触发子包初始化, 所以 import data.data_fetcher 会先走 namespace 解析失败.

本 __init__.py 显式触发 data.fetcher 初始化, 让 data.data_fetcher 别名被注册,
并通过包属性挂载让 `data.data_fetcher` 在 import 和属性访问两条路径都通.
"""
import sys as _sys

# 触发 data.fetcher 包初始化 (其 __init__.py 末尾会注册 data.data_fetcher 别名到 sys.modules)
from data import fetcher as _fetcher  # noqa: F401

# 把 sys.modules 里的别名同步挂到本包的属性字典上, 让 `data.data_fetcher` 作为
# 属性访问也可用 (verify_system.py:217 用 __import__ 拿模块, 但业务侧有时
# 仍可能写 `import data.data_fetcher; data.data_fetcher.sync_recent_days(...)`).
_aliased = _sys.modules.get("data.data_fetcher")
if _aliased is not None:
    _sys.modules[__name__].data_fetcher = _aliased  # type: ignore[attr-defined]
