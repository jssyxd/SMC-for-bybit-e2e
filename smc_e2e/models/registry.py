"""Immutable artifact registry (sha256 manifests; manual activation only)."""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "sha256_file",
    "write_manifest",
    "verify_directory",
    "ImmutableRegistry",
]


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_manifest(directory: str | Path, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write ``manifest.json`` describing all files in ``directory`` (except itself)."""
    d = Path(directory)
    files: dict[str, dict[str, Any]] = {}
    for p in sorted(d.rglob("*")):
        if p.is_dir() or p.name == "manifest.json":
            continue
        rel = str(p.relative_to(d))
        files[rel] = {"sha256": sha256_file(p), "size": int(p.stat().st_size)}
    manifest = {
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "files": files,
        "metadata": dict(metadata or {}),
    }
    (d / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
    return manifest


def verify_directory(directory: str | Path) -> bool:
    d = Path(directory)
    mp = d / "manifest.json"
    if not mp.exists():
        return False
    try:
        manifest = json.loads(mp.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        return False
    for rel, info in files.items():
        p = d / rel
        if not p.exists() or not p.is_file():
            return False
        if int(p.stat().st_size) != int(info.get("size", -1)):
            return False
        if sha256_file(p) != info.get("sha256"):
            return False
    return True


class ImmutableRegistry:
    """Publish-only version directories; activation is always explicit."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _safe_version(version_id: str) -> str:
        v = str(version_id).strip()
        if not v or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for ch in v):
            raise ValueError(f"invalid version id: {version_id!r}")
        return v

    def version_dir(self, version_id: str) -> Path:
        return self.root / self._safe_version(version_id)

    def publish(
        self,
        version_id: str,
        files: Mapping[str, str | Path],
        metadata: dict[str, Any] | None = None,
    ) -> Path:
        vid = self._safe_version(version_id)
        dest = self.root / vid
        if dest.exists():
            raise FileExistsError(f"version already exists (immutable): {dest}")
        dest.mkdir(parents=True)
        for name, src in files.items():
            src_p = Path(src)
            if not src_p.exists():
                raise FileNotFoundError(f"artifact missing: {src_p}")
            dst_p = dest / Path(name).name
            if src_p.resolve() != dst_p.resolve():
                shutil.copy2(src_p, dst_p)
        write_manifest(dest, metadata)
        return dest

    def verify(self, version_id: str | Path) -> bool:
        p = Path(version_id)
        if not p.is_absolute() and (self.root / str(version_id)).exists():
            p = self.version_dir(str(version_id))
        return verify_directory(p)

    def list_versions(self) -> list[str]:
        if not self.root.exists():
            return []
        out = []
        for d in sorted(self.root.iterdir()):
            if d.is_dir() and (d / "manifest.json").exists():
                out.append(d.name)
        return out

    def activate(self, version_id: str) -> None:
        if not self.verify(version_id):
            raise ValueError(f"refusing to activate unverifiable version: {version_id}")
        self.version_dir(version_id)  # validates id
        (self.root / "ACTIVE.json").write_text(
            json.dumps({"version": str(version_id), "activated_utc": datetime.now(timezone.utc).isoformat()},
                       indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def active(self) -> str | None:
        p = self.root / "ACTIVE.json"
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("version")
        except Exception:  # noqa: BLE001
            return None

    def rollback(self, version_id: str) -> None:
        self.activate(version_id)
