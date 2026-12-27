"""LightGBM meta-label model for gating SMC v4 candidate entries.

The model is trained only on filled, valid, matured SMC candidates.  The
label is ``win = (net_r > 0)`` after fees and funding; the fitted probability
``P(win | x)`` is thresholded.  The threshold is selected on the causal
validation fold only (never on test/OOS).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from ..config import ModelConfig

__all__ = [
    "MetaLabelBundle",
    "choose_threshold",
    "choose_regression_threshold",
    "train_meta_label",
    "predict_proba",
    "save_bundle",
    "load_bundle",
]


@dataclass
class MetaLabelBundle:
    feature_names: tuple[str, ...]
    booster: Any | None
    threshold: float
    const_prob: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def _matrix(df: pd.DataFrame, feature_names: tuple[str, ...] | list[str]) -> np.ndarray:
    missing = [c for c in feature_names if c not in df.columns]
    if missing:
        raise ValueError(f"missing feature columns: {missing}")
    x = df[list(feature_names)].to_numpy(dtype=np.float32, copy=True)
    x[~np.isfinite(x)] = 0.0
    return x


def predict_proba(bundle: MetaLabelBundle, df: pd.DataFrame) -> np.ndarray:
    if df is None or len(df) == 0:
        return np.zeros(0, dtype=float)
    if bundle.booster is None:
        return np.full(len(df), float(bundle.const_prob if bundle.const_prob is not None else 0.5), dtype=float)
    x = _matrix(df, bundle.feature_names)
    p = bundle.booster.predict(x)
    return np.asarray(p, dtype=float)


def choose_threshold(
    probs: np.ndarray,
    val_df: pd.DataFrame,
    model_cfg: ModelConfig,
) -> dict[str, Any]:
    """Choose a probability threshold on validation rows only.

    Objective: ``threshold_metric`` (default ``net_expectancy`` = mean ``net_r``
    of selected trades) subject to at least ``min_val_trades`` selected rows.
    Ties break toward the higher threshold (fewer, more confident trades).
    """
    grid = [float(t) for t in model_cfg.threshold_grid]
    if not grid:
        grid = [0.5]
    n = len(val_df)
    if n == 0:
        return {
            "threshold": float(min(grid)),
            "val_trades": 0,
            "val_win_rate": 0.0,
            "val_net_expectancy": 0.0,
            "val_net_r_sum": 0.0,
            "val_sufficient": False,
            "metric": model_cfg.threshold_metric,
        }
    net_r = val_df["net_r"].to_numpy(dtype=float)
    win = val_df["win"].to_numpy(dtype=float)
    best: dict[str, Any] | None = None
    best_key: tuple[float, float] | None = None
    diag: list[dict[str, Any]] = []
    for th in grid:
        sel = probs >= th
        k = int(sel.sum())
        if k <= 0:
            diag.append({"threshold": th, "trades": 0, "net_expectancy": 0.0, "win_rate": 0.0})
            continue
        ev = float(net_r[sel].mean())
        tot = float(net_r[sel].sum())
        wr = float(win[sel].mean())
        diag.append({"threshold": th, "trades": k, "net_expectancy": ev, "net_r_sum": tot, "win_rate": wr})
        if k < int(model_cfg.min_val_trades):
            continue
        if model_cfg.threshold_metric == "net_pnl":
            metric = tot
        elif model_cfg.threshold_metric == "win_rate":
            metric = wr
        else:
            metric = ev
        key = (metric, th)
        if best_key is None or key > best_key:
            best_key = key
            best = {
                "threshold": th,
                "val_trades": k,
                "val_win_rate": wr,
                "val_net_expectancy": ev,
                "val_net_r_sum": tot,
                "val_sufficient": True,
                "metric": model_cfg.threshold_metric,
            }
    if best is None:
        th = float(min(grid))
        sel = probs >= th
        k = int(sel.sum())
        best = {
            "threshold": th,
            "val_trades": k,
            "val_win_rate": float(win[sel].mean()) if k else 0.0,
            "val_net_expectancy": float(net_r[sel].mean()) if k else 0.0,
            "val_net_r_sum": float(net_r[sel].sum()) if k else 0.0,
            "val_sufficient": False,
            "metric": model_cfg.threshold_metric,
        }
    best["grid_diagnostics"] = diag
    return best


def choose_regression_threshold(
    scores: np.ndarray,
    val_df: pd.DataFrame,
    model_cfg: ModelConfig,
) -> dict[str, Any]:
    """Choose a predicted-net-R cutoff on validation rows only.

    Mirrors ``choose_threshold`` for the continuous net-R regression arm: scan
    a deterministic validation-score quantile grid, and pick the cutoff that
    maximises validation mean net_r subject to ``min_val_trades``.  Ties break
    toward the higher cutoff.

    When ``min_val_lcb`` is configured, candidates must additionally satisfy
    ``mean - val_lcb_z * SE >= min_val_lcb`` on validation rows (standard error
    across selected validation net_r, ddof=1).  If no cutoff passes, the call
    fails closed (``val_sufficient=False``) so the test fold takes no trades
    rather than trading a negative/noisy validation edge.
    """
    n = len(val_df)
    if n == 0 or len(scores) == 0:
        return {
            "threshold": 0.0,
            "val_trades": 0,
            "val_win_rate": 0.0,
            "val_net_expectancy": 0.0,
            "val_net_r_sum": 0.0,
            "val_lcb": 0.0,
            "val_sufficient": False,
            "metric": "net_expectancy",
        }
    net_r = val_df["net_r"].to_numpy(dtype=float)
    win = val_df["win"].to_numpy(dtype=float)
    min_lcb = getattr(model_cfg, "min_val_lcb", None)
    lcb_z = float(getattr(model_cfg, "val_lcb_z", 1.96))
    best: dict[str, Any] | None = None
    best_key: tuple[float, float] | None = None
    diag: list[dict[str, Any]] = []
    quantiles = np.linspace(0.5, 0.995, 100)
    for q in quantiles:
        th = float(np.quantile(scores, float(q)))
        sel = scores >= th
        k = int(sel.sum())
        if k <= 0:
            continue
        ev = float(net_r[sel].mean())
        tot = float(net_r[sel].sum())
        wr = float(win[sel].mean())
        se = float(net_r[sel].std(ddof=1)) / np.sqrt(k) if k > 1 else 0.0
        lcb = ev - lcb_z * se
        diag.append({"quantile": float(q), "threshold": th, "trades": k, "net_expectancy": ev,
                     "net_r_sum": tot, "win_rate": wr, "net_lcb": lcb})
        if k < int(model_cfg.min_val_trades):
            continue
        if min_lcb is not None and lcb < float(min_lcb):
            continue
        key = (ev, th)
        if best_key is None or key > best_key:
            best_key = key
            best = {
                "threshold": th,
                "val_trades": k,
                "val_win_rate": wr,
                "val_net_expectancy": ev,
                "val_net_r_sum": tot,
                "val_lcb": lcb,
                "val_sufficient": True,
                "metric": "net_expectancy",
            }
    if best is None:
        th = float(np.quantile(scores, 0.5))
        sel = scores >= th
        k = int(sel.sum())
        se = float(net_r[sel].std(ddof=1)) / np.sqrt(k) if k > 1 else 0.0
        best = {
            "threshold": th,
            "val_trades": k,
            "val_win_rate": float(win[sel].mean()) if k else 0.0,
            "val_net_expectancy": float(net_r[sel].mean()) if k else 0.0,
            "val_net_r_sum": float(net_r[sel].sum()) if k else 0.0,
            "val_lcb": (float(net_r[sel].mean()) - lcb_z * se) if k else 0.0,
            "val_sufficient": False,
            "metric": "net_expectancy",
        }
    best["grid_diagnostics"] = diag
    return best


def train_meta_label(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    feature_names: list[str] | tuple[str, ...],
    model_cfg: ModelConfig,
    seed: int | None = None,
) -> tuple[MetaLabelBundle, dict[str, Any]]:
    """Fit the LightGBM meta-label model and pick its threshold on ``val_df``.

    ``target=win`` trains the binary win classifier; ``target=net_r`` trains a
    continuous net-R regression (Huber by default) and selects a predicted-net-R
    cutoff on validation only.  Test rows never participate in fitting or
    threshold selection.
    """
    import lightgbm as lgb

    fnames = tuple(feature_names)
    seed = int(model_cfg.seed if seed is None else seed)
    if train_df is None or len(train_df) == 0:
        raise ValueError("train_df is empty")
    x_train = _matrix(train_df, fnames)
    n_train = int(len(train_df))
    target = str(getattr(model_cfg, "target", "win"))
    regression = target == "net_r"
    if regression:
        y = train_df["net_r"].to_numpy(dtype=float)
        if not np.isfinite(y).all():
            finite = np.isfinite(y)
            x_train = x_train[finite]
            y = y[finite]
            n_train = int(len(y))
        classes = np.array([], dtype=int)
        params = {
            "objective": "huber" if str(getattr(model_cfg, "regression_objective", "huber")) == "huber" else "regression",
            "metric": "l2",
            "alpha": float(getattr(model_cfg, "huber_alpha", 0.5)),
            "num_leaves": int(model_cfg.num_leaves),
            "max_depth": int(model_cfg.max_depth),
            "learning_rate": float(model_cfg.learning_rate),
            "min_child_samples": int(model_cfg.min_child_samples),
            "subsample": float(model_cfg.subsample),
            "bagging_fraction": float(model_cfg.subsample),
            "bagging_freq": 1,
            "colsample_bytree": float(model_cfg.colsample_bytree),
            "feature_fraction": float(model_cfg.colsample_bytree),
            "lambda_l2": float(model_cfg.reg_lambda),
            "seed": seed,
            "bagging_seed": seed,
            "feature_fraction_seed": seed,
            "data_random_seed": seed,
            "num_threads": int(model_cfg.num_threads),
            "deterministic": True,
            "force_row_wise": True,
            "verbosity": -1,
        }
        dtrain = lgb.Dataset(x_train, label=y, feature_name=list(fnames), free_raw_data=False)
        booster = lgb.train(params, dtrain, num_boost_round=max(1, int(model_cfg.n_estimators)))
        const_prob = None
        meta = {
            "n_train": n_train,
            "target": target,
            "objective": params["objective"],
            "huber_alpha": float(params["alpha"]),
            "seed": seed,
        }
    else:
        y = train_df["win"].to_numpy(dtype=int)
        classes = np.unique(y)
        if len(classes) < 2:
            p = float(y.mean())
            booster = None
            const_prob = p
            meta = {"n_train": n_train, "classes": [int(c) for c in classes], "const_prob": p, "seed": seed}
        else:
            params = {
                "objective": "binary",
                "metric": "binary_logloss",
                "num_leaves": int(model_cfg.num_leaves),
                "max_depth": int(model_cfg.max_depth),
                "learning_rate": float(model_cfg.learning_rate),
                "min_child_samples": int(model_cfg.min_child_samples),
                "subsample": float(model_cfg.subsample),
                "bagging_fraction": float(model_cfg.subsample),
                "bagging_freq": 1,
                "colsample_bytree": float(model_cfg.colsample_bytree),
                "feature_fraction": float(model_cfg.colsample_bytree),
                "lambda_l2": float(model_cfg.reg_lambda),
                "seed": seed,
                "bagging_seed": seed,
                "feature_fraction_seed": seed,
                "data_random_seed": seed,
                "num_threads": int(model_cfg.num_threads),
                "deterministic": True,
                "force_row_wise": True,
                "verbosity": -1,
            }
            dtrain = lgb.Dataset(x_train, label=y, feature_name=list(fnames), free_raw_data=False)
            booster = lgb.train(params, dtrain, num_boost_round=max(1, int(model_cfg.n_estimators)))
            const_prob = None
            meta = {"n_train": n_train, "classes": [int(c) for c in classes], "seed": seed, "target": target}
    bundle = MetaLabelBundle(
        feature_names=fnames,
        booster=booster,
        threshold=0.5,
        const_prob=const_prob,
        metadata=meta,
    )
    val_clean = val_df if val_df is not None else pd.DataFrame(columns=list(fnames) + ["win", "net_r"])
    if len(val_clean):
        mask = np.ones(len(val_clean), dtype=bool)
        for col in ("filled", "valid"):
            if col in val_clean.columns:
                mask &= val_clean[col].astype(bool).to_numpy()
        val_clean = val_clean.loc[mask].reset_index(drop=True)
    scores = predict_proba(bundle, val_clean) if len(val_clean) else np.zeros(0, dtype=float)
    val_info = (
        choose_regression_threshold(scores, val_clean, model_cfg)
        if regression
        else choose_threshold(scores, val_clean, model_cfg)
    )
    bundle.threshold = float(val_info["threshold"])
    bundle.metadata.update({
        "threshold": bundle.threshold,
        "n_val": int(len(val_clean)),
        "val_trades": int(val_info.get("val_trades", 0)),
        "val_net_expectancy": float(val_info.get("val_net_expectancy", 0.0)),
        "val_win_rate": float(val_info.get("val_win_rate", 0.0)),
        "threshold_metric": val_info.get("metric", model_cfg.threshold_metric),
        "target": target,
        "feature_names": list(fnames),
    })
    return bundle, val_info


def save_bundle(bundle: MetaLabelBundle, out_dir: str | Path) -> Path:
    d = Path(out_dir)
    d.mkdir(parents=True, exist_ok=True)
    has_booster = bundle.booster is not None
    if has_booster:
        bundle.booster.save_model(str(d / "model.txt"))
    meta = {
        "feature_names": list(bundle.feature_names),
        "threshold": float(bundle.threshold),
        "const_prob": bundle.const_prob,
        "has_booster": bool(has_booster),
        "metadata": dict(bundle.metadata),
    }
    (d / "metadata.json").write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
    return d


def load_bundle(in_dir: str | Path) -> MetaLabelBundle:
    d = Path(in_dir)
    meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
    booster = None
    if meta.get("has_booster"):
        import lightgbm as lgb

        booster = lgb.Booster(model_file=str(d / "model.txt"))
    return MetaLabelBundle(
        feature_names=tuple(meta["feature_names"]),
        booster=booster,
        threshold=float(meta["threshold"]),
        const_prob=meta.get("const_prob"),
        metadata=dict(meta.get("metadata", {})),
    )
