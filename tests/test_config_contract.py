# -*- coding: utf-8 -*-
"""
配置契约（core.config_manager ↔ config.yaml）测试。

为什么必须测这一层：
  历史上出过的事故都长这样——
    · config.yaml 里打错/改了一个键名 → dataclass 拿不到 → 静默用默认值 → 策略悄悄变严/变松；
    · YAML 键在 dataclass 里根本不存在（死键）→ 调参调了个寂寞，日志无任何提示；
    · 默认值与生产口径倒挂（P5 s6_pct_low=2.5 > s6_pct_high=0.0 → 恒假死策略）。
  这些全都不会报错、不会崩，只会让选股结果长期偏离预期。

本文件做四类断言：
  A. 结构契约：config.yaml 该有的顶层段 / strategies 子段必须存在；
  B. 装配契约：get_p*_config() 的返回值必须与 YAML 值一致（抽样核对关键阈值）；
  C. 类型契约：dataclass_from_merged 的整型/浮点/布尔/NULL 转换规则；
  D. 死键棘轮：YAML 里存在但 dataclass 不认识的键**登记在册、只减不增**。
     任何新增的死键（= 打错键名或忘了加字段）都会让 D 组测试变红。

维护指引：
  新增配置项时，先在 dataclass 加字段，再改 YAML——D 组测试保证这个顺序不被跳过。
  删除 YAML 死键后，从 DEAD_KEY_BASELINE 里删掉对应条目即可。
"""
import os
from dataclasses import dataclass, fields
from typing import List

import pytest
import yaml

import core.config_manager as cm
from core.strategies.p2_auction_screener import P2ScreenerConfig
from core.strategies.p3_intraday_screener import P3IntradayScreenerConfig
from core.strategies.p4_tail_screener import P4TailScreenerConfig
from core.strategies.p5_postmarket_screener import P5PostmarketConfig

import os as _os
pytestmark = pytest.mark.skipif(
    not _os.path.exists(_os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), 'config.yaml')),
    reason='config.yaml is gitignored (CI fixture uses defaults)',
)


@pytest.fixture(autouse=True)
def _daemon_mode(monkeypatch):
    """daemon 模式屏蔽 Streamlit 策略实验室覆写，保证只测 YAML 层。"""
    monkeypatch.setenv("XIAOJIE_DAEMON_MODE", "1")
    cm.invalidate_config_cache()
    yield
    cm.invalidate_config_cache()


def _raw_yaml() -> dict:
    path = cm.get_config_yaml_path()
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


# ---------------------------------------------------------------------------
# A. 结构契约
# ---------------------------------------------------------------------------

def test_config_path_resolves():
    p = cm.get_config_yaml_path()
    assert os.path.isabs(p)
    assert os.path.basename(p) == "config.yaml"
    assert os.path.exists(p), "项目根目录下必须存在 config.yaml"


TOP_LEVEL_REQUIRED = (
    "tushare", "database", "notification", "risk_control", "strategies",
)


def test_top_level_sections_exist():
    raw = _raw_yaml()
    missing = [k for k in TOP_LEVEL_REQUIRED if k not in raw]
    assert not missing, f"config.yaml 缺少顶层段: {missing}"


def test_strategies_pools_exist():
    s = cm.get_strategies_dict(force_reload=True)
    for pool in ("p1", "p2", "p3", "p4", "p5"):
        assert pool in s, f"strategies 缺少 {pool} 段"
        assert isinstance(s[pool], dict), f"strategies.{pool} 必须是 dict"


def test_config_cache_returns_consistent_content():
    """mtime 缓存不应改变内容：默认读与强制重读必须一致。"""
    a = cm.get_strategies_dict()
    cm.invalidate_config_cache()
    b = cm.get_strategies_dict(force_reload=True)
    assert a == b


# ---------------------------------------------------------------------------
# B. 装配契约：getter 必须真正读到 YAML 值（防「死键/改键名」静默失效）
# ---------------------------------------------------------------------------

