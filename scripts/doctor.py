#!/usr/bin/env python
"""Read-only diagnostics for the plugin and the local Codex CLI."""
import argparse
import importlib.util
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
from runner.backends import probe_codex, resolve_runtime
from runner.monitor import codex_home_dir, render_monitor_html
from runner.plugin_config import load_config, redact
from validate_plugin import inspect, print_checks, skill

ROOT = Path(__file__).resolve().parents[1]


def diagnose(frontmatter_only=False):
    if frontmatter_only:
        try:
            skill(ROOT)
            checks = [{'name':'skill frontmatter','status':'PASS','detail':''}]
        except (OSError, ValueError) as exc:
            checks = [{'name':'skill frontmatter','status':'FAIL','detail':str(exc)}]
        return {'ok':checks[0]['status']=='PASS','checks':checks}
    checks = inspect(ROOT, probe=False)

    def add(name, status, detail):
        checks.append({'name':name,'status':status,'detail':detail})

    add('Python', 'PASS' if sys.version_info >= (3,10) else 'FAIL', sys.version.split()[0])
    try:
        _, path = load_config(ROOT)
        add('plugin_config', 'PASS', str(path))
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        add('plugin_config', 'FAIL', str(exc))
    for package, flag in [('openai_codex','--sdk'),('jsonschema','--schema'),('PIL','--image')]:
        if importlib.util.find_spec(package) is None:
            add(package, 'INFO', f'optional · python scripts/setup_runtime.py {flag}')
    try:
        exe = resolve_runtime('', ROOT/'config/runtime.local.json')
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
    try:
        legacy = Path.home()/'.gemini/config/skills/codex-subagent'
        if legacy.is_dir():
            add('legacy Antigravity Skill', 'WARN', f'{legacy} · remove after confirming plugin migration')
        old_plugin = Path.home()/'.gemini/config/plugins/codex-subagent'
        if old_plugin.is_dir():
            add('legacy plugin directory', 'WARN', f'{old_plugin} · remove renamed codex-subagent plugin to avoid duplicate loading')
    except (OSError, RuntimeError):
        pass
    return redact({'ok':all(row['status'] != 'FAIL' for row in checks),'checks':checks})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--json',action='store_true')
    parser.add_argument('--check-frontmatter',action='store_true')
    parser.add_argument('--refresh-models',action='store_true',help='Use the runtime model catalog instead')
    parser.add_argument('--kill-stale',action='store_true',help='Use cancel RUN_DIR instead')
    args = parser.parse_args()
    if args.refresh_models or args.kill_stale:
        parser.error('use the runtime model catalog or cancel RUN_DIR')
    report = diagnose(args.check_frontmatter)
    if args.json:
        print(json.dumps(report,ensure_ascii=True))
    else:
        print_checks(report['checks'])
    return 0 if report['ok'] else 4


if __name__ == '__main__':
    raise SystemExit(main())
