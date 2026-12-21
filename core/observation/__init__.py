# -*- coding: utf-8 -*-
"""小杰观测与治理层：数据护照、状态分类、市场环境、证据生命周期、策略卡片、热榜特征、数据源健康、AI 研究。"""
from .passport import (
    evaluate_passport, load_current_passport, make_passport, passport_from_signal,
    record_passport, save_current_passport, strict_mode,
)
from .data_status import (
    ALL_STATES, NO_SIGNAL, DATA_INSUFFICIENT, DATA_STALE, DATA_SOURCE_DEGRADED,
    COVERAGE_INSUFFICIENT, DATA_QUALITY_INVALID, SIGNAL_CANDIDATE,
    classify_data_state, data_status_summary,
)
from .evidence import STATES as EVIDENCE_STATES, record_evidence, transition, load_latest
from .market_snapshot import build_market_snapshot, load_snapshot, save_snapshot, format_snapshot
from .market_context import build_market_context, save_context, load_context, format_context
from .market_context import build_market_context as build_market_environment
from .strategy_cards import build_strategy_cards, save_cards, render_cards_markdown
from .hot_rank import build_hot_features
from .data_sources import (
    SOURCES, get_source_health, record_source_result, test_connection, format_health_report,
)
from .ai_research import run_research, guard_ai_output, provider_status, save_prompt, load_prompt

__all__ = [
    "make_passport", "evaluate_passport", "passport_from_signal", "record_passport",
    "save_current_passport", "load_current_passport", "strict_mode",
    "ALL_STATES", "NO_SIGNAL", "DATA_INSUFFICIENT", "DATA_STALE", "DATA_SOURCE_DEGRADED",
    "COVERAGE_INSUFFICIENT", "DATA_QUALITY_INVALID", "SIGNAL_CANDIDATE",
    "classify_data_state", "data_status_summary",
    "EVIDENCE_STATES", "record_evidence", "transition", "load_latest",
    "build_market_snapshot", "save_snapshot", "load_snapshot", "format_snapshot",
    "build_market_context", "build_market_environment", "save_context", "load_context", "format_context",
    "build_strategy_cards", "save_cards", "render_cards_markdown",
    "build_hot_features", "SOURCES", "get_source_health", "record_source_result",
    "test_connection", "format_health_report",
    "run_research", "guard_ai_output", "provider_status", "save_prompt", "load_prompt",
]
