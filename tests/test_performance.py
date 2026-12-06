import csv
import io
import json
import math
import sqlite3

from fastapi.testclient import TestClient
import pytest

from trenddesk.app import create_app
from trenddesk.auth import hash_password
from trenddesk.performance import account_observation, build_performance, stream_performance_csv
from trenddesk.runtime import Runtime
from trenddesk.settings import Settings
from trenddesk.store import Store


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "history.sqlite")
    yield value
    value.close()


def record(store, equities, *, start=600, wallet=100):
    for index, equity in enumerate(equities):
        store.add_equity(equity, equity - wallet, wallet, timestamp=start + index * 60)


def test_empty_and_single_observation_keep_unknown_values_explicit(store):
    empty = build_performance(store, "all", now=600)
    assert empty["status"] == "empty"
    assert empty["series"] == []
    assert all(value is None for value in empty["summary"].values())
    assert empty["coverage"]["coverage_pct"] is None
    assert empty["coverage"]["stale"] is True
    store.add_equity(120, 20, timestamp=600)
    single = build_performance(store, "all", now=660)
    assert single["status"] == "single_sample"
    assert single["summary"]["change_usdt"] == 0
    assert single["summary"]["change_pct"] == 0
    assert single["summary"]["max_drawdown_pct"] == 0
    assert single["summary"]["latest_wallet_balance"] is None
    assert single["coverage"]["wallet_samples"] == 0
    assert single["coverage"]["coverage_pct"] == 100


def test_percentage_and_amount_drawdown_maxima_are_separate_events(store):
    record(store, [110, 100, 200, 185])
    result = build_performance(store, "all", now=780)
    summary = result["summary"]
    assert summary["max_drawdown_pct"] == pytest.approx(1000 / 110)
    assert summary["max_drawdown_amount_at_max_pct"] == 10
    assert summary["max_drawdown_pct_peak_time"] == 600
    assert summary["max_drawdown_pct_trough_time"] == 660
    assert summary["max_drawdown_usdt"] == 15
    assert summary["max_drawdown_usdt_peak_time"] == 720
    assert summary["max_drawdown_usdt_trough_time"] == 780
    assert summary["current_drawdown_pct"] == 7.5
    assert summary["change_usdt"] == 75
    assert summary["change_pct"] == pytest.approx(75 / 110 * 100)


@pytest.mark.parametrize("values,amount,pct,change_pct", [
    ([0, 0, 0], 0, None, None),
    ([-10, -20, -5], 10, None, None),
    ([0, 100, -20], 120, 120, None),
    ([100, 120, 60, -10, 130], 130, 130 / 120 * 100, 30),
])
def test_zero_and_nonpositive_equity_have_defined_amounts_without_fake_percentages(store, values, amount, pct, change_pct):
    record(store, values)
    result = build_performance(store, "all", now=600 + 60 * len(values))
    assert result["summary"]["max_drawdown_usdt"] == amount
    assert result["summary"]["max_drawdown_pct"] == pytest.approx(pct) if pct is not None else result["summary"]["max_drawdown_pct"] is None
    assert result["summary"]["change_pct"] == pytest.approx(change_pct) if change_pct is not None else result["summary"]["change_pct"] is None
    json.dumps(result, allow_nan=False)


def test_window_is_inclusive_and_does_not_inherit_earlier_peak(store):
    end = 200000 // 60 * 60
    boundary = end - 86400
    for timestamp, equity in [(boundary - 60, 1000), (boundary, 100), (end, 90), (end + 60, 500)]:
        store.add_equity(equity, 0, equity, timestamp=timestamp)
    selected = build_performance(store, "24h", now=end)
    assert [p["time"] for p in selected["series"]] == [boundary, end]
    assert selected["summary"]["max_drawdown_pct"] == 10
    assert selected["summary"]["peak_equity"] == 100
    assert selected["window"] == {"from": boundary, "to": end}
    assert build_performance(store, "all", now=end)["summary"]["peak_equity"] == 1000


