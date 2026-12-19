#!/usr/bin/env python
"""Safe configurator and diagnostics CLI for the Antigravity Efficiency Approval Guardian."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from runner.guardian import (  # noqa: E402
    api_key_status,
    clear_state,
    read_audit_entries,
    test_reviewer_connection,
)
from runner.plugin_config import load_config, merge, read_object, redact, user_path  # noqa: E402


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


def _target_config_path(explicit: str) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    return user_path()


def _load_effective(explicit_path: str) -> tuple[dict, dict, Path]:
    target = _target_config_path(explicit_path)
    defaults = read_object(ROOT / "config/plugin.defaults.json")
    overrides = read_object(target, {})
    effective = merge(defaults, overrides)
    return effective, overrides, target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true", help="Show effective Guardian status and key readiness")
    parser.add_argument("--enable", action="store_true", help="Enable Guardian")
    parser.add_argument("--disable", action="store_true", help="Disable Guardian")
    parser.add_argument("--mode", choices=("hybrid", "deterministic", "llm_only"))
    parser.add_argument("--provider", choices=("gemini", "openai"))
    parser.add_argument("--model", default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--api-key-env", default=None)
    parser.add_argument("--timeout", type=int, default=None)
    parser.add_argument("--on-error", choices=("ask_in_chat", "force_ask", "allow"), default=None)
    parser.add_argument("--approve-decision", choices=("allow", "auto_approve"), default=None)
    parser.add_argument("--trust-dir", action="append", default=None, help="Add a trusted write root directory")
    parser.add_argument("--test", action="store_true", help="Send a harmless healthcheck to the configured LLM API")
    parser.add_argument("--audit", nargs="?", const=20, type=int, default=None, help="Show last N audit log entries")
    parser.add_argument("--clear-cache", action="store_true", help="Clear cached approvals, pending requests, and denial counters")
    parser.add_argument("--config-path", default="", help="Override plugin-config.json path")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    has_mutation = any(
        (
            args.enable,
            args.disable,
            args.mode is not None,
            args.provider is not None,
            args.model is not None,
            args.base_url is not None,
            args.api_key is not None,
            args.api_key_env is not None,
            args.timeout is not None,
            args.on_error is not None,
            args.approve_decision is not None,
            args.trust_dir is not None,
        )
    )

    if args.enable and args.disable:
        parser.error("cannot pass both --enable and --disable")

    effective, overrides, target = _load_effective(args.config_path)

    if has_mutation:
        guardian_overrides = dict(overrides.get("guardian") or {})
        if args.enable:
            guardian_overrides["enabled"] = True
        elif not args.disable and any(
            x is not None
            for x in (args.api_key, args.api_key_env, args.provider, args.model, args.base_url)
        ):
            guardian_overrides["enabled"] = True
        if args.disable:
            guardian_overrides["enabled"] = False
        if args.mode is not None:
            guardian_overrides["mode"] = args.mode
        if args.provider is not None:
            guardian_overrides["provider"] = args.provider
        if args.model is not None:
            guardian_overrides["model"] = args.model
        if args.base_url is not None:
            guardian_overrides["apiBaseUrl"] = args.base_url
        if args.api_key is not None:
            guardian_overrides["apiKey"] = args.api_key
        if args.api_key_env is not None:
            guardian_overrides["apiKeyEnv"] = args.api_key_env
        if args.timeout is not None:
            guardian_overrides["timeoutSeconds"] = args.timeout
        if args.on_error is not None:
            guardian_overrides["onError"] = args.on_error
        if args.approve_decision is not None:
            guardian_overrides["approveDecision"] = args.approve_decision
        if args.trust_dir is not None:
            existing = list(guardian_overrides.get("trustedWriteRoots") or [])
            for item in args.trust_dir:
                norm = str(Path(item).expanduser().resolve())
                if norm not in existing:
                    existing.append(norm)
            guardian_overrides["trustedWriteRoots"] = existing

        updated_overrides = dict(overrides)
        updated_overrides["guardian"] = guardian_overrides
        defaults = read_object(ROOT / "config/plugin.defaults.json")
        effective = merge(defaults, updated_overrides)
        if not args.config_path:
            os.environ["CODEX_SUBAGENT_PLUGIN_CONFIG"] = str(target)
        gcfg = effective["guardian"]
        if not 1 <= gcfg["timeoutSeconds"] <= 25:
            raise ValueError("guardian timeoutSeconds must be between 1 and 25")

        if args.dry_run:
            print(json.dumps(redact({"config_path": str(target), "guardian": gcfg}, additional=False), ensure_ascii=False, indent=2))
            return 0
        _atomic_write_json(target, updated_overrides)
        print(json.dumps(redact({"saved": True, "config_path": str(target), "guardian": gcfg, "api": api_key_status(gcfg)}, additional=False), ensure_ascii=False, indent=2))
        if not args.test and args.audit is None and not args.clear_cache:
            return 0

    if args.clear_cache:
        print(json.dumps({"cleared": clear_state()}, ensure_ascii=False, indent=2))
        return 0

    if args.audit is not None:
        print(json.dumps(read_audit_entries(args.audit), ensure_ascii=False, indent=2))
        return 0

    if args.test:
        if not args.config_path:
            effective, _ = load_config(ROOT)
        result = test_reviewer_connection(effective)
        print(json.dumps(redact(result, additional=False), ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 2

    gcfg = effective["guardian"]
    payload = {
        "config_path": str(target),
        "config_exists": target.is_file(),
        "guardian": gcfg,
        "api": api_key_status(gcfg),
    }
    print(json.dumps(redact(payload, additional=False), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
