"""Typed E2E configuration for the SMC v4 Bybit pipeline.

All defaults target Bybit USDT-margined linear perpetuals ``BTCUSDT``,
``ETHUSDT``, ``BNBUSDT`` on 15m bars.  The legacy OKX code in ``strategy/`` and
``backtest/`` is intentionally not referenced here.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

DEFAULT_DATA_ROOT = "/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/bybit_perpetuals"
DEFAULT_FUNDING_ROOT = "/home/da/iflow/database/03_governed_lake/v2_parquet_lake/crypto/funding_rate_bybit"
DEFAULT_EXECUTION_ROOT = "/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging/bybit_1m"
DEFAULT_MARK_ROOT = "/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging/bybit_mark"
DEFAULT_SYMBOLS = ("BTCUSDT", "ETHUSDT", "BNBUSDT")
DEFAULT_INSTRUMENT_IDS = {
    "BTCUSDT": "BTCUSDT-LINEAR.BYBIT",
    "ETHUSDT": "ETHUSDT-LINEAR.BYBIT",
    "BNBUSDT": "BNBUSDT-LINEAR.BYBIT",
}


@dataclass(frozen=True)
class UniverseConfig:
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    venue: str = "BYBIT"
    product: str = "LINEAR"
    timeframe: str = "15m"
    higher_timeframes: tuple[str, ...] = ("1h", "4h")
    instrument_ids: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_INSTRUMENT_IDS))

    def to_dict(self) -> dict:
        return {
            "symbols": list(self.symbols),
            "venue": self.venue,
            "product": self.product,
            "timeframe": self.timeframe,
            "higher_timeframes": list(self.higher_timeframes),
            "instrument_ids": dict(self.instrument_ids),
        }


@dataclass(frozen=True)
class DataConfig:
    root: str = DEFAULT_DATA_ROOT
    funding_root: str = DEFAULT_FUNDING_ROOT
    # Signal timeframe is universe.timeframe (15m). Execution path resolution:
    # "15m" (legacy bar simulator) or "1m" (1m labels/simulator/backtest).
    execution_timeframe: str = "15m"
    execution_root: str = DEFAULT_EXECUTION_ROOT
    mark_root: str = DEFAULT_MARK_ROOT
    warmup_bars: int = 120
    validate: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class CostConfig:
    maker_fee_rate: float = 0.0002       # Bybit maker 2.0 bps
    taker_fee_rate: float = 0.00055      # Bybit taker 5.5 bps
    taker_slippage_bps: float = 0.0      # demo CSV shows no extra slippage beyond fee
    include_funding: bool = True
    funding_interval_hours: int = 8

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class StrategyConfig:
    name: str = "smc_v4"
    # Legacy provenance label only: "v4_1_frozen" / "v4_log_run" / "custom".
    # u_max / c_max are NOT frozen by baseline_id anymore; they are defaults
    # for the retrainable gate and can be updated by the ML/research loop
    # (see GateTuningConfig).
    baseline_id: str = "v4_1_frozen"
    # Frozen SMC geometry (configs/frozen_params.json + V5 exit semantics)
    ema_fast: int = 20
    ema_slow: int = 50
    ema_trend: int = 96
    atr_fast: int = 14
    atr_slow: int = 50
    atr_ratio_min: float = 0.45
    atr_ratio_max: float = 2.0
    vol_sma: int = 20
    vol_spike: float = 1.30
    clv_threshold: float = 0.35
    body_ratio_min: float = 0.30
    pullback_mult: float = 0.50
    entry_offset_atr: float = 0.20
    sl_atr_mult: float = 1.5
    sl_floor_pct: float = 0.005
    tp1_r: float = 1.5
    tp2_r: float = 2.0
    # SMC v5 exit semantics: TP1 1.5R limit (maker) closes 30%; TP2 2.0R is a
    # market (taker) exit for the remaining 70%; SL is market (taker).  Once
    # TP1 is filled and price trades beyond TP1 without touching TP2, the
    # first pullback closes the remaining 70% at TP1 (TP1 fallback, taker).
    tp1_fraction: float = 0.30
    tp1_fallback: bool = True
    # Retrainable Dirichlet gate thresholds (defaults only; not frozen).
    u_max: float = 0.30
    c_max: float = 0.30
    max_belief_min: float = 0.50
    min_score: dict[str, float] = field(default_factory=lambda: {
        "BTCUSDT": 60.0, "ETHUSDT": 60.0, "BNBUSDT": 60.0,
    })
    max_pending_bars: int = 3

    def min_score_for(self, symbol: str) -> float:
        v = self.min_score
        if isinstance(v, Mapping):
            return float(v.get(symbol, 60.0))
        return float(v)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class WalkForwardConfig:
    start: str = "2022-01-01"
    end: str = "2026-12-24"
    train_months: int = 18
    val_months: int = 3
    test_months: int = 3
    step_months: int = 3
    purge_bars: int = 4
    embargo_bars: int = 4
    min_train_samples: int = 200
    min_val_trades: int = 20
    max_folds: int = 0                 # 0 = all folds
    label_max_hold_bars: int = 0       # 0 = follow trade to exit (no timeout)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ModelConfig:
    enabled: bool = True
    type: str = "lightgbm_meta_label"
    target: str = "win"                    # win | net_r
    regression_objective: str = "huber"    # huber | regression (when target=net_r)
    huber_alpha: float = 0.5
    num_leaves: int = 15
    max_depth: int = 4
    learning_rate: float = 0.05
    n_estimators: int = 150
    min_child_samples: int = 50
    subsample: float = 0.8
    colsample_bytree: float = 0.8
    reg_lambda: float = 1.0
    threshold_grid: tuple[float, ...] = (0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70)
    min_val_trades: int = 20
    threshold_metric: str = "net_expectancy"
    # Optional fail-closed validation gate for the net-R regression arm:
    # require validation net_r mean - val_lcb_z * SE >= min_val_lcb (0.0 =
    # require the weighted validation edge to be statistically positive).
    min_val_lcb: float | None = None
    val_lcb_z: float = 1.96
    seed: int = 0
    num_threads: int = 1

    def to_dict(self) -> dict:
        d = asdict(self)
        d["threshold_grid"] = list(self.threshold_grid)
        return d


@dataclass(frozen=True)
class GateTuningConfig:
    """Per-fold selection of the non-frozen gate parameters u_max / c_max.

    Selected only from the fold's training window using matured labels; the
    test window is never used.  ``u_max`` / ``c_max`` defaults on
    ``StrategyConfig`` remain the fallback when selection is disabled or no
    candidate meets ``min_trades``.
    """

    enabled: bool = True
    selection_split: str = "train"          # train | validation (never test)
    u_max_grid: tuple[float, ...] = (0.20, 0.25, 0.30, 0.35, 0.40, 0.45)
    c_max_grid: tuple[float, ...] = (0.15, 0.20, 0.25, 0.30, 0.35)
    min_trades: int = 20
    objective: str = "net_lcb"              # net_lcb | net_expectancy
    lcb_z: float = 1.96

    def to_dict(self) -> dict:
        d = asdict(self)
        d["u_max_grid"] = list(self.u_max_grid)
        d["c_max_grid"] = list(self.c_max_grid)
        return d


@dataclass(frozen=True)
class SelectionValidationConfig:
    """Monthly nested validation for the non-frozen u_max/c_max gate.

    This is deliberately separate from the protected ``gate_tuning`` block
    (which must remain byte-for-byte compatible with governance policy v1).
    For each natural-month test slice starting at T, only data strictly before
    ``T - exclude_recent_days`` may be used.  Three overlapping lookback
    windows contribute sample weights (additive where windows overlap):

      * window1: ``[T-32d, T-2d)`` weight 1.0
      * window2: ``[T-93d, T-33d)`` weight 0.5
      * window3: ``[T-730d, T-2d)`` weight 0.2

    Every calendar month inside a window is split into first half-month IS
    (UTC day <= ``is_end_day``, default 15) and second half-month OOS
    (> 15).  Gate selection uses IS rows only; OOS half-month rows are used
    for nested validation and DSR/PBO diagnostics.  The outer test month is
    evaluated only after selection.
    """

    enabled: bool = True
    exclude_recent_days: int = 2
    window1_start_days: int = 32
    window1_end_days: int = 2
    window1_weight: float = 1.0
    window2_start_days: int = 93
    window2_end_days: int = 33
    window2_weight: float = 0.5
    window3_start_days: int = 730
    window3_end_days: int = 2
    window3_weight: float = 0.2
    is_end_day: int = 15
    pbo_blocks: int = 8
    pbo_max_combinations: int = 2000
    seed: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class RiskConfig:
    risk_pct: float = 0.01
    pool_margin: float = 0.90
    leverage: float = 3.0
    max_concurrent_positions: int = 3
    max_loss_streak: int = 3
    cooldown_bars: int = 48
    initial_equity: float = 100000.0
    daily_loss_limit_pct: float = 0.03
    kill_switch_drawdown_pct: float = 0.20
    # SMC v4 live has per-symbol 3-loss cooldown only; global halts are an
    # optional live/demo risk overlay and default off for pure research OOS.
    enable_daily_loss_limit: bool = False
    enable_kill_switch: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class GateConfig:
    min_oos_trades: int = 100
    min_net_expectancy: float = 0.0
    min_profit_factor: float = 1.2
    max_drawdown_pct: float = 0.20
    min_bootstrap_lcb: float = 0.0
    min_month_cluster_lcb: float = 0.0
    min_positive_fold_ratio: float = 0.5
    min_sharpe: float = 0.0
    require_positive_net: bool = True
    require_funding_coverage: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class E2EConfig:
    name: str = "smc_v4_bybit_e2e"
    version: str = "0.1.0"
    universe: UniverseConfig = field(default_factory=UniverseConfig)
    data: DataConfig = field(default_factory=DataConfig)
    costs: CostConfig = field(default_factory=CostConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    walkforward: WalkForwardConfig = field(default_factory=WalkForwardConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    gate_tuning: GateTuningConfig = field(default_factory=GateTuningConfig)
    selection_validation: SelectionValidationConfig = field(default_factory=SelectionValidationConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    gates: GateConfig = field(default_factory=GateConfig)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "universe": self.universe.to_dict(),
            "data": self.data.to_dict(),
            "costs": self.costs.to_dict(),
            "strategy": self.strategy.to_dict(),
            "walkforward": self.walkforward.to_dict(),
            "model": self.model.to_dict(),
            "gate_tuning": self.gate_tuning.to_dict(),
            "selection_validation": self.selection_validation.to_dict(),
            "risk": self.risk.to_dict(),
            "gates": self.gates.to_dict(),
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> "E2EConfig":
        d = dict(d or {})
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown top-level config keys: {sorted(unknown)}")
        sub = {
            "universe": UniverseConfig,
            "data": DataConfig,
            "costs": CostConfig,
            "strategy": StrategyConfig,
            "walkforward": WalkForwardConfig,
            "model": ModelConfig,
            "gate_tuning": GateTuningConfig,
            "selection_validation": SelectionValidationConfig,
            "risk": RiskConfig,
            "gates": GateConfig,
        }
        kwargs: dict[str, Any] = {}
        for k in ("name", "version"):
            if k in d and d[k] is not None:
                kwargs[k] = d[k]
        universe_symbols: tuple[str, ...] = DEFAULT_SYMBOLS
        if "universe" in d and d["universe"] is not None and "symbols" in d["universe"]:
            universe_symbols = tuple(d["universe"]["symbols"])
        for k, ty in sub.items():
            if k in d and d[k] is not None:
                val = dict(d[k])
                # ``min_score`` may be a scalar in YAML -> expand over the configured symbols.
                if k == "strategy" and "min_score" in val and not isinstance(val["min_score"], Mapping):
                    sc = float(val["min_score"])
                    val["min_score"] = {s: sc for s in universe_symbols}
                if k == "universe":
                    for key in ("symbols", "higher_timeframes"):
                        if key in val:
                            val[key] = tuple(val[key])
                if k == "model" and "threshold_grid" in val:
                    val["threshold_grid"] = tuple(val["threshold_grid"])
                if k == "gate_tuning":
                    for key in ("u_max_grid", "c_max_grid"):
                        if key in val:
                            val[key] = tuple(float(v) for v in val[key])
                field_names = {f for f in ty.__dataclass_fields__}  # type: ignore[attr-defined]
                extra = set(val) - field_names
                if extra:
                    raise ValueError(f"unknown keys in config.{k}: {sorted(extra)}")
                kwargs[k] = ty(**val)
        cfg = cls(**kwargs)
        validate_config(cfg)
        return cfg


def validate_config(cfg: E2EConfig) -> None:
    """Fail-closed validation of the E2E config invariants."""
    u = cfg.universe
    if tuple(u.symbols) != DEFAULT_SYMBOLS:
        raise ValueError(f"universe.symbols must be exactly {DEFAULT_SYMBOLS}, got {u.symbols}")
    if u.venue.upper() != "BYBIT":
        raise ValueError(f"universe.venue must be BYBIT, got {u.venue!r}")
    if u.product.upper() != "LINEAR":
        raise ValueError(f"universe.product must be LINEAR, got {u.product!r}")
    if u.timeframe != "15m":
        raise ValueError("universe.timeframe must be 15m for SMC v4")
    if str(getattr(cfg.data, "execution_timeframe", "15m")).lower() not in ("15m", "1m"):
        raise ValueError("data.execution_timeframe must be 15m or 1m")
    if not u.higher_timeframes or any(tf not in ("30m", "1h", "4h") for tf in u.higher_timeframes):
        raise ValueError(f"invalid higher_timeframes: {u.higher_timeframes}")
    if len(set(u.higher_timeframes)) != len(u.higher_timeframes):
        raise ValueError("duplicate higher_timeframes")
    if set(u.instrument_ids) != set(u.symbols):
        raise ValueError("universe.instrument_ids keys must match universe.symbols")
    for s in u.symbols:
        if u.instrument_ids[s] != f"{s}-LINEAR.BYBIT":
            raise ValueError(f"instrument id for {s} must be {s}-LINEAR.BYBIT")
    if cfg.costs.maker_fee_rate < 0 or cfg.costs.taker_fee_rate < 0 or cfg.costs.taker_slippage_bps < 0:
        raise ValueError("costs must be non-negative")
    if cfg.costs.funding_interval_hours <= 0:
        raise ValueError("costs.funding_interval_hours must be > 0")
    st = cfg.strategy
    if st.baseline_id not in ("v4_1_frozen", "v4_log_run", "custom"):
        raise ValueError(f"unknown strategy.baseline_id: {st.baseline_id!r}")
    # u_max / c_max are deliberately NOT checked against baseline_id: they are
    # non-frozen, ML/research-tunable gate parameters.
    if not (0.0 < st.u_max <= 1.0):
        raise ValueError("strategy.u_max must be in (0,1]")
    if not (0.0 < st.c_max <= 1.0):
        raise ValueError("strategy.c_max must be in (0,1]")
    if st.baseline_id in ("v4_1_frozen", "v4_log_run"):
        frozen_geo = {
            "ema_fast": 20, "ema_slow": 50, "ema_trend": 96,
            "atr_fast": 14, "atr_slow": 50, "vol_sma": 20,
            "pullback_mult": 0.50, "entry_offset_atr": 0.20,
            "sl_atr_mult": 1.5, "sl_floor_pct": 0.005,
            "tp1_r": 1.5, "tp2_r": 2.0, "tp1_fraction": 0.30,
            "tp1_fallback": True, "max_pending_bars": 3,
            "max_belief_min": 0.50,
        }
        for k, want in frozen_geo.items():
            got = getattr(st, k)
            if isinstance(want, bool):
                ok = bool(got) is want
            elif isinstance(want, int):
                ok = int(got) == want
            else:
                ok = abs(float(got) - float(want)) <= 1e-9
            if not ok:
                raise ValueError(f"baseline_id={st.baseline_id} requires {k}={want}, got {got}")
    if not isinstance(st.min_score, Mapping):
        raise ValueError("strategy.min_score must be a mapping symbol -> score")
    bad = set(st.min_score) - set(u.symbols)
    if bad:
        raise ValueError(f"strategy.min_score has unknown symbols: {sorted(bad)}")
    if st.baseline_id in ("v4_1_frozen", "v4_log_run") and set(st.min_score) != set(u.symbols):
        raise ValueError(f"strategy.min_score must cover all symbols {u.symbols}")
    for s in u.symbols:
        sc = float(st.min_score.get(s, 60.0))
        if not (0.0 < sc <= 100.0):
            raise ValueError(f"min_score[{s}] out of range (0,100]: {sc}")
    if not (0.0 < st.tp1_fraction <= 1.0):
        raise ValueError("strategy.tp1_fraction must be in (0,1]")
    gt = cfg.gate_tuning
    if gt.enabled:
        if gt.selection_split not in ("train", "validation"):
            raise ValueError("gate_tuning.selection_split must be train or validation")
        if not gt.u_max_grid or not gt.c_max_grid:
            raise ValueError("gate_tuning grids must be non-empty when enabled")
        if any(not (0.0 < float(v) <= 1.0) for v in gt.u_max_grid):
            raise ValueError("gate_tuning.u_max_grid values must be in (0,1]")
        if any(not (0.0 < float(v) <= 1.0) for v in gt.c_max_grid):
            raise ValueError("gate_tuning.c_max_grid values must be in (0,1]")
        if int(gt.min_trades) < 1:
            raise ValueError("gate_tuning.min_trades must be >= 1")
        if gt.objective not in ("net_lcb", "net_expectancy"):
            raise ValueError("gate_tuning.objective must be net_lcb or net_expectancy")
        if float(gt.lcb_z) < 0.0:
            raise ValueError("gate_tuning.lcb_z must be >= 0")
    sv = cfg.selection_validation
    if sv.enabled:
        if int(sv.exclude_recent_days) < 0:
            raise ValueError("selection_validation.exclude_recent_days must be >= 0")
        for i in (1, 2, 3):
            s_days = int(getattr(sv, f"window{i}_start_days"))
            e_days = int(getattr(sv, f"window{i}_end_days"))
            w = float(getattr(sv, f"window{i}_weight"))
            if s_days <= e_days:
                raise ValueError(f"selection_validation.window{i} start_days must be > end_days")
            if e_days < int(sv.exclude_recent_days):
                raise ValueError(
                    f"selection_validation.window{i}.end_days must be >= exclude_recent_days "
                    "(no recent-window leakage)"
                )
            if w < 0.0:
                raise ValueError(f"selection_validation.window{i}_weight must be >= 0")
        if not (1 <= int(sv.is_end_day) <= 28):
            raise ValueError("selection_validation.is_end_day must be in [1,28]")
        if int(sv.pbo_blocks) < 2 or int(sv.pbo_blocks) % 2 != 0:
            raise ValueError("selection_validation.pbo_blocks must be an even integer >= 2")
        if int(sv.pbo_max_combinations) < 1:
            raise ValueError("selection_validation.pbo_max_combinations must be >= 1")
        if int(sv.seed) < 0:
            raise ValueError("selection_validation.seed must be >= 0")
    if st.tp1_r <= 0 or st.tp2_r <= st.tp1_r:
        raise ValueError("require 0 < tp1_r < tp2_r")
    if st.sl_atr_mult <= 0 or st.sl_floor_pct <= 0 or st.entry_offset_atr < 0:
        raise ValueError("invalid SL/entry geometry")
    if st.max_pending_bars < 1:
        raise ValueError("strategy.max_pending_bars must be >= 1")
    for name in ("ema_fast", "ema_slow", "ema_trend", "atr_fast", "atr_slow", "vol_sma"):
        if int(getattr(st, name)) < 1:
            raise ValueError(f"strategy.{name} must be >= 1")
    wf = cfg.walkforward
    from .evaluation.walkforward import parse_date_ms  # local import to avoid cycle
    if parse_date_ms(wf.end) <= parse_date_ms(wf.start):
        raise ValueError("walkforward.end must be after walkforward.start")
    for name in ("train_months", "val_months", "test_months", "step_months"):
        if int(getattr(wf, name)) <= 0:
            raise ValueError(f"walkforward.{name} must be > 0")
    if int(wf.step_months) != int(wf.test_months):
        raise ValueError("walkforward.step_months must equal test_months (contiguous OOS test span)")
    for name in ("purge_bars", "embargo_bars", "max_folds", "label_max_hold_bars"):
        if int(getattr(wf, name)) < 0:
            raise ValueError(f"walkforward.{name} must be >= 0")
    if not cfg.model.threshold_grid or any(not (0.0 < float(t) < 1.0) for t in cfg.model.threshold_grid):
        raise ValueError("model.threshold_grid values must be in (0,1)")
    if cfg.model.target not in ("win", "net_r"):
        raise ValueError("model.target must be win or net_r")
    if cfg.model.target == "net_r" and cfg.model.regression_objective not in ("huber", "regression"):
        raise ValueError("model.regression_objective must be huber or regression")
    if cfg.model.min_val_trades < 1:
        raise ValueError("model.min_val_trades must be >= 1")
    if cfg.model.val_lcb_z < 0.0:
        raise ValueError("model.val_lcb_z must be >= 0")
    if cfg.model.min_val_lcb is not None and not (-1e9 < float(cfg.model.min_val_lcb) < 1e9):
        raise ValueError("model.min_val_lcb must be finite")
    if cfg.model.n_estimators < 1 or cfg.model.num_leaves < 2:
        raise ValueError("invalid model params")
    r = cfg.risk
    if not (0.0 < r.risk_pct <= 1.0) or not (0.0 < r.pool_margin <= 1.0) or r.leverage < 1.0:
        raise ValueError("invalid risk sizing params")
    if not (1 <= r.max_concurrent_positions <= len(u.symbols)):
        raise ValueError("risk.max_concurrent_positions out of range")
    if r.max_loss_streak < 1 or r.cooldown_bars < 0 or r.initial_equity <= 0:
        raise ValueError("invalid risk protection params")
    if not (0.0 < r.daily_loss_limit_pct <= 1.0) or not (0.0 < r.kill_switch_drawdown_pct < 1.0):
        raise ValueError("invalid daily/kill-switch risk limits")
    g = cfg.gates
    if g.min_oos_trades < 0 or g.min_profit_factor <= 0 or not (0.0 < g.max_drawdown_pct <= 1.0):
        raise ValueError("invalid gate thresholds")
    if not (0.0 <= g.min_positive_fold_ratio <= 1.0):
        raise ValueError("invalid min_positive_fold_ratio")
    if g.min_month_cluster_lcb < 0 or g.min_bootstrap_lcb < 0:
        raise ValueError("bootstrap gate thresholds must be >= 0")


def default_config() -> E2EConfig:
    """Default config with optional env overrides for the data lake roots."""
    data = DataConfig(
        root=os.environ.get("BYBIT_DATA_ROOT", DEFAULT_DATA_ROOT),
        funding_root=os.environ.get("BYBIT_FUNDING_ROOT", DEFAULT_FUNDING_ROOT),
    )
    return E2EConfig(data=data)


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, Mapping) and isinstance(out.get(k), Mapping):
            out[k] = _deep_merge(dict(out[k]), dict(v))
        else:
            out[k] = v
    return out


def load_config(path: str | Path | None = None) -> E2EConfig:
    """Load YAML config merged over defaults.  ``None`` -> ``default_config()``."""
    if path is None:
        return default_config()
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"config not found: {p}")
    import yaml  # local import: pyyaml is installed in the research env

    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"config file must contain a mapping: {p}")
    merged = _deep_merge(default_config().to_dict(), dict(raw))
    cfg = E2EConfig.from_dict(merged)
    # Env roots override file roots only when explicitly set.  This lets a
    # frozen archive / Kaggle dataset relocate all inputs without changing the
    # canonical config hash (data roots are excluded from config_hash).
    env_root_keys = (
        "BYBIT_DATA_ROOT", "BYBIT_FUNDING_ROOT",
        "BYBIT_EXECUTION_ROOT", "BYBIT_MARK_ROOT",
    )
    if any(k in os.environ for k in env_root_keys):
        cfg = replace(
            cfg,
            data=replace(
                cfg.data,
                root=os.environ.get("BYBIT_DATA_ROOT", cfg.data.root),
                funding_root=os.environ.get("BYBIT_FUNDING_ROOT", cfg.data.funding_root),
                execution_root=os.environ.get("BYBIT_EXECUTION_ROOT", cfg.data.execution_root),
                mark_root=os.environ.get("BYBIT_MARK_ROOT", cfg.data.mark_root),
            ),
        )
    validate_config(cfg)
    return cfg


def config_to_dict(cfg: E2EConfig) -> dict:
    return cfg.to_dict()


def config_hash(cfg: E2EConfig) -> str:
    """Canonical config hash independent of machine-specific data roots.

    Data roots are location details recorded separately in ``data_audit.json``
    (with file hashes/row counts), so moving the lake does not alter the hash.
    """
    d = cfg.to_dict()
    d["data"]["root"] = "<bybit_perpetuals>"
    d["data"]["funding_root"] = "<funding_rate_bybit>"
    d["data"]["execution_root"] = "<bybit_1m>"
    d["data"]["mark_root"] = "<bybit_mark>"
    blob = json.dumps(d, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
