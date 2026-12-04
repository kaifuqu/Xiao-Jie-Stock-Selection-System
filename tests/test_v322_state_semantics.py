# -*- coding: utf-8 -*-
"""V32.2 状态语义回归测试（不连生产库、不发外部请求）。

覆盖四类「过程性口径冒充事实」的缺陷，每一条都对应一次真实误判：

  1. 质量账本缺当日记录时，必须能按库内真实数据补判（ensure_day_quality_record）
  2. 盘前补建池子按「最近已落库交易日」判质量；过 19:45 后仍缺当日数据 = 真漏更
  3. 降级标记是「做过但当时数据不全」，不是「今天不该再做」；
     过晚间窗口后允许再派发一次复判，复判仍降级才算完成
  4. 模拟盘跳过漏斗计数：所有跳过分支都走 _record_skip 收口，按 reason 前缀分桶

全部为纯函数 / 内存 DuckDB，不碰网络。
"""
import pytest

from data.fetcher._health_record import (
    assess_frame_quality,
    ensure_day_quality_record,
    read_day_quality,
)


# ==================== 1. 质量账本补判 ====================

class _FakeResult:
    def __init__(self, rows=None, df=None):
        self._rows = list(rows or [])
        self._df = df

    def fetchall(self):
        return list(self._rows)

    def fetchdf(self):
        import pandas as pd

        if self._df is not None:
            return self._df
        return pd.DataFrame(self._rows)


class _FakeCon:
    """最小可用的 DuckDB 替身：只回答 ensure_day_quality_record 需要的两条查询。"""

    def __init__(self, columns, rows):
        self._columns = list(columns)
        self._rows = list(rows)

    def execute(self, sql, params=None):
        low = sql.lower()
        if "duckdb_columns" in low:
            return _FakeResult(rows=[(c,) for c in self._columns])
        if "from daily_data" in low:
            import pandas as pd

            if not self._rows:
                return _FakeResult(df=pd.DataFrame())
            return _FakeResult(df=pd.DataFrame(self._rows, columns=self._columns))
        return _FakeResult()


@pytest.fixture()
def patch_reader(monkeypatch):
    """替换 get_read_conn_singleton，模拟「库内有当日完整数据」。"""

    def _mk(columns, rows):
        def _fake_get(max_wait_sec=5.0):  # noqa: ARG001
            return _FakeCon(columns, rows)

        import data.db_core as dbc

        monkeypatch.setattr(dbc, "get_read_conn_singleton", _fake_get)

    return _mk


def test_ensure_quality_backfills_from_db_when_ledger_missing(monkeypatch, tmp_path):
    """账本没有当日记录 → 用库内真实数据补判，并落盘到账本。"""
    import core.runtime_data_paths as rdp

    monkeypatch.setattr(rdp, "path_download_health_json", lambda: str(tmp_path / "dh.json"))

    columns = ["close", "vol", "adj_factor", "circ_mv", "pe_ttm",
               "net_main_amount", "winner_rate", "cost_50th", "limit_times"]
    rows = [(10.0, 1000.0, 1.0, 2_000_000.0, 15.0, 1e7, 0.3, 9.5, 2)] * 50

    import data.db_core as dbc

    monkeypatch.setattr(dbc, "get_read_conn_singleton", lambda max_wait_sec=5.0: _FakeCon(columns, rows))

    q = ensure_day_quality_record("20261201")
    assert q.get("status") == "ok", q
    assert q.get("source") == "DB_BACKFILL"
    # 已落盘：再读账本应能读到同一条
    again = read_day_quality("20261201")
    assert again.get("status") == "ok"


def test_ensure_quality_returns_empty_when_db_has_no_rows(monkeypatch, tmp_path):
    """库内也没有当日数据 → 补不出来，返回空（调用方按 unknown 处理，绝不当 ok）。"""
    import core.runtime_data_paths as rdp

    monkeypatch.setattr(rdp, "path_download_health_json", lambda: str(tmp_path / "dh.json"))
    import data.db_core as dbc

    monkeypatch.setattr(dbc, "get_read_conn_singleton", lambda max_wait_sec=5.0: _FakeCon([], []))
    assert ensure_day_quality_record("20261202") == {}


def test_assess_frame_quality_treats_all_null_group_as_degraded():
    """整组为 NULL 必须降级；行情缺失必须 failed。这是账本补判依赖的核心判据。"""
    import pandas as pd

    df = pd.DataFrame({
        "close": [10.0] * 20, "vol": [100.0] * 20,
        "adj_factor": [1.0] * 20, "circ_mv": [2e6] * 20, "pe_ttm": [15.0] * 20,
        "net_main_amount": [None] * 20,          # 资金流整组缺失
        "winner_rate": [0.3] * 20, "cost_50th": [9.0] * 20,
        "limit_times": [1] * 20,
    })
    q = assess_frame_quality("20261201", df, {})
    assert q["status"] == "degraded"
    assert any("资金流" in r for r in q["reasons"])


def test_assess_frame_quality_empty_frame_is_failed():
    import pandas as pd

    assert assess_frame_quality("20261201", pd.DataFrame(), {})["status"] == "failed"


# ==================== 2. 盘前/盘后口径 ====================