def test_gaps_staleness_and_observed_span_coverage_are_explicit(store):
    for timestamp in [600, 660, 900]:
        store.add_equity(100, 0, 100, timestamp=timestamp)
    result = build_performance(store, "all", now=1200)
    coverage = result["coverage"]
    assert coverage["observed_from"] == 600
    assert coverage["observed_to"] == 900
    assert coverage["expected_samples"] == 6
    assert coverage["missing_samples"] == 3
    assert coverage["coverage_pct"] == 50
    assert coverage["gaps"] == [{"from": 720, "to": 840, "missing_samples": 3}]
    assert coverage["max_gap_seconds"] == 180
    assert coverage["age_seconds"] == 300
    assert coverage["stale"] is True
    assert [p["gap_before"] for p in result["series"]] == [False, False, True]


def test_full_raw_statistics_and_extrema_survive_bounded_downsampling(store):
    values = [100 + math.sin(i / 7) * 5 for i in range(4000)]
    values[1151], values[1152], values[2700] = 300, -60, 400
    record(store, values)
    reduced = build_performance(store, "all", now=600 + 60 * len(values), limit=48)
    full = build_performance(store, "all", now=600 + 60 * len(values), limit=5000)
    assert reduced["summary"] == full["summary"]
    assert reduced["coverage"] == full["coverage"]
    assert len(reduced["series"]) <= 48
    assert reduced["downsampling"]["applied"] is True
    assert reduced["downsampling"]["input_points"] == len(values)
    retained = {point["time"] for point in reduced["series"]}
    assert {600, 600 + 1151 * 60, 600 + 1152 * 60, 600 + 2700 * 60, 600 + 3999 * 60} <= retained
    assert reduced["summary"]["max_drawdown_pct"] == 120
    assert reduced["summary"]["max_drawdown_usdt"] == 360


def test_downsampled_gap_flags_preserve_omitted_wallet_and_observation_gaps(store):
    for i in range(400):
        if i == 101:
            continue
        store.add_equity(100, 0, None if i == 51 else 100, timestamp=600 + i * 60)
    result = build_performance(store, "all", now=24600, limit=24)
    assert len(result["series"]) <= 24
    assert 600 + 51 * 60 not in {p["time"] for p in result["series"]}
    assert any(p["wallet_gap_before"] for p in result["series"])
    assert any(p["gap_before"] for p in result["series"])
    assert result["coverage"]["wallet_samples"] == 398


def test_gap_list_is_bounded_without_losing_counts_or_chart_breaks(store):
    for i in range(120):
        store.add_equity(100, 0, 100, timestamp=600 + i * 120)
    result = build_performance(store, "all", now=15000, limit=24)
    assert len(result["coverage"]["gaps"]) == 100
    assert result["coverage"]["gap_count"] == 119
    assert result["coverage"]["gaps_truncated"] is True
    assert all(p["gap_before"] for p in result["series"][1:])


def test_migration_preserves_legacy_rows_and_old_release_insert_contract(tmp_path):
    path = tmp_path / "legacy.sqlite"
    old = sqlite3.connect(path)
    old.execute("CREATE TABLE equity(time INTEGER PRIMARY KEY,value REAL NOT NULL,unrealised REAL NOT NULL)")
    old.execute("INSERT INTO equity VALUES(600,118.12493158,0)")
    old.commit()
    old.close()
    migrated = Store(path)
    try:
        assert [r[1] for r in migrated.db.execute("PRAGMA table_info(equity)")] == ["time", "value", "unrealised"]
        migrated.db.execute("INSERT INTO equity VALUES(660,119,1)")
        migrated.db.commit()
        migrated.add_equity(120, 2, 118, timestamp=720)
        result = build_performance(migrated, "all", now=720)
        assert [p["equity"] for p in result["series"]] == [118.12493158, 119, 120]
        assert [p["wallet_balance"] for p in result["series"]] == [None, None, 118]
        second = Store(path)
        second.close()
        assert build_performance(migrated, "all", now=720) == result
    finally:
        migrated.close()


