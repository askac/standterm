import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import SkipTest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from terminal_backends.shell_integration import SCRIPT_DIR, ShellCommandTracker, integrate_shell


def test_tracker():
    tracker = ShellCommandTracker()
    tracker.feed('plain \x1b[31mred\x1b[0m \x1b]0;title\x07', 1)
    assert tracker.public_state() is None
    # The first prompt reports an exit code although no command ran.
    tracker.feed('\x1b]133;D;0\x1b\\\x1b]133;A\x1b\\$ ', 2)
    assert (tracker.running, tracker.completed_count) == (False, 0)
    tracker.feed('false\r\n\x1b]133;C\x07', 3)
    assert tracker.public_state()['running'] is True
    tracker.feed('\x1b]133;D;1;aid=7\x07', 4)
    assert (tracker.running, tracker.completed_count, tracker.exit_code, tracker.finished_output_seq) == (False, 1, 1, 4)

    # A mark may be split at any byte.
    stream = 'x\x1b]133;C\x1b\\output\x1b]133;D;127\x1b\\'
    for split in range(1, len(stream)):
        tracker = ShellCommandTracker()
        tracker.feed(stream[:split], 1)
        tracker.feed(stream[split:], 2)
        assert (tracker.completed_count, tracker.exit_code) == (1, 127), split
        assert tracker._partial == ''
    tracker = ShellCommandTracker()
    for char in stream:
        tracker.feed(char, 1)
    assert tracker.completed_count == 1
    tracker.feed('\x1b]133;C\x07\x1b]133;D;abc\x07', 5)
    assert (tracker.completed_count, tracker.exit_code) == (2, None)
    tracker.feed('\x1b]133;' + 'x' * 100000, 6)
    assert len(tracker._partial) < 300


def test_commands():
    bash = {'shell_kind': 'bash', 'shell_command': ['/bin/bash']}
    assert integrate_shell(bash, {}) == (['/bin/bash', '--rcfile', str(SCRIPT_DIR / 'rcfile.bash')], {})
    assert integrate_shell({**bash, 'shell_command': ['/bin/bash', '-l']}, {}) is None
    assert integrate_shell({'shell_kind': 'cmd', 'shell_command': ['cmd.exe']}, {}) is None
    _command, environment = integrate_shell({'shell_kind': 'zsh', 'shell_command': ['zsh']}, {'ZDOTDIR': '/custom'})
    assert environment == {'ZDOTDIR': str(SCRIPT_DIR / 'zsh'), 'STANDTERM_USER_ZDOTDIR': '/custom'}
    command, _environment = integrate_shell(
        {'shell_kind': 'powershell', 'shell_command': ['powershell.exe']}, {}, lambda path: "C:\\it's\\a.ps1")
    assert command[1:3] == ['-NoExit', '-Command'] and "'C:\\it''s\\a.ps1'" in command[3]


def run_shell(config, home, startup, extra=None):
    """Run commands in a real shell and return the exit code reported for each."""
    from ptyprocess import PtyProcess

    env = {**os.environ, 'HOME': str(home), 'TERM': 'xterm-256color', **(extra or {})}
    env.pop('ZDOTDIR', None)
    for name, text in startup.items():
        (Path(home) / name).write_text(text)
    command, additions = integrate_shell(config, env)
    process = PtyProcess.spawn(command, cwd=str(home), env={**env, **additions}, dimensions=(24, 80))
    tracker = ShellCommandTracker()
    output = ''

    def read_until(ready):
        nonlocal output
        deadline = time.monotonic() + 15
        while not ready():
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([process.fd], [], [], remaining)[0]:
                raise AssertionError(f'Timed out waiting for shell marks: {output[-800:]!r}')
            data = process.read(4096).decode('utf-8', 'replace')
            output += data
            tracker.feed(data, 1)

    results = []
    try:
        read_until(lambda: tracker.available)
        for index, line in enumerate(('true', 'false', '(exit 42)', '', 'echo "[$USER_RC]"', 'missing-command-xyz')):
            process.write((line + '\r').encode())
            if line:
                read_until(lambda: tracker.completed_count == len(results) + 1)
                results.append(tracker.exit_code)
            else:
                time.sleep(0.3)
    finally:
        process.terminate(force=True)
    return results, output


def test_bash():
    bash = shutil.which('bash')
    if not bash:
        raise SkipTest('bash is not installed')
    version = subprocess.check_output(
        [bash, '--noprofile', '--norc', '-c', 'echo "$((BASH_VERSINFO[0] * 100 + BASH_VERSINFO[1]))"'],
        env={}, timeout=5,
    )
    if int(version) < 404:
        raise SkipTest('shell marks require Bash 4.4 or newer')
    with tempfile.TemporaryDirectory() as home:
        # The user's own prompt hook and startup file keep working, and still see the exit code.
        results, output = run_shell({'shell_kind': 'bash', 'shell_command': [bash]}, home, {
            '.bashrc': 'USER_RC=loaded\nPROMPT_COMMAND=\'PS1="<$?> "\'\n'})
        assert results == [0, 1, 42, 0, 127], results
        assert '[loaded]' in output and '<42> ' in output, repr(output)


def test_zsh():
    zsh = os.environ.get('STANDTERM_TEST_ZSH') or shutil.which('zsh')
    if not zsh:
        raise SkipTest('zsh is not installed')
    with tempfile.TemporaryDirectory() as home:
        results, output = run_shell({'shell_kind': 'zsh', 'shell_command': [zsh]}, home, {
            '.zshenv': 'USER_ENV=1\n', '.zshrc': 'USER_RC=loaded$USER_ENV\nPS1="<%?> "\n'})
        assert results == [0, 1, 42, 0, 127], results
        assert '[loaded1]' in output and '<42> ' in output, repr(output)


def main():
    if sys.platform.startswith('win'):
        test_tracker()
        test_commands()
        return
    for test in (test_tracker, test_commands, test_bash, test_zsh):
        try:
            test()
        except SkipTest as reason:
            print(f'{test.__name__}: skipped, {reason}')
        else:
            print(f'{test.__name__}: ok')


if __name__ == '__main__':
    main()
