# -*- coding: utf-8 -*-
"""一次性盘点：P2/P3/P4/P5 各层战法的买入档 vs 观察档分布（读注册表，不跑数据）。"""
import sys
import os
import re
import inspect

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.strategies.p3_intraday_screener import _p3_hit_tier_cn
from core.strategies.p5_postmarket_screener import _P5_ACTION_PRIORITY, _P5_OBSERVE_ONLY_LABEL
from core.strategies.p4_tail_screener import evaluate_p4_tail_screener

# ---- P2 ----
with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "core", "strategies", "p2_auction_screener.py"), encoding="utf-8") as f:
    p2_names = re.findall(r'\("(P2-\d+·[^"]+)"', f.read())

# ---- P3 ----
p3_names = [
    "P3-01·★右侧起爆", "P3-02·★均线回踩低吸", "P3-03·★单峰跃迁", "P3-04·★巨头连贯发力",
    "P3-05·★平台/二次确认", "P3-06·★资金逆势托底", "P3-07·★倍量启动延续", "P3-08·★质量趋势底仓",
    "P3-09·★缩量分歧低吸", "P3-10·★均线粘合突破", "P3-11·★RSI超跌反转", "P3-12·★单阳不破",
    "P3-13·★碎步突破",
]
p3_tiers = {n: _p3_hit_tier_cn(n) for n in p3_names}

# ---- P4 ----
src4 = inspect.getsource(evaluate_p4_tail_screener)
main_part, obs_part = src4.split("obs_strats = [")
p4_main = re.findall(r'\("(P4-\d+·[^"]+)"', main_part)
p4_obs = re.findall(r'\("(P4-\d+·[^"]+)"', obs_part.split("]")[0])

# ---- P5 ----
p5_obs = [k for k, lab in _P5_ACTION_PRIORITY if lab == _P5_OBSERVE_ONLY_LABEL]
p5_all = [k for k, _ in _P5_ACTION_PRIORITY]
p5_buy = [k for k in p5_all if k not in p5_obs]

print(f"P2: 共 {len(p2_names)} 条 | 买入档 {len(p2_names)} | 观察档 0")
for n in p2_names:
    print("   ", n)

print(f"\nP3: 共 {len(p3_names)} 条")
for tier in ("core", "aux", "obs"):
    names = [n for n, t in p3_tiers.items() if t == tier]
    print(f"   {tier}: {len(names)} -> {names}")

print(f"\nP4: 共 {len(p4_main)+len(p4_obs)} 条 | 正选(买入档) {len(p4_main)} | 观察档 {len(p4_obs)}")
print("    正选:", p4_main)
print("    观察:", p4_obs)

print(f"\nP5: 共 {len(p5_all)} 条（不含 P5-00 VWAP 防伪 mask）| 买入档 {len(p5_buy)} | 观察档 {len(p5_obs)}")
print("    观察:", p5_obs)
