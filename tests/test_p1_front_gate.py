# -*- coding: utf-8 -*-
"""
P1 前端闸（core.p1_front_gate）测试。

【为什么必须测这一层】
P2–P5 四套战法都跑在 P1 底仓票源上。原实现里 P1 兼任「前端闸」：
平滑分不达标 → 战法循环整段 continue；市值不达标 → 整票 continue；
战法入口还有一份 P1 地板。结果是**战法的命中由 P1 决定**，而不是由战法决定。

用户口径：P2/P3/P4/P5 战法选出来的票，P1 不作前端拦截，以战法条件为准。

本文件固定三件事：
  A. 缺省/配置损坏时必须回落到旧行为（不得因配置问题放松风控）；
  B. 开关生效后，战法层地板与 P1 底仓地板解耦，且各战法自己的地板不被抹掉；
  C. 基因分补偿只在「未过闸且放行」时生效，过闸时不得改变分数。
"""
import os

import pytest

import core.p1_front_gate as fg


@pytest.fixture(autouse=True)
def _clear_gate_memo(monkeypatch):
    """每个用例前后清掉 mtime 缓存，避免用例间互相污染。"""
    fg._MEMO["mtime"] = None
    fg._MEMO["cfg"] = None
    yield
    fg._MEMO["mtime"] = None
    fg._MEMO["cfg"] = None


def _patch_section(monkeypatch, section):
    """绕过 config.yaml，直接给 _load_raw_section 注入一段配置。

    同时把 get_front_gate_config 换成「不走 mtime 缓存」的等价实现，
    这样被测函数（blocks_on_p1_smooth_fail / p2345_min_circ_mv_yi / strat_base...）
    拿到的都是注入段。
    """
    monkeypatch.setattr(fg, "_load_raw_section", lambda: dict(section))
    monkeypatch.setattr(fg, "get_front_gate_config", _rebuild_cfg)


def _rebuild_cfg():
    """按 DEFAULTS + 注入段重建（与线上一模一样的规范化逻辑，但不走 mtime 缓存）。"""
    raw = fg._load_raw_section()
    return {
        "block_on_p1_smooth_fail": fg._as_bool(raw.get("block_on_p1_smooth_fail"), True),
        "apply_p1_min_circ_mv": fg._as_bool(raw.get("apply_p1_min_circ_mv"), True),
        "p2345_min_circ_mv_wan": max(0.0, fg._as_float(raw.get("p2345_min_circ_mv_wan"), 0.0)),
        "p1_gene_floor_when_blocked": max(
            0.0, min(100.0, fg._as_float(raw.get("p1_gene_floor_when_blocked"), 0.0))
        ),
    }


# ---------------------------------------------------------------------------
# A. 缺省 / 损坏配置 → 旧行为
# ---------------------------------------------------------------------------

def test_defaults_are_safe_and_blocking():
    """配置完全缺失时必须是「拦截 + 用 P1 地板」（旧行为），不能默认放松。"""
    assert fg.DEFAULTS["block_on_p1_smooth_fail"] is True
    assert fg.DEFAULTS["apply_p1_min_circ_mv"] is True


def test_garbage_config_falls_back_to_old_behavior(monkeypatch):
    """脏值（非布尔/非数字）不得被解释成「放开闸门」。"""
    _patch_section(monkeypatch, {"block_on_p1_smooth_fail": "??", "apply_p1_min_circ_mv": "??"})
    assert fg.blocks_on_p1_smooth_fail() is True
    assert fg.applies_p1_min_circ_mv() is True


def test_bool_coercion_accepts_strings():
    for truthy in (True, "true", "1", "yes", "on", "On"):
        assert fg._as_bool(truthy, False) is True
    for falsy in (False, "false", "0", "no", "off", "OFF"):
        assert fg._as_bool(falsy, True) is False


def test_floor_coercion_and_clamp():
    """基因分下限的解析：脏值回退默认、上下限裁剪都在 get_front_gate_config 里完成。"""
    assert fg._as_float("abc", 55.0) == 55.0
    assert fg._as_float(None, 55.0) == 55.0
    raw = fg._as_float(180.0, 0.0)
    assert max(0.0, min(100.0, raw)) == 100.0
    raw_neg = fg._as_float(-5.0, 0.0)
    assert max(0.0, min(100.0, raw_neg)) == 0.0