def test_equity_and_wallet_are_atomic_and_updates_keep_one_row_per_minute(store):
    store.add_equity(100, 0, 100, timestamp=601)
    store.add_equity(101, 1, 100, timestamp=659)
    assert build_performance(store, "all", now=660)["coverage"]["raw_samples"] == 1
    store.db.execute("CREATE TRIGGER reject_detail BEFORE INSERT ON equity_details BEGIN SELECT RAISE(ABORT,'forced'); END")
    store.db.commit()
    with pytest.raises(sqlite3.IntegrityError, match="forced"):
        store.add_equity(102, 2, 100, timestamp=660)
    assert store.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == 1


@pytest.mark.parametrize("equity,unrealised,wallet", [(None, 0, 100), (100, math.inf, 100), (math.nan, 0, 100), (100, 0, -math.inf), (True, 0, 100)])
def test_bad_new_observations_are_rejected_without_zero_insertion(store, equity, unrealised, wallet):
    with pytest.raises(ValueError):
        store.add_equity(equity, unrealised, wallet, timestamp=600)
    assert store.db.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == 0


def test_invalid_retained_rows_are_counted_and_exported_but_not_treated_as_zero(store):
    store.add_equity(100, 0, timestamp=600)
    store.db.execute("INSERT INTO equity VALUES(660,?,0)", (math.inf,))
    store.db.execute("INSERT INTO equity VALUES(720,90,?)", ("missing",))
    store.db.commit()
    store.add_equity(80, -20, 100, timestamp=780)
    result = build_performance(store, "all", now=780)
    assert result["coverage"]["raw_samples"] == 4
    assert result["coverage"]["invalid_samples"] == 2
    assert result["summary"]["max_drawdown_pct"] == 20
    assert result["series"][-1]["gap_before"] is True
    rows = list(csv.DictReader(io.StringIO("".join(stream_performance_csv(store, "all", now=780)))))
    assert len(rows) == 4
    assert rows[0]["wallet_balance_usdt"] == ""
    assert [r["valid_sample"] for r in rows] == ["true", "false", "false", "true"]
    assert rows[1]["equity_usdt"] == ""
    assert rows[-1]["drawdown_pct"] == "20.0"
    json.dumps(result, allow_nan=False)


def test_csv_stream_is_raw_unreduced_and_range_filtered(store):
    record(store, list(range(100, 2700)))
    end = 600 + 2599 * 60
    chunks = list(stream_performance_csv(store, "24h", now=end))
    rows = list(csv.DictReader(io.StringIO("".join(chunks))))
    assert len(chunks) > 2
    assert len(rows) == 1441
    assert int(rows[0]["time"]) == end - 86400
    assert int(rows[-1]["time"]) == end
    assert all(r["valid_sample"] == "true" for r in rows)


def test_snapshot_is_read_only_consistent_and_does_not_block_concurrent_writes(store):
    store.add_equity(100, 0, 100, timestamp=600)
    with store.equity_snapshot() as connection:
        assert connection.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == 1
        store.add_equity(101, 1, 100, timestamp=660)
        assert connection.execute("SELECT COUNT(*) FROM equity").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM equity")
    assert build_performance(store, "all", now=660)["coverage"]["valid_samples"] == 2


class NoNetworkClient:
    def get(self, *args, **kwargs):
        raise AssertionError("No exchange calls belong in performance routes")

    def post(self, *args, **kwargs):
        raise AssertionError("No exchange writes belong in performance routes")


class ForbiddenLock:
    def __enter__(self):
        raise AssertionError("Performance must not acquire the execution lock")

    def __exit__(self, *args):
        pass


