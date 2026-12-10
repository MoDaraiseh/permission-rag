"""Dashboard aggregation and rendering (no database)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.ops.dashboard import Row, percentile, render, summarize

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _row(model="claude-sonnet-5-5", hit=False, cost=0.01, ms=1000.0, rule="simple", tenant="tenant_alpha",
         outcome="ok", days_ago=0) -> Row:
    return Row(NOW - timedelta(days=days_ago), tenant, "legal", outcome, "claude", rule, model, hit,
               0 if hit else 1000, 0 if hit else 100, 0, 0, 0.0 if hit else cost, ms)


def test_nearest_rank_percentile_returns_an_observed_value():
    assert percentile([], 95) is None
    assert percentile([10, 20, 30, 40], 50) == 20
    assert percentile(list(range(1, 101)), 95) == 95


def test_summary_counts_cost_hits_and_failures():
    rows = [_row(cost=0.02), _row(model="claude-opus-5-5", cost=0.05, rule="reasoning", days_ago=1),
            _row(hit=True, ms=50), _row(outcome="error", ms=10)]
    s = summarize(rows, 7, today=NOW.date())
    assert (s["requests"], s["ok"], s["failed"]) == (4, 3, 1)
    assert abs(s["cost"] - 0.07) < 1e-9 and abs(s["hit_rate"] - 1 / 3) < 1e-9
    assert [m["model"] for m in s["models_table"]] == ["claude-sonnet-5-5", "claude-opus-5-5"]  # misses only
    assert s["models_table"][0]["n"] == 1
    assert {(r["rule"], r["cache_hit"]) for r in s["routes"]} == {("simple", False), ("simple", True),
                                                                   ("reasoning", False)}
    days = dict(s["daily"])
    assert days[NOW.date()] == {"claude-sonnet-5-5": 0.02} and len(s["daily"]) == 7


def test_render_escapes_values_and_handles_no_data():
    page = render(summarize([_row(model="<script>x</script>")], 7, today=NOW.date()), NOW)
    assert "<script>x" not in page and "&lt;script&gt;x" in page
    empty = render(summarize([], 7, today=NOW.date()), NOW)
    assert "No model cost in this window" in empty and "<svg" not in empty