@pytest.mark.skipif(not os.path.exists(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'config.yaml')), reason='config.yaml is gitignored (CI)',)
def test_real_config_yaml_has_the_section():
    """config.yaml 必须真的带上这一段（否则改动等于没落地）。"""
    import yaml

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "config.yaml")
    with open(path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    sec = ((cfg.get("strategies") or {}).get("p1") or {}).get("p2345_front_gate")
    assert isinstance(sec, dict), "config.yaml 缺少 strategies.p1.p2345_front_gate"
    for k in ("block_on_p1_smooth_fail", "apply_p1_min_circ_mv", "p2345_min_circ_mv_wan"):
        assert k in sec, f"前端闸缺参数 {k}"


# ---------------------------------------------------------------------------
# B. 开关生效：战法地板与 P1 底仓地板解耦
# ---------------------------------------------------------------------------

def test_gate_open_disables_smooth_block(monkeypatch):
    _patch_section(monkeypatch, {"block_on_p1_smooth_fail": False})
    assert fg.blocks_on_p1_smooth_fail() is False


def test_p1_floor_still_used_when_apply_is_true(monkeypatch):
    """apply_p1_min_circ_mv=true → 必须原样返回 P1 底仓地板（旧行为零变化）。"""
    _patch_section(monkeypatch, {"apply_p1_min_circ_mv": True, "p2345_min_circ_mv_wan": 100})
    assert fg.applies_p1_min_circ_mv() is True
    assert fg.p2345_min_circ_mv_yi() == pytest.approx(fg.p1_min_circ_mv_yi())


def test_p2345_floor_decouples_from_p1(monkeypatch):
    """apply=false + p2345_min_circ_mv_wan=300000（30 亿）→ 地板变成 30 亿，而不是 P1 的 120 亿。"""
    _patch_section(monkeypatch, {"apply_p1_min_circ_mv": False, "p2345_min_circ_mv_wan": 300000})
    assert fg.applies_p1_min_circ_mv() is False
    assert fg.p2345_min_circ_mv_yi() == pytest.approx(30.0)


def test_p2345_floor_zero_means_no_floor(monkeypatch):
    """0 = 不设地板，完全交给各战法自己的 circ_mv_min_wan。"""
    _patch_section(monkeypatch, {"apply_p1_min_circ_mv": False, "p2345_min_circ_mv_wan": 0})
    assert fg.p2345_min_circ_mv_yi() == 0.0


def test_strat_floor_uses_front_gate(monkeypatch):
    """strat_base._p1_min_circ_mv_yi_strat 必须跟随前端闸，而不是永远用 P1 地板。

    这是 P3/P4 战法入口那份 `if circ_mv_yi < _p1_min_circ_mv_yi_strat(): return res`
    的唯一口径来源 —— 它不跟随，战法照样被 P1 掐死。
    """
    from core.strategies import strat_base

    _patch_section(monkeypatch, {"apply_p1_min_circ_mv": False, "p2345_min_circ_mv_wan": 0})
    assert strat_base._p1_min_circ_mv_yi_strat() == 0.0

    _patch_section(monkeypatch, {"apply_p1_min_circ_mv": True})
    assert strat_base._p1_min_circ_mv_yi_strat() == pytest.approx(fg.p1_min_circ_mv_yi())


# ---------------------------------------------------------------------------
# C. 基因分补偿
# ---------------------------------------------------------------------------

def test_effective_gene_untouched_when_passed(monkeypatch):
    """过闸时基因分必须原样返回 —— 补偿不得污染正常票。"""
    _patch_section(monkeypatch, {"p1_gene_floor_when_blocked": 55.0})
    assert fg.effective_gene_for_score(40.0, True) == 40.0
    assert fg.effective_gene_for_score(72.0, True) == 72.0


def test_effective_gene_floored_when_blocked(monkeypatch):
    """未过闸放行时抬到下限；本来高于下限的分数不得被压低。"""
    _patch_section(monkeypatch, {"p1_gene_floor_when_blocked": 55.0})
    assert fg.effective_gene_for_score(30.0, False) == 55.0
    assert fg.effective_gene_for_score(70.0, False) == 70.0


def test_effective_gene_zero_floor_keeps_real_score(monkeypatch):
    """下限配 0 = 不补偿，必须等于真实分（可一行关掉该行为）。"""
    _patch_section(monkeypatch, {"p1_gene_floor_when_blocked": 0.0})
    assert fg.effective_gene_for_score(0.0, False) == 0.0
    assert fg.effective_gene_for_score(48.0, False) == 48.0


def test_effective_gene_handles_nan_and_garbage():
    assert fg.effective_gene_for_score(float("nan"), True) == 0.0
    assert fg.effective_gene_for_score(None, True) == 0.0


# ---------------------------------------------------------------------------
# D. pipeline 侧接线（静态断言，避免 import 整个扫描引擎）
# ---------------------------------------------------------------------------

def test_pipeline_no_longer_hard_blocks_on_p1_smooth():
    """pipeline 必须按 p1_gate_blocks_strategies 判定，而不是无条件置 False。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "core", "scan", "pipeline.py"), "r", encoding="utf-8") as f:
        src = f.read()
    assert "p1_gate_blocks_strategies" in src
    assert "smooth_bypassed" in src
    assert "p2345_mv_floor_yi" in src
    # 旧写法的硬阻断不得残留
    assert "if not p1_ok:\n                p1_strategies_allowed = False" not in src


def test_pipeline_tags_bypassed_rows():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "core", "scan", "pipeline.py"), "r", encoding="utf-8") as f:
        src = f.read()
    assert "P1未过闸·战法优先" in src
    assert "p1_front_gate_bypassed" in src