def _yaml_val(pool: str, key: str):
    return (cm.get_strategies_dict(force_reload=True).get(pool) or {}).get(key)


@pytest.mark.parametrize("pool, cls, keys", [
    # P4 关键阈值
    ("p4", P4TailScreenerConfig, [
        "winner_floor", "pct_high_institution_cap", "fatal_penalty_threshold",
        "circ_mv_min_wan", "s1_winner_min",
    ]),
    # P5 关键阈值
    ("p5", P5PostmarketConfig, [
        "winner_floor", "global_bias_high", "global_bias_low",
        "s1_winner_min", "s15_momentum",
    ]),
    # P3 关键阈值
    ("p3", P3IntradayScreenerConfig, [
        "crowding_ordinary_vr", "crowding_strong_vr", "crowding_leader_vr",
    ]),
])
def test_getter_reads_yaml_values(pool, cls, keys):
    """抽样核对：YAML 里存在的键必须原值落到 dataclass 上。"""
    getter = {
        "p3": cm.get_p3_intraday_screener_config,
        "p4": cm.get_p4_tail_screener_config,
        "p5": cm.get_p5_postmarket_config,
    }[pool]
    cfg = getter()
    assert isinstance(cfg, cls)
    for k in keys:
        yv = _yaml_val(pool, k)
        if yv is None:
            continue   # 该键未在 YAML 显式配置，跳过（用默认值合法）
        got = getattr(cfg, k)
        assert got == pytest.approx(float(yv), rel=1e-9), (
            f"{pool}.{k}: YAML={yv} 但配置对象={got} —— 键名可能已失配"
        )


def test_p4_config_type():
    assert isinstance(cm.get_p4_tail_screener_config(), P4TailScreenerConfig)


def test_p5_config_type():
    assert isinstance(cm.get_p5_postmarket_config(), P5PostmarketConfig)


def test_p2_config_type():
    assert isinstance(cm.get_p2_screener_config(), P2ScreenerConfig)


def test_strategic_industries_injected():
    """yml 未显式配置时，p3/p4/p5 应从 pool_manager 注入非空赛道列表。"""
    for getter in (
        cm.get_p3_intraday_screener_config,
        cm.get_p4_tail_screener_config,
        cm.get_p5_postmarket_config,
    ):
        cfg = getter()
        inds = getattr(cfg, "strategic_industries", None)
        assert isinstance(inds, list) and len(inds) > 0, (
            f"{getter.__name__}: strategic_industries 未注入（战略赛道加成会静默失效）"
        )


def test_golden_config_returns_floats():
    g = cm.get_golden_config()
    for k in ("golden_burst_pct_low", "golden_burst_pct_high",
              "golden_burst_vr_low", "golden_burst_vr_high",
              "p5_golden_vr_min", "p5_golden_pct_low", "p5_golden_pct_high"):
        assert k in g and isinstance(g[k], float), f"golden_config.{k} 缺失或非 float"


def test_p4_p5_shared_thresholds_consistent():
    """P4/P5 共用的盈利质量阈值默认值必须一致（同一个函数被两池共用）。"""
    p4 = P4TailScreenerConfig()
    p5 = P5PostmarketConfig()
    for k in ("fin_score_qoq_yoy_bonus_threshold", "fin_score_roe_strong",
              "fin_score_gross_margin_strong", "fin_score_peg_attractive"):
        if hasattr(p4, k) and hasattr(p5, k):
            assert getattr(p4, k) == pytest.approx(getattr(p5, k)), (
                f"{k}: P4={getattr(p4, k)} 与 P5={getattr(p5, k)} 默认值不一致"
            )


# ---------------------------------------------------------------------------
# C. 类型契约：dataclass_from_merged 的转换规则
# ---------------------------------------------------------------------------

@dataclass
class _DemoCfg:
    a_int: int = 1
    a_float: float = 1.5
    a_bool: bool = False
    a_str: str = "x"
    a_list: List[int] = None


