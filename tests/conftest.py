# -*- coding: utf-8 -*-
"""
pytest 根配置：把项目根目录加入 sys.path，让 tests/ 下的用例可以直接
import core.* / data.* / constants，而不需要安装成包。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