def test_daemon_quality_falls_back_only_before_evening_window(monkeypatch):
    """未过 19:45：回落最近已落库交易日；过了 19:45：保持 unknown（真漏更不得洗白）。"""
    import auto_sniper_daemon as d

    monkeypatch.setattr(d, "_is_past_evening_sync_window", lambda: False)
    monkeypatch.setattr(d, "_latest_daily_data_day", lambda: "20261201")

    import data.fetcher._health_record as hr

    def _no_day(d8):
        return {} if str(d8) == "20261202" else {"status": "ok", "reasons": [], "groups": {}}

    monkeypatch.setattr(hr, "read_day_quality", _no_day)
    monkeypatch.setattr(hr, "ensure_day_quality_record", _no_day)

    q = d._read_today_data_quality("20261202")
    assert q["status"] == "ok"
    assert q["judged_day"] == "20261201"

    # 过了晚间窗口：当日缺数据就是漏更，不允许用上一交易日洗白
    monkeypatch.setattr(d, "_is_past_evening_sync_window", lambda: True)
    q2 = d._read_today_data_quality("20261202")
    assert q2["status"] == "unknown"
    assert q2["judged_day"] == "20261202"


# ==================== 3. 调度完成判定（降级语义）====================

def test_degraded_counts_as_done_only_before_evening_window(monkeypatch):
    import auto_sniper_daemon as d

    today = "20261202"
    base = {
        "last_p1_ok_bj_date": "20261127",
        "last_p1_degraded_bj_date": today,
    }

    def _state(**kw):
        s = dict(base)
        s.update(kw)
        return s

    # 盘前：降级即完成，避免补跑刷屏
    monkeypatch.setattr(d, "_read_pipeline_state", lambda: _state())
    monkeypatch.setattr(d, "_is_past_evening_sync_window", lambda: False)
    assert d._bj_daily_job_completed("晚间P1", today) is True

    # 过晚间窗口、尚未复判：不完成 → 允许再派发一次做复判
    monkeypatch.setattr(d, "_is_past_evening_sync_window", lambda: True)
    assert d._bj_daily_job_completed("晚间P1", today) is False

    # 过晚间窗口、已复判仍降级：完成，不再重派（等数据源恢复）
    monkeypatch.setattr(
        d, "_read_pipeline_state",
        lambda: _state(last_p1_degraded_recheck_bj_date=today),
    )
    assert d._bj_daily_job_completed("晚间P1", today) is True

    # ok 态永远算完成
    monkeypatch.setattr(d, "_read_pipeline_state", lambda: _state(last_p1_ok_bj_date=today))
    assert d._bj_daily_job_completed("晚间P1", today) is True


# ==================== 4. 模拟盘跳过漏斗 ====================

def test_skip_funnel_buckets_by_reason_prefix():
    from core.paper_trading import engine as eng

    eng._SKIP_STATS.clear()
    eng._skip_stat_add("p5", "20261202", "RED_CARD:P5-03")
    eng._skip_stat_add("p5", "20261202", "RED_CARD:P5-07")
    eng._skip_stat_add("p5", "20261202", "MIN_SCORE:41.2<45.0")
    eng._skip_stat_add("p5", "20261202", "ALREADY_HELD")

    stats = eng._skip_stat_drain("p5", "20261202")
    assert stats["RED_CARD"] == 2
    assert stats["MIN_SCORE"] == 1
    assert stats["ALREADY_HELD"] == 1
    # drain 是「取走即清空」，避免跨批重复计入
    assert eng._skip_stat_drain("p5", "20261202") == {}


def test_skip_funnel_format_is_readable():
    from core.paper_trading import engine as eng

    txt = eng._format_skip_funnel({"RED_CARD": 3, "MIN_SCORE": 1}, total=10)
    assert "RED_CARD[3]" in txt and "合计4/10" in txt
    assert eng._format_skip_funnel({}, total=0) == "无拦截"


def test_skip_stat_key_strips_detail():
    from core.paper_trading import engine as eng

    assert eng._skip_stat_key("MIN_SCORE:41.2<45.0") == "MIN_SCORE"
    assert eng._skip_stat_key("TEMP_SCORE_BAND:12.3%") == "TEMP_SCORE_BAND"
    assert eng._skip_stat_key("") == "UNKNOWN"


# ==================== 5. DeepSeek 配置不再静默截断 ====================

def test_deepseek_timeout_and_max_tokens_not_silently_clamped(monkeypatch):
    import core.config_manager as cm

    monkeypatch.setattr(
        cm, "_load_yaml_raw",
        lambda force=False: {
            "deepseek_analysis": {
                "enabled": True, "api_key": "x", "base_url": "https://e.invalid",
                "model": "deepseek-v4-pro", "timeout_seconds": 90, "max_tokens": 800,
            }
        },
    )
    cfg = cm.get_deepseek_analysis_config()
    assert cfg["timeout_seconds"] == 90.0, "90 秒不应被压成 30 秒"
    assert cfg["max_tokens"] == 800, "800 tokens 不应被压成 600"


def test_deepseek_out_of_range_still_clamped(monkeypatch):
    import core.config_manager as cm

    monkeypatch.setattr(
        cm, "_load_yaml_raw",
        lambda force=False: {
            "deepseek_analysis": {
                "enabled": True, "api_key": "x", "base_url": "https://e.invalid",
                "model": "deepseek-v4-pro", "timeout_seconds": 9999, "max_tokens": 99999,
            }
        },
    )
    cfg = cm.get_deepseek_analysis_config()
    assert cfg["timeout_seconds"] == 240.0
    assert cfg["max_tokens"] == 1600
