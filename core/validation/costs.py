"""回测/模拟盘交易成本口径：Decimal 计费 + 印花税「2023-08-28」分界。

A 股印花税自 2023-08-28 起由 0.1% 降至 0.05%（仅卖方）。历史回测若全程用单一费率，
跨该分界会系统性高估（或低估）老样本的卖出成本，进而污染净期望。这里按成交日切换费率。

全部用 Decimal（金额四舍五入到分），避免 float 累积误差；与 core.paper_trading.fees 口径一致。
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date as _date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Optional

STAMP_TAX_BOUNDARY = "2023-08-28"
STAMP_TAX_RATE_BEFORE = Decimal("0.001")   # 0.1%（2023-08-28 之前）
STAMP_TAX_RATE_AFTER = Decimal("0.0005")   # 0.05%（2023-08-28 起）

_CENT = Decimal("0.01")


def _d(x: Any) -> Decimal:
    return Decimal(str(x))


def _to_date(v: Any) -> Optional[str]:
    s = str(v or "").replace("-", "").replace("/", "").split(" ")[0].strip()
    if len(s) >= 8 and s[:8].isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    return None


def effective_stamp_tax_rate(trade_date: Any = None, *, date_aware: bool = True) -> Decimal:
    """按成交日返回印花税率（卖方）；日期缺失或关闭分界时用「当前」0.05%。"""
    if not date_aware:
        return STAMP_TAX_RATE_AFTER
    iso = _to_date(trade_date)
    if iso is None:
        return STAMP_TAX_RATE_AFTER
    return STAMP_TAX_RATE_BEFORE if iso < STAMP_TAX_BOUNDARY else STAMP_TAX_RATE_AFTER


@dataclass
class FeeBreakdown:
    commission: Decimal = Decimal("0")
    stamp_tax: Decimal = Decimal("0")
    transfer_fee: Decimal = Decimal("0")
    total: Decimal = Decimal("0")

    def to_dict(self) -> Dict[str, Any]:
        return {k: str(v) for k, v in asdict(self).items()}


def compute_fee(price: Any, shares: int, side: str, *,
                commission_rate: Any, commission_min: Any = 5.0,
                stamp_tax_rate: Any = None, trade_date: Any = None,
                transfer_fee_rate: Any = 0.00001,
                date_aware_stamp_tax: bool = True) -> FeeBreakdown:
    """单边费用。commission 有最低额；stamp_tax 仅卖方；transfer_fee 双边。金额四舍五入到分。"""
    px = _d(price)
    sh = max(0, int(shares or 0))
    gross = px * sh
    commission = (gross * _d(commission_rate)).quantize(_CENT, rounding=ROUND_HALF_UP)
    commission = max(commission, _d(commission_min).quantize(_CENT, rounding=ROUND_HALF_UP))
    transfer_fee = (gross * _d(transfer_fee_rate)).quantize(_CENT, rounding=ROUND_HALF_UP)

    is_sell = str(side or "").upper() == "SELL"
    if is_sell:
        rate = effective_stamp_tax_rate(trade_date, date_aware=date_aware_stamp_tax) \
            if stamp_tax_rate is None else _d(stamp_tax_rate)
        stamp_tax = (gross * rate).quantize(_CENT, rounding=ROUND_HALF_UP)
    else:
        stamp_tax = Decimal("0")

    total = (commission + stamp_tax + transfer_fee).quantize(_CENT, rounding=ROUND_HALF_UP)
    return FeeBreakdown(commission=commission, stamp_tax=stamp_tax, transfer_fee=transfer_fee, total=total)


def round_trip_fee_pct(price: Any, shares: int, *, trade_date: Any = None,
                       commission_rate: Any = 0.0003, commission_min: Any = 5.0,
                       transfer_fee_rate: Any = 0.00001,
                       date_aware_stamp_tax: bool = True) -> float:
    """买卖一趟的总费用占成交额百分比（用于回测期望的成本项核算）。"""
    px = _d(price)
    gross = px * max(0, int(shares or 0))
    if gross <= 0:
        return 0.0
    buy = compute_fee(px, shares, "BUY", commission_rate=commission_rate, commission_min=commission_min,
                      transfer_fee_rate=transfer_fee_rate, date_aware_stamp_tax=date_aware_stamp_tax)
    sell = compute_fee(px, shares, "SELL", commission_rate=commission_rate, commission_min=commission_min,
                       stamp_tax_rate=None, trade_date=trade_date, transfer_fee_rate=transfer_fee_rate,
                       date_aware_stamp_tax=date_aware_stamp_tax)
    return float((buy.total + sell.total) / gross * Decimal("100"))
