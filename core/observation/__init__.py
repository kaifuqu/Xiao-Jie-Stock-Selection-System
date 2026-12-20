# -*- coding: utf-8 -*-
"""小杰观测与治理层：数据护照、证据生命周期、市场快照、策略卡片、热榜特征、AI 研究。"""
from .passport import (
    evaluate_passport, load_current_passport, make_passport, passport_from_signal,
    record_passport, save_current_passport, strict_mode,
)
from .evidence import STATES as EVIDENCE_STATES, record_evidence, transition, load_latest
from .market_snapshot import build_market_snapshot, load_snapshot, save_snapshot, format_snapshot
from .strategy_cards import build_strategy_cards, save_cards, render_cards_markdown
from .hot_rank import build_hot_features
from .ai_research import run_research, guard_ai_output, provider_status, save_prompt, load_prompt

__all__ = [
    "make_passport", "evaluate_passport", "passport_from_signal", "record_passport",
    "save_current_passport", "load_current_passport", "strict_mode",
    "EVIDENCE_STATES", "record_evidence", "transition", "load_latest",
    "build_market_snapshot", "save_snapshot", "load_snapshot", "format_snapshot",
    "build_strategy_cards", "save_cards", "render_cards_markdown",
    "build_hot_features", "run_research", "guard_ai_output", "provider_status",
    "save_prompt", "load_prompt",
]
