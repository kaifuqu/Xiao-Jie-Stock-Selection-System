# -*- coding: utf-8 -*-
"""core/p6_longterm/ — P6 中长期低换手选股池（4 个互补子池）

与旧 `core/midterm/p6.py`（中线/波段，P6-01/02/03 按 A/B/C 质量档）**并行、独立命名**：

  · P6L-01 质量红利低波（Quality-Dividend-LowVol）——压舱石，最稳
  · P6L-02 低换手低波反转（Low-Turnover LowVol Reversal）——低摩擦回踩
  · P6L-03 趋势质量（Quality Momentum）——强势中的回调，不追突破
  · P6L-04 均线趋势跟随（MA Trend Following）——最简单、最「拿得住」

红线：纯函数选股器，不读库/不写库/不 import daemon 主链路；默认停用 + 影子先行；
出场沿用模拟盘既有出场引擎；本包只产出「候选/标签」，不构成买卖建议。
"""

__all__ = ["screener"]