def test_from_merged_missing_key_uses_default():
    cfg = cm.dataclass_from_merged(_DemoCfg, {}, {})
    assert cfg.a_int == 1 and cfg.a_float == 1.5 and cfg.a_bool is False


def test_from_merged_none_value_uses_default():
    cfg = cm.dataclass_from_merged(_DemoCfg, {"a_int": None}, {})
    assert cfg.a_int == 1


def test_from_merged_int_rounds():
    cfg = cm.dataclass_from_merged(_DemoCfg, {"a_int": "3.7"}, {})
    assert cfg.a_int == 4


def test_from_merged_float_coerces():
    cfg = cm.dataclass_from_merged(_DemoCfg, {"a_float": "3"}, {})
    assert cfg.a_float == pytest.approx(3.0)


def test_from_merged_bool_from_numbers():
    assert cm.dataclass_from_merged(_DemoCfg, {"a_bool": 1}, {}).a_bool is True
    assert cm.dataclass_from_merged(_DemoCfg, {"a_bool": 0}, {}).a_bool is False


def test_from_merged_lab_overrides_yaml():
    cfg = cm.dataclass_from_merged(_DemoCfg, {"a_float": 2.0}, {"a_float": 9.0})
    assert cfg.a_float == pytest.approx(9.0)


def test_from_merged_rejects_non_dataclass():
    with pytest.raises(TypeError):
        cm.dataclass_from_merged(dict, {}, {})


def test_flat_aliases_map_old_to_new():
    flat = cm._apply_strategy_flat_aliases(
        {"s4_net_elg_ratio_of_float_mv": 0.001}, "p2"
    )
    assert flat["s4_net_main_ratio_of_float_mv"] == pytest.approx(0.001)


def test_flat_aliases_do_not_overwrite_existing_new_key():
    flat = cm._apply_strategy_flat_aliases(
        {"s4_net_elg_ratio_of_float_mv": 0.001, "s4_net_main_ratio_of_float_mv": 0.003}, "p2"
    )
    assert flat["s4_net_main_ratio_of_float_mv"] == pytest.approx(0.003)


def test_flat_aliases_other_pool_untouched():
    flat = cm._apply_strategy_flat_aliases({"s4_net_elg_ratio_of_float_mv": 1}, "p5")
    assert "s4_net_main_ratio_of_float_mv" not in flat


# ---------------------------------------------------------------------------
# D. 死键棘轮：基线已清零（2026-06-16 清理），从此禁止任何死键
# ---------------------------------------------------------------------------
#
# 背景（2026-11 实测）：p3 有 20 个、p4 有 27 个、p5 有 4 个 YAML 键
# 在本池 dataclass 中根本不存在——调这些键不会产生任何效果。
# 它们多来自历史版本迁移（策略重构后字段删除、键未同步清理）。
#
# 2026-06-16：51 个历史死键已全部从 config.yaml 行级删除（备份见
# config.yaml.bak.20260616_deadkeys），基线清零。
# 存量遗留的清理标准：
#   1. YAML 里存在但 dataclass 不认识的键 → 测试立即变红；
#   2. 修法二选一：在 dataclass 补字段（让键真正生效），或从 YAML 删键；
#   3. 禁止把新死键加入基线 —— 基线只允许保持为空。

DEAD_KEY_BASELINE = {
    "p3": set(),
    "p4": set(),
    "p5": set(),
}

_POOL_CLASSES = {
    "p2": P2ScreenerConfig,
    "p3": P3IntradayScreenerConfig,
    "p4": P4TailScreenerConfig,
    "p5": P5PostmarketConfig,
}


def _dead_keys(pool: str) -> set:
    """YAML 里存在、但该池 dataclass 不认识的键（别名折算后）。"""
    s = cm.get_strategies_dict(force_reload=True)
    flat = cm._apply_strategy_flat_aliases(s.get(pool) or {}, pool)
    field_names = {f.name for f in fields(_POOL_CLASSES[pool])}
    return {k for k in flat.keys() if k not in field_names}


