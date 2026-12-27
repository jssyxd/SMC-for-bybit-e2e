"""Config loading, hashing and fail-closed validation tests."""
from __future__ import annotations

import dataclasses

import pytest

from smc_e2e.config import (
    DEFAULT_SYMBOLS,
    config_hash,
    default_config,
    load_config,
    validate_config,
)


def test_default_config_universe_and_hash():
    cfg = default_config()
    assert cfg.universe.symbols == ("BTCUSDT", "ETHUSDT", "BNBUSDT")
    assert cfg.strategy.baseline_id == "v4_1_frozen"
    assert cfg.strategy.u_max == 0.30 and cfg.strategy.c_max == 0.30
    assert cfg.strategy.tp1_fraction == 0.30 and cfg.strategy.tp1_fallback is True
    assert cfg.gate_tuning.enabled is True
    assert cfg.risk.max_concurrent_positions == 3
    validate_config(cfg)
    h1 = config_hash(cfg)
    # data roots must not affect the canonical hash
    cfg2 = dataclasses.replace(cfg, data=dataclasses.replace(cfg.data, root="/tmp/other"))
    assert config_hash(cfg2) == h1


def test_load_yaml_repo_configs():
    cfg = load_config("configs/e2e_bybit.yaml")
    assert cfg.universe.symbols == DEFAULT_SYMBOLS
    assert cfg.strategy.baseline_id == "v4_1_frozen"
    assert cfg.strategy.tp1_fraction == 0.30 and cfg.gate_tuning.enabled
    alt = load_config("configs/e2e_bybit_v4_logrun.yaml")
    assert alt.strategy.baseline_id == "v4_log_run"
    assert alt.strategy.u_max == 0.35 and alt.strategy.c_max == 0.40
    assert alt.strategy.tp1_fraction == 0.30
    assert config_hash(alt) != config_hash(cfg)


def test_unknown_key_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("unknown_key: 1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(bad)
    from smc_e2e.config import E2EConfig
    with pytest.raises(ValueError):
        E2EConfig.from_dict({"nope": 1})


def test_reject_sol_universe():
    cfg = default_config()
    bad = dataclasses.replace(cfg, universe=dataclasses.replace(cfg.universe, symbols=("BTCUSDT", "ETHUSDT", "SOLUSDT")))
    with pytest.raises(ValueError):
        validate_config(bad)


def test_reject_geometry_drift_on_frozen_baseline():
    cfg = default_config()
    bad = dataclasses.replace(cfg, strategy=dataclasses.replace(cfg.strategy, tp1_fraction=0.50))
    with pytest.raises(ValueError):
        validate_config(bad)
    bad2 = dataclasses.replace(cfg, strategy=dataclasses.replace(cfg.strategy, tp1_fallback=False))
    with pytest.raises(ValueError):
        validate_config(bad2)


def test_gate_params_are_not_frozen():
    cfg = default_config()
    tunable = dataclasses.replace(
        cfg, strategy=dataclasses.replace(cfg.strategy, u_max=0.42, c_max=0.27)
    )
    validate_config(tunable)
    assert config_hash(tunable) != config_hash(cfg)
    # gate tuning can be enabled/disabled and grids are validated
    bad = dataclasses.replace(
        cfg, gate_tuning=dataclasses.replace(cfg.gate_tuning, u_max_grid=())
    )
    with pytest.raises(ValueError):
        validate_config(bad)


def test_custom_baseline_allows_geometry_ablation():
    cfg = default_config()
    custom = dataclasses.replace(
        cfg, strategy=dataclasses.replace(cfg.strategy, baseline_id="custom", tp1_fraction=0.50)
    )
    validate_config(custom)


def test_scalar_min_score_expands_to_symbols():
    from smc_e2e.config import E2EConfig
    d = default_config().to_dict()
    d["strategy"]["min_score"] = 55.0
    cfg = E2EConfig.from_dict(d)
    assert cfg.strategy.min_score == {s: 55.0 for s in DEFAULT_SYMBOLS}
    validate_config(cfg)


def test_reject_min_score_unknown_symbol():
    from smc_e2e.config import E2EConfig
    d = default_config().to_dict()
    d["strategy"]["min_score"]["SOLUSDT"] = 60.0
    with pytest.raises(ValueError):
        E2EConfig.from_dict(d)


def test_walkforward_requires_contiguous_step():
    cfg = default_config()
    bad = dataclasses.replace(cfg, walkforward=dataclasses.replace(cfg.walkforward, step_months=1))
    with pytest.raises(ValueError):
        validate_config(bad)


def test_env_override_roots(monkeypatch, tmp_path):
    from smc_e2e.config import load_config as lc
    monkeypatch.setenv("BYBIT_DATA_ROOT", str(tmp_path / "bars"))
    monkeypatch.setenv("BYBIT_FUNDING_ROOT", str(tmp_path / "fund"))
    cfg = lc("configs/e2e_bybit.yaml")
    assert cfg.data.root == str(tmp_path / "bars")
    assert cfg.data.funding_root == str(tmp_path / "fund")
