"""Build a clean, versioned delivery ZIP without local state or secrets."""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXCLUDED_DIRS = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", "data", "build", "node_modules"}
EXCLUDED_NAMES = {".env", ".DS_Store"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo", ".db", ".sqlite", ".sqlite3", ".log"}


def included(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if any(part in EXCLUDED_DIRS for part in relative.parts):
        return False
    if path.name in EXCLUDED_NAMES:
        return False
    return path.suffix.lower() not in EXCLUDED_SUFFIXES


def build(version: str) -> tuple[Path, str, int]:
    build_dir = ROOT / "build"
    build_dir.mkdir(exist_ok=True)
    archive = build_dir / f"feishu-teamx-bridge-v{version}.zip"
    manifest_path = build_dir / f"feishu-teamx-bridge-v{version}.manifest.json"
    files = sorted(path for path in ROOT.rglob("*") if path.is_file() and included(path))
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            zf.write(path, Path(f"feishu-teamx-bridge-v{version}") / path.relative_to(ROOT))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "artifact": archive.name,
        "version": version,
        "sha256": digest,
        "file_count": len(files),
        "files": [str(path.relative_to(ROOT)).replace("\\", "/") for path in files],
        "excluded": ["data/", ".venv/", ".git/", ".env", "*.db", "__pycache__/", "build/"],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return archive, digest, len(files)


def main() -> None:
    parser = argparse.ArgumentParser(description="构建干净的飞书—TeamX 交付 ZIP")
    parser.add_argument("--version", required=True, help="例如 0.2.0")
    args = parser.parse_args()
    archive, digest, count = build(args.version)
    print(json.dumps({"artifact": str(archive.resolve()), "sha256": digest, "file_count": count}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