def test_authenticated_performance_routes_do_not_touch_execution_lock_or_state(tmp_path):
    settings = Settings(tmp_path, "https://testserver", hash_password("test-password"), worker_enabled=False)
    runtime = Runtime(settings, client=NoNetworkClient())
    app = create_app(settings, runtime)
    with TestClient(app, base_url="https://testserver") as client:
        for path in ["/api/performance", "/api/performance.csv"]:
            assert client.get(path).status_code == 401
        assert client.post("/api/login", json={"password": "test-password"}, headers={"X-Requested-With": "TrendDesk", "Origin": "https://testserver"}).status_code == 200
        runtime.store.add_equity(118, 0, 118)
        before = json.dumps(runtime.execution, sort_keys=True)
        original_lock = runtime.lock
        runtime.lock = ForbiddenLock()
        try:
            for selected_range in ["24h", "7d", "30d", "all"]:
                response = client.get("/api/performance", params={"range": selected_range})
                assert response.status_code == 200
                assert response.json()["summary"]["ending_equity"] == 118
                assert response.headers["cache-control"] == "no-store"
                exported = client.get("/api/performance.csv", params={"range": selected_range})
                assert exported.status_code == 200
                assert selected_range in exported.headers["content-disposition"]
                assert "wallet_balance_usdt" in exported.text
            assert client.get("/api/performance?range=invalid").status_code == 422
            assert client.get("/api/performance.csv?range=invalid").status_code == 422
        finally:
            runtime.lock = original_lock
        assert json.dumps(runtime.execution, sort_keys=True) == before
        assert runtime.store.get("execution") is None


@pytest.mark.parametrize("field", ["equity", "walletBalance", "unrealisedPnl"])
@pytest.mark.parametrize("invalid", [None, "", "NaN", "Infinity", True])
def test_raw_account_observation_never_uses_normalized_zero_defaults(field, invalid):
    coin = {"coin": "USDT", "equity": "120", "walletBalance": "118", "unrealisedPnl": "2"}
    coin[field] = invalid
    assert account_observation({"coin": [coin]}) is None
    del coin[field]
    assert account_observation({"coin": [coin]}) is None


def test_real_zero_and_negative_raw_account_values_are_retained():
    coin = {"coin": "USDT", "equity": "0", "walletBalance": "10", "unrealisedPnl": "-10"}
    assert account_observation({"coin": [coin]}) == (0, -10, 10)
    assert account_observation({"coin": [coin, coin]}) is None
    assert account_observation({"coin": []}) is None
    assert account_observation({}) is None


def test_runtime_records_raw_wallet_fields_and_skips_incomplete_samples(tmp_path):
    coin = {"coin": "USDT", "equity": "118", "walletBalance": "116", "unrealisedPnl": "2"}

    class FakeClient(NoNetworkClient):
        def get(self, path, params=None):
            if path == "/v5/account/info":
                return {"result": {"marginMode": "ISOLATED_MARGIN"}}
            if path == "/v5/account/wallet-balance":
                assert params == {"accountType": "UNIFIED", "coin": "USDT"}
                return {"result": {"list": [{"accountType": "UNIFIED", "coin": [coin]}]}}
            raise AssertionError(path)

        def positions(self, symbol):
            return [{"symbol": symbol, "size": "0", "positionIdx": 0}] if symbol else []

    settings = Settings(tmp_path, "https://testserver", "", worker_enabled=False)
    runtime = Runtime(settings, client=FakeClient())
    runtime._all_pages = lambda *args: []
    runtime.refresh_account()
    result = build_performance(runtime.store, "all")
    assert result["summary"]["latest_wallet_balance"] == 116
    assert result["summary"]["latest_unrealised_pnl"] == 2
    del coin["equity"]
    assert runtime.refresh_account()["equity"] == 0  # Existing account normalization is unchanged.
    after = build_performance(runtime.store, "all")
    assert after["summary"]["ending_equity"] == 118
    assert after["coverage"]["raw_samples"] == 1
    coin.update(equity="0", walletBalance="0", unrealisedPnl="0")
    runtime.refresh_account()
    explicit_zero = build_performance(runtime.store, "all")
    assert explicit_zero["summary"]["ending_equity"] == 0
    assert explicit_zero["summary"]["latest_wallet_balance"] == 0
    assert explicit_zero["summary"]["latest_unrealised_pnl"] == 0
    assert runtime.store.get("execution") is None
    runtime.store.close()
