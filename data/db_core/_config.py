# -*- coding: utf-8 -*-
"""
data/db_core/_config.py — V26.88 拆分后的配置 shim

【职责】
- 加载 ``config.yaml`` 顶层配置，暴露 ``regime`` 等业务子段。
- 原 ``data/db_core.py`` 单文件时期，模块顶层 ``config = _load_yaml()`` 供业务方
  ``from data.db_core import config`` 直接读取。拆包后此符号丢失，导致
  ``core.regime_analyzer`` 等下游 ImportError。本模块做向后兼容 shim：把整份
  YAML 字典作为 ``config`` 暴露。

【设计】
- 仅读一次：模块级单例 ``CONFIG_DICT``。
- 文件不存在 / 解析失败：返回 ``{}``（与 regime_analyzer 兜底 ``_db_config = {}`` 一致）。
- 路径解析：``config.yaml`` 位于项目根目录，与 ``data/db_core/_connection.py``
  解析 ``_PROJECT_ROOT`` 同源。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Dict

_log = logging.getLogger(__name__)


def _load_yaml_config() -> Dict[str, Any]:
    """读取项目根 ``config.yaml``；失败/缺失返回 ``{}``。"""
    try:
        import yaml  # type: ignore
    except ImportError:
        _log.debug("PyYAML 缺失，data.db_core.config 返回空字典")
        return {}

    # 与 _connection.py 同样的项目根解析路径
    here = os.path.abspath(os.path.dirname(__file__))
    project_root = os.path.abspath(os.path.join(here, "..", ".."))
    yaml_path = os.path.join(project_root, "config.yaml")
    if not os.path.isfile(yaml_path):
        _log.debug("config.yaml 不存在: %s", yaml_path)
        return {}
    try:
        with open(yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            _log.warning("config.yaml 顶层不是 dict，返回空字典")
            return {}
        return data
    except Exception as e:  # noqa: BLE001
        _log.warning("config.yaml 解析失败，返回空字典: %s", e)
        return {}


CONFIG_DICT: Dict[str, Any] = _load_yaml_config()

# 对外暴露名 ``config``（与拆分前 data/db_core.py 单文件时期保持一致）
config = CONFIG_DICT