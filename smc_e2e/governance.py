"""Thin client for the independent protected Gatekeeper.

The authority lives at ``/opt/smc-governance`` (root-owned, immutable:
``policy/v1/*.json`` + ``LOCK.json`` + standalone ``gatekeeper.py``; append-only
``state/audit.jsonl``).  This module never edits policy and never bypasses the
Gatekeeper: it invokes the root-owned script as a subprocess and fails closed
on any error.

Used by :mod:`smc_e2e.pipeline.e2e` for preflight ExperimentSpec validation,
post-run verification, and research holdout cutoff enforcement.
"""
from __future__ import annotations

import json
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from .config import E2EConfig, config_hash
from .evaluation.walkforward import generate_folds, parse_date_ms

__all__ = [
    "GOVERNANCE_ROOT",
    "GATEKEEPER",
    "GovernanceViolation",
    "policy_info",
    "research_cutoff_ms",
    "assert_research_window",
    "build_experiment_spec",
    "verify_spec",
    "verify_run",
    "write_experiment_spec",
]

GOVERNANCE_ROOT = Path("/opt/smc-governance")
GATEKEEPER = GOVERNANCE_ROOT / "gatekeeper.py"
SCHEMA_SPEC = "smc_e2e.experiment_spec.v1"


class GovernanceViolation(RuntimeError):
    """Fail-closed governance failure."""

    def __init__(self, message: str, verdict: dict[str, Any] | None = None):
        super().__init__(message)
        self.verdict = verdict or {}


def _run_gatekeeper(args: list[str], out: Path | None = None, timeout: int = 60) -> tuple[dict[str, Any], int]:
    if not GATEKEEPER.exists():
        raise GovernanceViolation(f"protected gatekeeper missing: {GATEKEEPER}")
    cmd = [str(GATEKEEPER), *args]
    if out is not None:
        cmd += ["--out", str(out)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    verdict: dict[str, Any] | None = None
    if out is not None and out.exists():
        try:
            verdict = json.loads(out.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            verdict = None
    if verdict is None:
        try:
            verdict = json.loads(proc.stdout)
        except Exception:  # noqa: BLE001
            raise GovernanceViolation(
                f"gatekeeper returned unparsable output (exit {proc.returncode}): {proc.stderr[-500:]}"
            )
    return verdict, int(proc.returncode)


@lru_cache(maxsize=1)
def policy_info() -> dict[str, Any]:
    verdict, rc = _run_gatekeeper(["info"])
    if rc != 0 or verdict.get("schema") != "smc.governance.info.v1":
        raise GovernanceViolation(f"cannot read protected policy: {verdict}", verdict)
    return verdict


def research_cutoff_ms() -> int:
    """Epoch ms of ``holdout.start`` from the protected policy."""
    info = policy_info()
    start = _parse_ts(info["holdout"]["start"])
    if start is None:
        raise GovernanceViolation("holdout.start missing in protected policy")
    return int(start)


def assert_research_window(start_ms: int, end_ms: int) -> None:
    """Refuse any research window that reaches into the sealed holdout."""
    cutoff = research_cutoff_ms()
    if int(end_ms) > cutoff or int(start_ms) >= cutoff:
        raise GovernanceViolation(
            f"research window [{start_ms}, {end_ms}) overlaps sealed holdout starting at {cutoff} ms"
        )


def _parse_ts(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    from datetime import datetime, timezone

    dt = datetime.fromisoformat(iso)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _iso(ms: int | None) -> str | None:
    if ms is None:
        return None
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(ms) / 1000.0, tz=timezone.utc).isoformat()


def build_experiment_spec(cfg: E2EConfig, out_dir: str | Path | None = None) -> dict[str, Any]:
    """Build a research-mode ExperimentSpec from the config (no holdout access)."""
    info = policy_info()
    chash = config_hash(cfg)
    folds = generate_folds(cfg.walkforward)
    test_start = folds[0].test_start_ms if folds else parse_date_ms(cfg.walkforward.start)
    test_end = folds[-1].test_end_ms if folds else parse_date_ms(cfg.walkforward.end)
    gt = cfg.gate_tuning
    trial_count = len(folds) * (
        (len(gt.u_max_grid) * len(gt.c_max_grid) if gt.enabled else 1)
        + len(cfg.model.threshold_grid)
    )
    spec: dict[str, Any] = {
        "schema": SCHEMA_SPEC,
        "experiment_id": f"{cfg.name}:{chash[:16]}",
        "hypothesis": (
            "Deterministic SMC v4/V5 exit E2E on Bybit BTC/ETH/BNB 15m with "
            "non-frozen per-fold u_max/c_max gate; research window only."
        ),
        "mode": "research",
        "config_hash": chash,
        "universe": cfg.universe.to_dict(),
        "timeframe": cfg.universe.timeframe,
        "data_start": _iso(parse_date_ms(cfg.walkforward.start)),
        "data_end": _iso(parse_date_ms(cfg.walkforward.end)),
        "test_start": _iso(test_start),
        "test_end": _iso(test_end),
        "holdout_used": False,
        "protected_policy_version": info["policy_version"],
        "protected_policy_hash": info["policy_hash"],
        "costs": cfg.costs.to_dict(),
        "risk": cfg.risk.to_dict(),
        "gates": cfg.gates.to_dict(),
        "gate_tuning": gt.to_dict(),
        "strategy_overrides": {"u_max": cfg.strategy.u_max, "c_max": cfg.strategy.c_max},
        "model": cfg.model.to_dict(),
        "trial_count": int(trial_count),
        "artifacts": {"run_dir": str(out_dir) if out_dir is not None else None},
    }
    return spec


def write_experiment_spec(cfg: E2EConfig, out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    p = out / "experiment_spec.json"
    p.write_text(json.dumps(build_experiment_spec(cfg, out), indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                 encoding="utf-8")
    return p


def verify_spec(spec_path: str | Path) -> dict[str, Any]:
    verdict, rc = _run_gatekeeper(["verify-spec", "--spec", str(spec_path)])
    if rc != 0 or not verdict.get("pass"):
        raise GovernanceViolation(
            f"gatekeeper rejected ExperimentSpec {spec_path}: {verdict.get('failed_checks')}", verdict
        )
    return verdict


def verify_run(run_dir: str | Path, spec_path: str | Path | None = None,
               mode: str = "research", out: str | Path | None = None) -> dict[str, Any]:
    args = ["verify-run", "--run-dir", str(run_dir), "--mode", mode]
    if spec_path is not None:
        args += ["--spec", str(spec_path)]
    out_p = Path(out) if out is not None else Path(run_dir) / "governance_verdict.json"
    verdict, rc = _run_gatekeeper(args, out=out_p)
    if rc != 0 or not verdict.get("pass"):
        raise GovernanceViolation(
            f"gatekeeper rejected run {run_dir}: {verdict.get('failed_checks')}", verdict
        )
    return verdict