def test_no_new_dead_keys_p2():
    assert _dead_keys("p2") == set(), (
        f"P2 出现未登记的 YAML 死键: {sorted(_dead_keys('p2'))} —— "
        "请检查 config.yaml 键名拼写，或在 dataclass 中补字段"
    )


@pytest.mark.parametrize("pool", ["p3", "p4", "p5"])
def test_no_new_dead_keys(pool):
    actual = _dead_keys(pool)
    baseline = DEAD_KEY_BASELINE[pool]
    new_keys = actual - baseline
    assert not new_keys, (
        f"{pool} 出现 YAML 死键: {sorted(new_keys)}。\n"
        "这通常意味着 config.yaml 里键名打错了，或 dataclass 忘了加字段。\n"
        "修法：补 dataclass 字段让键生效，或从 YAML 删除该键；不要登记进基线。"
    )


@pytest.mark.parametrize("pool", ["p3", "p4", "p5"])
def test_dead_key_baseline_not_stale(pool):
    """反向棘轮：基线里的键如果已被修复/删除，也要提醒清理基线。"""
    stale = DEAD_KEY_BASELINE[pool] - _dead_keys(pool)
    assert not stale, (
        f"{pool} 的 DEAD_KEY_BASELINE 有过期条目: {sorted(stale)} —— "
        "这些键已不再是死键（可能已补字段或已从 YAML 删除），请从基线中移除"
    )


def test_every_pool_dataclass_defaults_are_sane():
    """所有池的默认值构造必须不抛异常（防止 dataclass 默认值互相引用出错）。"""
    for pool, cls in _POOL_CLASSES.items():
        cfg = cls()
        assert cfg is not None, f"{pool} 配置默认构造失败"
        flds = fields(cls)
        assert len(flds) > 0


# ---------------------------------------------------------------------------
# D2. 区间自洽：low 必须 <= high（否则该条件恒假 = 静默死策略）
# ---------------------------------------------------------------------------
# 历史事故：P5 的 s6_pct_low=2.5 > s6_pct_high=0.0，导致 P5-09 只要 config 缺键
# 就恒不命中，而日志里看不出任何异常（看起来只是「今天没票」）。
# 这类错误无法靠「配置键存在性」检查发现 —— 键在、类型对、值互相矛盾。
#
# 检查口径：同名前缀的 *_low/*_min/*_floor 与 *_high/*_max/*_cap 成对比较；
# 命名不对称的（如 s6_pct_low / s6_pct_high 之外的 s2_pct_low/s2_pct_high）
# 由 _PCT_PAIRS 显式列出，避免依赖命名巧合。

# dataclass 字段名 → 配对的 high 字段名（命名不规则者在此显式登记）
_EXTRA_PAIRS = {
    "p2": [("s2_pct_low", "s2_pct_high"),
           ("s2_auction_pct_low", "s2_auction_pct_high"),
           ("s2_prev_pct_low", "s2_prev_pct_high")],
    "p3": [("s10_touch_bias_ma20_low", "s10_touch_bias_ma20_high")],
    "p5": [("global_bias_low", "global_bias_high"),
           ("s6_pct_low", "s6_pct_high"),
           ("s19_pct_low", "s19_pct_high")],
    "p4": [("s4_pct_low", "s4_pct_high"),
           ("s1_pct_low", "s1_pct_high"),
           ("s3_pct_low", "s3_pct_high"),
           ("s7_pct_low", "s7_pct_high"),
           ("s12_pct_low", "s12_pct_high"),
           ("s13_pct_low", "s13_pct_high"),
           ("s16_pct_low", "s16_pct_high"),
           ("s17_pct_low", "s17_pct_high"),
           ("s18_pct_low", "s18_pct_high"),
           ("s19_pct_low", "s19_pct_high"),
           ("s20_pct_low", "s20_pct_high")],
}

