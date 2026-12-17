#!/usr/bin/env python
"""Read-only diagnostics for the plugin, bridge sidecar, and local Codex CLI."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
from runner.backends import probe_codex, resolve_runtime
from runner.bridge_store import bridge_dir, read_heartbeat
from runner.monitor import codex_home_dir, render_monitor_html
from runner.plugin_config import load_config, redact
from validate_plugin import inspect, print_checks

ROOT = Path(__file__).resolve().parents[1]


def _sidecar_config_enabled() -> bool | None:
    cfg = Path.home() / '.gemini' / 'config' / 'config.json'
    if not cfg.is_file():
        return None
    try:
        data = json.loads(cfg.read_text(encoding='utf-8-sig'))
        entry = (data.get('sidecars') or {}).get('antigravity-efficiency/bridge') or {}
        return bool(entry.get('enabled') is True)
    except (OSError, ValueError, AttributeError):
        return None


def diagnose(frontmatter_only=False):
    if frontmatter_only:
        return {'ok': True, 'checks': [{'name': 'pure-tool mode', 'status': 'PASS', 'detail': 'no bundled skills'}]}
    checks = inspect(ROOT, probe=False)

    def add(name, status, detail):
        checks.append({'name': name, 'status': status, 'detail': detail})

    add('Python', 'PASS' if sys.version_info >= (3, 10) else 'FAIL', sys.version.split()[0])
    try:
        cfg, path = load_config(ROOT)
        add('plugin_config', 'PASS', str(path))
        bdir = bridge_dir((cfg.get('bridge') or {}).get('stateDir') or None)
        hb = read_heartbeat('antigravity-desktop-sidecar', explicit_dir=bdir)
        enabled = _sidecar_config_enabled()
        if hb and hb.get('alive'):
            add('bridge sidecar', 'PASS', f'alive (pid={hb["pid"]}, dir={bdir})')
        elif enabled is True:
            add('bridge sidecar', 'INFO', f'enabled in config.json, waiting for Antigravity App ({bdir})')
        else:
            add('bridge sidecar', 'INFO', 'disabled · run python scripts/setup_bridge.py --enable for Codex->Desktop sync')
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        add('plugin_config', 'FAIL', str(exc))
    for package, flag in [('openai_codex', '--sdk'), ('jsonschema', '--schema'), ('PIL', '--image')]:
        if importlib.util.find_spec(package) is None:
            add(package, 'INFO', f'optional · python scripts/setup_runtime.py {flag}')
    try:
        exe = resolve_runtime('', ROOT / 'config/runtime.local.json')
        add('local CLI', 'PASS', f'{probe_codex(exe)} ({exe})')
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        add('local CLI', 'FAIL', str(exc))
    try:
        html = render_monitor_html(ROOT)
        add('monitor UI app', 'PASS', f'ui://antigravity-efficiency/monitor.html ({len(html.encode("utf-8")) // 1024} KiB)')
    except (OSError, ValueError) as exc:
        add('monitor UI app', 'FAIL', str(exc))
    try:
        chome = codex_home_dir()
        state_db = chome / 'state_5.sqlite'
        if state_db.is_file():
            add('Codex Desktop sync DB', 'PASS', f'{state_db} (read-only monitor ready)')
        else:
            add('Codex Desktop sync DB', 'INFO', f'{state_db} not found yet')
    except (OSError, RuntimeError):
        pass
    return redact({'ok': all(row['status'] != 'FAIL' for row in checks), 'checks': checks})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--check-frontmatter', action='store_true')
    parser.add_argument('--refresh-models', action='store_true', help='Use the runtime model catalog instead')
    parser.add_argument('--kill-stale', action='store_true', help='Use cancel RUN_DIR instead')
    args = parser.parse_args()
    if args.refresh_models or args.kill_stale:
        parser.error('use the runtime model catalog or cancel RUN_DIR')
    report = diagnose(args.check_frontmatter)
    if args.json:
        print(json.dumps(report, ensure_ascii=True))
    else:
        print_checks(report['checks'])
    return 0 if report['ok'] else 4


if __name__ == '__main__':
    raise SystemExit(main())
