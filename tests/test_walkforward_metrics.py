"""Walk-forward fold, metrics, gates, registry and Bybit execution tests."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from smc_e2e.backtest.metrics import (
    attribution,
    bootstrap_lcb,
    bootstrap_month_lcb,
    gate_verdict,
    round_metrics,
    wilson_lower,
)
from smc_e2e.config import GateConfig, WalkForwardConfig, default_config
from smc_e2e.evaluation.walkforward import (
    fold_for_ts,
    fold_summary,
    generate_folds,
    matured_mask,
    parse_date_ms,
)
from smc_e2e.execution.bybit import (
    BybitV5Client,
    DemoExecutionAdapter,
    build_order_payload,
    from_instrument_id,
    sign_request,
    to_instrument_id,
)
from smc_e2e.models.meta_label import (
    choose_threshold,
    load_bundle,
    predict_proba,
    save_bundle,
    train_meta_label,
)
from smc_e2e.models.registry import ImmutableRegistry, verify_directory, write_manifest
from smc_e2e.types import BAR_MS


def test_parse_date_ms_utc():
    assert parse_date_ms("1970-01-02") == 86400 * 1000
    assert parse_date_ms("1970-01-02T00:00:00Z") == 86400 * 1000
    with pytest.raises(ValueError):
        parse_date_ms("not-a-date")


def test_generate_folds_windows_and_contiguity():
    wf = WalkForwardConfig(
        start="2022-01-01", end="2024-01-01",
        train_months=12, val_months=2, test_months=2, step_months=2,
        max_folds=0,
    )
    folds = generate_folds(wf)
    assert len(folds) >= 4
    assert folds[0].train_start_ms == parse_date_ms("2022-01-01")
    assert folds[0].train_end_ms == parse_date_ms("2023-01-01")
    assert folds[0].val_end_ms == parse_date_ms("2023-03-01")
    assert folds[0].test_start_ms == parse_date_ms("2023-03-01")
    assert folds[0].test_end_ms == parse_date_ms("2023-05-01")
    for a, b in zip(folds, folds[1:]):
        assert a.test_end_ms == b.test_start_ms  # contiguous test windows
        assert a.index + 1 == b.index
    assert folds[-1].test_end_ms <= parse_date_ms("2024-01-01")
    assert fold_for_ts(folds, folds[1].test_start_ms) == 1
    assert fold_for_ts(folds, folds[0].test_start_ms - 1) == -1
    limited = generate_folds(wf, max_folds=2)
    assert len(limited) == 2


def test_fold_summary_excludes_outside_rounds_and_tracks_funding():
    wf = WalkForwardConfig(start="2022-01-01", end="2022-07-01",
                           train_months=1, val_months=1, test_months=1, step_months=1)
    folds = generate_folds(wf)
    f = folds[0]
    rounds = [
        {"fold": 0, "net_pnl": 10.0, "exit_ts_ms": f.test_start_ms + 1000, "funding_complete": True},
        {"fold": 0, "net_pnl": -5.0, "exit_ts_ms": f.test_start_ms + 2000, "funding_complete": False},
        {"fold": -1, "net_pnl": 999.0, "exit_ts_ms": f.test_start_ms - 5, "funding_complete": True},
    ]
    fs = fold_summary(rounds, folds)
    assert fs["active_folds"] == 1
    assert fs["positive_folds"] == 1 and fs["positive_fold_ratio"] == 1.0
    assert fs["funding_incomplete_rounds"] == 1


def test_metrics_and_bootstrap_lcb():
    rounds = [
        {"net_pnl": 10.0, "gross_pnl": 12.0, "fees": 2.0, "funding": 0.0, "r_net": 0.5, "exit_ts_ms": 1},
        {"net_pnl": -5.0, "gross_pnl": -4.0, "fees": 1.0, "funding": 0.0, "r_net": -0.25, "exit_ts_ms": 2},
        {"net_pnl": 20.0, "gross_pnl": 21.0, "fees": 1.0, "funding": 0.0, "r_net": 1.0, "exit_ts_ms": 3},
    ]
    m = round_metrics(rounds, initial_equity=1000.0)
    assert m["trades"] == 3 and m["wins"] == 2
    assert m["win_rate"] == pytest.approx(2 / 3)
    assert m["net_pnl"] == pytest.approx(25.0)
    assert m["fees"] == pytest.approx(4.0)
    assert m["profit_factor"] == pytest.approx(30.0 / 5.0)
    assert m["final_equity"] == pytest.approx(1025.0)
    assert m["avg_r"] == pytest.approx((0.5 - 0.25 + 1.0) / 3)
    assert 0.0 <= m["win_rate_wilson_lb"] <= m["win_rate"]
    # losing-only rounds
    m2 = round_metrics([{"net_pnl": -3.0, "gross_pnl": -2.0, "fees": 1.0, "funding": 0.0,
                         "r_net": -0.5, "exit_ts_ms": 1}], initial_equity=100.0)
    assert m2["net_expectancy"] < 0 and m2["profit_factor"] == 0.0
    assert m2["max_drawdown_pct"] == pytest.approx(0.03)
    # empty
    m3 = round_metrics([], initial_equity=1000.0)
    assert m3["trades"] == 0 and m3["final_equity"] == 1000.0
    # bootstrap: deterministic and bounded
    b1 = bootstrap_lcb([1.0] * 50, block=5, n_boot=200, seed=0)
    assert b1 == pytest.approx(1.0)
    b2 = bootstrap_lcb([1.0] * 25 + [-1.0] * 25, block=5, n_boot=300, seed=0)
    assert b2 < 0.0
    assert bootstrap_lcb([], block=5) == 0.0
    assert wilson_lower(0, 0) == 0.0


def test_month_cluster_lcb_and_gate_fail_closed():
    day = 24 * 3600 * 1000
    rounds = [
        {"net_pnl": 5.0, "gross_pnl": 5.0, "fees": 0.0, "funding": 0.0, "r_net": 0.2,
         "exit_ts_ms": (30 * d + 1000) * day}
        for d in range(12)
    ]
    mlcb = bootstrap_month_lcb(rounds, n_boot=200, seed=0)
    assert mlcb == pytest.approx(5.0)
    gcfg = GateConfig()
    good = {
        "trades": 500, "win_rate": 0.5, "net_pnl": 1000.0, "net_expectancy": 2.0,
        "profit_factor": 1.5, "max_drawdown_pct": 0.05, "bootstrap_net_lcb": 0.5,
        "bootstrap_month_lcb": 0.4, "sharpe": 1.0,
    }
    fs = {"positive_fold_ratio": 0.8, "funding_incomplete_rounds": 0}
    v = gate_verdict(good, gcfg, fs)
    assert v["pass"] is True and v["failed_checks"] == []
    # missing fold stats must fail closed
    v_missing = gate_verdict(good, gcfg, None)
    assert not v_missing["pass"]
    assert "positive_fold_ratio" in v_missing["failed_checks"]
    assert "funding_complete" in v_missing["failed_checks"]
    # funding incomplete must fail
    v_f = gate_verdict(good, gcfg, {"positive_fold_ratio": 0.8, "funding_incomplete_rounds": 2})
    assert not v_f["pass"] and "funding_complete" in v_f["failed_checks"]
    # zero bootstrap LCB must NOT pass (strictly > threshold)
    bad = dict(good, bootstrap_net_lcb=0.0)
    assert not gate_verdict(bad, gcfg, fs)["pass"]
    # attribution smoke
    attr = attribution([
        {"symbol": "BTCUSDT", "direction": "long", "outcome": "TP2", "net_pnl": 10.0,
         "gross_pnl": 11.0, "fees": 1.0, "funding": 0.0, "exit_ts_ms": 1640995200000},
        {"symbol": "ETHUSDT", "direction": "short", "outcome": "STOP_LOSS", "net_pnl": -4.0,
         "gross_pnl": -3.0, "fees": 1.0, "funding": 0.0, "exit_ts_ms": 1640995200000},
    ])
    assert attr["by_symbol"]["BTCUSDT"]["net_pnl"] == 10.0
    assert attr["by_direction"]["short"]["trades"] == 1
    assert "2022-01" in attr["by_month"]


def _toy_model_df(n, seed=0):
    rng = np.random.default_rng(seed)
    x1 = rng.normal(size=n)
    x2 = rng.normal(size=n)
    y = (x1 + 0.5 * x2 > 0.0).astype(int)
    net_r = np.where(y == 1, rng.uniform(0.5, 2.0, n), rng.uniform(-1.5, -0.2, n))
    return pd.DataFrame({
        "f1": x1, "f2": x2, "win": y.astype(bool), "net_r": net_r,
        "filled": True, "valid": True,
    })


def test_meta_label_train_threshold_save_load(tmp_path):
    cfg = default_config().model
    cfg = dataclasses.replace(cfg, n_estimators=30, num_leaves=7, min_child_samples=5,
                              threshold_grid=(0.3, 0.5, 0.7), min_val_trades=5)
    train_df = _toy_model_df(600, seed=1)
    val_df = _toy_model_df(200, seed=2)
    bundle, info = train_meta_label(train_df, val_df, ["f1", "f2"], cfg)
    assert bundle.threshold in (0.3, 0.5, 0.7)
    assert 0.0 <= info["val_win_rate"] <= 1.0
    assert set(info) >= {"threshold", "val_trades", "val_win_rate", "val_net_expectancy", "val_sufficient"}
    assert info["val_sufficient"] is True
    probs = predict_proba(bundle, val_df)
    assert probs.shape == (200,) and np.all((probs >= 0) & (probs <= 1))
    assert probs.mean() > 0.2  # learns the separable signal
    d = save_bundle(bundle, tmp_path / "bundle")
    loaded = load_bundle(d)
    assert loaded.threshold == bundle.threshold
    assert np.allclose(predict_proba(loaded, val_df), probs)
    # one-class training -> constant probability, no crash
    one = train_df.copy()
    one["win"] = True
    b1, info1 = train_meta_label(one, val_df, ["f1", "f2"], cfg)
    p1 = predict_proba(b1, val_df)
    assert np.allclose(p1, 1.0)
    # insufficient validation trades -> val_sufficient False
    cfg2 = dataclasses.replace(cfg, min_val_trades=10_000)
    _, info2 = train_meta_label(train_df, val_df, ["f1", "f2"], cfg2)
    assert info2["val_sufficient"] is False


def test_registry_publish_verify_tamper_and_activation(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "model.txt").write_text("model-v1", encoding="utf-8")
    (src / "metadata.json").write_text(json.dumps({"threshold": 0.5}), encoding="utf-8")
    reg = ImmutableRegistry(tmp_path / "registry")
    vdir = reg.publish("fold_00", {"model.txt": src / "model.txt",
                                   "metadata.json": src / "metadata.json"},
                       {"config_hash": "abc", "fold": 0})
    assert vdir.exists()
    assert reg.verify("fold_00") is True
    assert reg.list_versions() == ["fold_00"]
    assert reg.active() is None
    with pytest.raises(FileExistsError):
        reg.publish("fold_00", {"model.txt": src / "model.txt"}, {"config_hash": "abc"})
    reg.activate("fold_00")
    assert reg.active() == "fold_00"
    # tamper -> verify fails and activation refused
    (vdir / "model.txt").write_text("tampered", encoding="utf-8")
    assert reg.verify("fold_00") is False
    with pytest.raises(ValueError):
        reg.activate("fold_00")
    # unrelated directory manifest verify
    d = tmp_path / "d"
    d.mkdir()
    (d / "a.txt").write_text("hi", encoding="utf-8")
    write_manifest(d, {"x": 1})
    assert verify_directory(d) is True
    (d / "a.txt").write_text("bye", encoding="utf-8")
    assert verify_directory(d) is False


def test_execution_symbol_mapping_payload_and_dry_run():
    assert to_instrument_id("BTCUSDT") == "BTCUSDT-LINEAR.BYBIT"
    assert to_instrument_id("ETHUSDT.LINEAR") == "ETHUSDT-LINEAR.BYBIT"
    assert from_instrument_id("BNBUSDT-LINEAR.BYBIT") == "BNBUSDT"
    with pytest.raises(ValueError):
        to_instrument_id("SOLUSDT")
    p = build_order_payload("BTCUSDT", "buy", 0.0123456, price=46123.456,
                            order_type="Limit", time_in_force="GTC", client_order_id="SMC4BTCENT00001")
    assert p["category"] == "linear" and p["symbol"] == "BTCUSDT"
    assert p["side"] == "Buy" and p["orderType"] == "Limit"
    assert p["qty"] == "0.012"  # floored to 0.001 step
    assert p["price"] == "46123.5"  # rounded to 0.1 tick
    assert p["orderLinkId"] == "SMC4BTCENT00001"
    assert "reduceOnly" not in p
    m = build_order_payload("ETHUSDT", "SELL", 1.239, order_type="Market", reduce_only=True)
    assert m["side"] == "Sell" and m["orderType"] == "Market" and m["reduceOnly"] is True
    stop = build_order_payload("BTCUSDT", "Sell", 0.01, order_type="Market", reduce_only=True,
                               trigger_price=29000.0, trigger_direction=2)
    assert stop["triggerPrice"] == "29000.0" and stop["triggerBy"] == "MarkPrice"
    assert stop["triggerDirection"] == 2 and stop["reduceOnly"] is True
    with pytest.raises(ValueError):
        build_order_payload("BTCUSDT", "Buy", 0.0001, price=50000.0)  # below min_qty
    with pytest.raises(ValueError):
        build_order_payload("BTCUSDT", "Buy", 0.001, price=1000.0)  # notional 1 < 5
    with pytest.raises(ValueError):
        build_order_payload("BTCUSDT", "Buy", 0.01, order_type="Limit")  # price required
    with pytest.raises(ValueError):
        build_order_payload("BTCUSDT", "Buy", 0.01, price=50000.0, client_order_id="bad-id!")

    # signing determinism
    s1 = sign_request("key", "secret", "1700000000000", "5000", "category=linear")
    s2 = sign_request("key", "secret", "1700000000000", "5000", "category=linear")
    assert s1 == s2 and len(s1) == 64

    # dry-run client never calls transport for writes; deterministic acks
    calls = []

    def transport(method, url, params, headers):
        calls.append((method, url, params, headers))
        return {"retCode": 0, "retMsg": "OK", "result": {"orderId": "EX-1"}}

    client = BybitV5Client(api_key="k", api_secret="s", demo=True, dry_run=True, transport=transport)
    adapter = DemoExecutionAdapter(client)
    a1 = adapter.entry_limit("BTCUSDT", 1, 0.01, 30000.0)
    assert a1.dry_run is True and a1.payload["symbol"] == "BTCUSDT"
    a2 = adapter.tp1_limit("BTCUSDT", 1, 0.005, 31000.0)
    assert a2.payload["reduceOnly"] is True and a2.payload["side"] == "Sell"
    assert a2.payload["orderType"] == "Limit" and a2.payload["price"] == "31000.0"
    a2b = adapter.tp2_market("BTCUSDT", 1, 0.005)
    assert a2b.payload["orderType"] == "Market" and a2b.payload["reduceOnly"] is True
    a3 = adapter.stop_loss_market("BTCUSDT", -1, 0.005)
    assert a3.payload["side"] == "Buy"
    a3b = adapter.stop_loss_market("BTCUSDT", 1, 0.005, trigger_price=29000.0)
    assert a3b.payload["orderType"] == "Market" and a3b.payload["reduceOnly"] is True
    assert a3b.payload["triggerPrice"] == "29000.0" and a3b.payload["triggerDirection"] == 2
    a4 = adapter.tp1_fallback_stop_market("BTCUSDT", 1, 0.005, trigger_price=31000.0)
    assert a4.payload["orderType"] == "Market" and a4.payload["reduceOnly"] is True
    assert a4.payload["triggerPrice"] == "31000.0" and a4.payload["triggerDirection"] == 2
    assert a4.payload["side"] == "Sell"
    assert calls == []  # dry-run writes did not touch the network
    # live mainnet without explicit env unlock is refused
    with pytest.raises(RuntimeError):
        BybitV5Client(api_key="k", api_secret="s", demo=False, dry_run=False, transport=transport)
    # mainnet dry-run still blocked? dry_run=True is allowed (no network), but place_order
    # checks live+not dry_run; verify explicit env unlock allows construction only in tests
    c_main = BybitV5Client(api_key="k", api_secret="s", demo=False, dry_run=True, transport=transport)
    assert c_main.base_url == "https://api.bybit.com"
    # signed GET goes through transport with Bybit headers
    c2 = BybitV5Client(api_key="k", api_secret="s", demo=True, dry_run=False,
                       transport=lambda m, u, p, h: {"retCode": 0, "retMsg": "OK", "result": {"list": []}})
    resp = c2.get_positions("BTCUSDT")
    assert resp["retCode"] == 0
