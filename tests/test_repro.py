"""Unit tests for the reproducibility archive helpers (no network)."""
from __future__ import annotations

import hashlib
import json

from smc_e2e.repro import (
    HOLDOUT_START_MS,
    build_bundle,
    sha256_file,
    verify_manifest,
    write_walkforward_notebook,
)


def _manifest(root):
    lines = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.name != "MANIFEST.sha256":
            lines.append(f"{sha256_file(p)}  {p.relative_to(root).as_posix()}")
    (root / "MANIFEST.sha256").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_verify_manifest_detects_tampering(tmp_path):
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta", encoding="utf-8")
    _manifest(tmp_path)
    res = verify_manifest(tmp_path)
    assert res["ok"] is True
    assert res["files_checked"] == 2
    (tmp_path / "a.txt").write_text("alpha-tampered", encoding="utf-8")
    res2 = verify_manifest(tmp_path)
    assert res2["ok"] is False
    assert res2["mismatched"][0]["path"] == "a.txt"


def test_write_walkforward_notebook_compiles(tmp_path):
    nb_path = write_walkforward_notebook(tmp_path / "nb.ipynb")
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    assert len(code_cells) >= 8
    for c in code_cells:
        compile("".join(c["source"]), "notebook-cell", "exec")
    text = nb_path.read_text(encoding="utf-8")
    assert "MANIFEST.sha256" in text
    assert "bybit_1m_monthly_v1_frozen" in text
    assert "validate_bundle" in text


def test_holdout_constant_is_2026_december_cutoff():
    # 2026-12-25T00:00:00Z UTC epoch ms
    assert HOLDOUT_START_MS == 1798156800000


def test_build_bundle_minimal_tree(tmp_path):
    repo = tmp_path / "repo"
    (repo / "smc_e2e").mkdir(parents=True)
    (repo / "smc_e2e" / "dummy.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# dummy\n", encoding="utf-8")
    (repo / "configs").mkdir()
    (repo / "configs" / "c.yaml").write_text("name: x\n", encoding="utf-8")
    run = repo / "reports" / "e2e" / "run_a"
    run.mkdir(parents=True)
    (run / "summary.json").write_text(json.dumps({"overall_verdict": "REJECT"}), encoding="utf-8")
    (repo / "reports" / "e2e" / "run_b").mkdir(parents=True)
    bundle = tmp_path / "bundle"
    out = build_bundle(bundle, repo=repo, run_name="run_a", compare_name="run_b",
                       include_raw_production_zips=False)
    assert out["manifest_files"] >= 3
    assert (bundle / "dataset-metadata.json").exists()
    assert (bundle / "repro" / "walkforward_notebook.ipynb").exists()
    assert (bundle / "repro" / "reproduce.sh").exists()
    assert verify_manifest(bundle)["ok"] is True