# 同前缀但命名既不是 _low/_min/_floor 也不是 _high/_max/_cap 的成对键，
# 用「前缀 + 显式列出的低/高后缀」补全，避免为了通过测试而改字段名。

_LOW_SUFFIXES = ("_low", "_min", "_floor")
_HIGH_SUFFIXES = ("_high", "_max", "_cap")


def _threshold_pairs(pool: str):
    cls = _POOL_CLASSES[pool]
    names = [f.name for f in fields(cls)]
    by_stem: dict = {}
    for n in names:
        for suf in _LOW_SUFFIXES:
            if n.endswith(suf):
                by_stem.setdefault(n[: -len(suf)], {})["low"] = n
                break
        for suf in _HIGH_SUFFIXES:
            if n.endswith(suf):
                by_stem.setdefault(n[: -len(suf)], {})["high"] = n
                break
    pairs = []
    for stem, d in by_stem.items():
        if "low" in d and "high" in d and d["low"] != d["high"]:
            pairs.append((d["low"], d["high"]))
    pairs.extend(p for p in _EXTRA_PAIRS.get(pool, []) if all(x in names for x in p))
    return sorted(set(pairs))


@pytest.mark.parametrize("pool", ["p2", "p3", "p4", "p5"])
def test_threshold_pairs_low_not_above_high(pool):
    """每个 (low, high) 阈值对都必须满足 low <= high，否则该条件恒为假。

    这类 bug 的特征是「静默」：配置键在、类型对、策略不报错，
    只是永远不命中。所以必须在契约层用机械检查兜住。
    """
    cfg = _POOL_CLASSES[pool]()
    offenders = []
    for lo_name, hi_name in _threshold_pairs(pool):
        lo = getattr(cfg, lo_name, None)
        hi = getattr(cfg, hi_name, None)
        if isinstance(lo, bool) or isinstance(hi, bool):
            continue
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
            continue
        if float(lo) > float(hi):
            offenders.append(f"{lo_name}={lo} > {hi_name}={hi}")
    assert not offenders, (
        f"{pool} 存在恒假区间（low > high）: {'; '.join(offenders)}。\n"
        "这会让对应的战法条件永远不成立，且日志里看不出任何异常。"
    )


@pytest.mark.parametrize("pool", ["p2", "p3", "p4", "p5"])
def test_threshold_pairs_low_not_above_high_in_yaml(pool):
    """同一检查也要对「实际生效配置」跑一遍（YAML 可能覆盖默认值）。"""
    getter = {
        "p2": cm.get_p2_screener_config,
        "p3": cm.get_p3_intraday_screener_config,
        "p4": cm.get_p4_tail_screener_config,
        "p5": cm.get_p5_postmarket_config,
    }[pool]
    cfg = getter()
    offenders = []
    for lo_name, hi_name in _threshold_pairs(pool):
        lo = getattr(cfg, lo_name, None)
        hi = getattr(cfg, hi_name, None)
        if isinstance(lo, bool) or isinstance(hi, bool):
            continue
        if not isinstance(lo, (int, float)) or not isinstance(hi, (int, float)):
            continue
        if float(lo) > float(hi):
            offenders.append(f"{lo_name}={lo} > {hi_name}={hi}")
    assert not offenders, (
        f"{pool} 生效配置存在恒假区间（low > high）: {'; '.join(offenders)}。"
    )


def test_dataclass_fields_have_no_mutable_default_shared():
    """list/dict 默认值必须是 default_factory，不能共享同一个可变对象。"""
    for pool, cls in _POOL_CLASSES.items():
        for f in fields(cls):
            if f.default is not None and isinstance(f.default, (list, dict)):
                pytest.fail(
                    f"{pool}.{f.name} 用可变对象作默认值，实例间会共享状态；"
                    "应改用 field(default_factory=...)"
                )
