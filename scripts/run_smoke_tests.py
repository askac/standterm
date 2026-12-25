import argparse
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

COMPILE_TARGETS = [
    'app.py',
    'session_recovery.py',
    'server_startup.py',
    'ssh_forwarding.py',
    'ssh_tunnels.py',
    'scripts/access_window.py',
    'scripts/build_ui_messages.py',
    'tests/ui_messages_smoke.py',
    'tests/access_window_smoke.py',
    'tests/server_startup_smoke.py',
    'scripts/agent_cli.py',
    'scripts/image_preview.py',
    'tests/image_preview_smoke.py',
    'scripts/agent_jsonl.py',
    'scripts/agent_repl.py',
    'scripts/agent_shcmd.py',
    'scripts/agent_rsfile.py',
    'scripts/agent_type.py',
    'tests/agent_backend_smoke.py',
    'tests/external_agent_boundary_smoke.py',
    'tests/agent_repl_smoke.py',
    'tests/agent_rsfile_smoke.py',
    'tests/static_site_smoke.py',
    'tests/terminal_read_smoke.py',
    'tests/ssh_start_smoke.py',
    'tests/telnet_backend_smoke.py',
    'tests/shell_integration_smoke.py',
    'terminal_backends/windows_network.py',
    'tests/ssh_network_origin_smoke.py',
    'tests/ssh_login_smoke.py',
    'tests/ssh_node_credentials_smoke.py',
    'tests/ssh_tunnels_smoke.py',
    'tests/ssh_tunnels_browser_smoke.py',
    'tests/ssh_profile_context_browser_smoke.py',
    'tests/browser_popout_smoke.py',
    'tests/ime_anchor_browser_smoke.py',
    'tests/interaction_safety_browser_smoke.py',
    'tests/daily_use_browser_smoke.py',
]

HEADLESS_SMOKE_TESTS = [
    'tests/ui_messages_smoke.py',
    'tests/access_window_smoke.py',
    'tests/terminal_read_smoke.py',
    'tests/ssh_start_smoke.py',
    'tests/telnet_backend_smoke.py',
    'tests/shell_integration_smoke.py',
    'tests/ssh_network_origin_smoke.py',
    'tests/ssh_login_smoke.py',
    'tests/ssh_node_credentials_smoke.py',
    'tests/server_startup_smoke.py',
    'tests/external_agent_boundary_smoke.py',
    'tests/agent_repl_smoke.py',
    'tests/agent_backend_smoke.py',
    'tests/agent_rsfile_smoke.py',
    'tests/image_preview_smoke.py',
    'tests/static_site_smoke.py',
]


def run_step(label, args):
    print(f'==> {label}', flush=True)
    subprocess.run(args, cwd=ROOT, check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Run StandTerm headless smoke checks with the active Python interpreter.',
    )
    parser.add_argument(
        '--skip-compile',
        action='store_true',
        help='Skip py_compile before running smoke tests.',
    )
    args = parser.parse_args(argv)

    if not args.skip_compile:
        run_step(
            'Compile Python entry points and smoke tests',
            [sys.executable, '-m', 'py_compile', *COMPILE_TARGETS],
        )

    run_step('Check generated UI catalog', [sys.executable, 'scripts/build_ui_messages.py', '--check'])
    run_step('Check generated Desktop catalog', [sys.executable, 'scripts/build_ui_messages.py', '--desktop', '--check'])

    for test_path in HEADLESS_SMOKE_TESTS:
        run_step(test_path, [sys.executable, test_path])

    print('==> Headless smoke checks passed', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
