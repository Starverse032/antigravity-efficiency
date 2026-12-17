#!/usr/bin/env python
"""Safe opt-in configurator for the Antigravity Efficiency Bridge Sidecar."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

SIDECAR_ID = "antigravity-efficiency/bridge"


def config_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    return (Path.home() / ".gemini" / "config" / "config.json").expanduser().resolve()


def read_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return raw


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.ae-backup-{stamp}.bak")
        shutil.copy2(path, backup)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--enable", action="store_true", help="Enable antigravity-efficiency/bridge sidecar")
    group.add_argument("--disable", action="store_true", help="Disable antigravity-efficiency/bridge sidecar")
    group.add_argument("--status", action="store_true", help="Show current sidecar enablement status")
    parser.add_argument("--project-id", default="", help="Optional default Antigravity projectId for sidecar")
    parser.add_argument("--config-path", default="", help="Override ~/.gemini/config/config.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    target = config_path(args.config_path or None)
    data = read_config(target)
    sidecars = data.get("sidecars")
    if not isinstance(sidecars, dict):
        sidecars = {}
    entry = dict(sidecars.get(SIDECAR_ID) or {})

    if args.status:
        print(json.dumps({
            "config_path": str(target),
            "sidecar_id": SIDECAR_ID,
            "enabled": bool(entry.get("enabled") is True),
            "entry": entry,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.enable:
        entry["enabled"] = True
        if args.project_id.strip():
            entry["projectId"] = args.project_id.strip()
        sidecars[SIDECAR_ID] = entry
    elif args.disable:
        if SIDECAR_ID in sidecars:
            entry["enabled"] = False
            sidecars[SIDECAR_ID] = entry

    updated = dict(data)
    updated["sidecars"] = sidecars
    if args.dry_run:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
        return 0
    _atomic_write_json(target, updated)
    print(json.dumps({"config_path": str(target), "sidecar_id": SIDECAR_ID, "enabled": args.enable}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
