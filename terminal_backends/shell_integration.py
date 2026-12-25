"""Command results reported by shells through OSC 133 (prompt and command marks)."""
import re
import subprocess
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent.parent / 'scripts' / 'shell-integration'
MARK_PATTERN = re.compile(r'\x1b\]133;([ABCD])([^\x07\x1b]{0,256})(?:\x07|\x1b\\)')
PARTIAL_MARK_PATTERN = re.compile(r'\x1b(?:\](?:1(?:3(?:3(?:;[^\x07\x1b]{0,256}\x1b?)?)?)?)?)?\Z')


class ShellCommandTracker:
    """Track the foreground command. Marks are display output, so results are hints, not proof."""

    def __init__(self):
        self.available = False
        self.running = False
        self.completed_count = 0
        self.exit_code = None
        self.finished_output_seq = 0
        self._partial = ''

    def feed(self, data, output_seq):
        text = self._partial + data
        end = 0
        for match in MARK_PATTERN.finditer(text):
            end = match.end()
            self.available = True
            kind = match.group(1)
            if kind == 'C':
                self.running = True
            elif kind == 'D' and self.running:
                self.running = False
                self.completed_count += 1
                self.exit_code = self._parse_exit_code(match.group(2))
                self.finished_output_seq = output_seq
        partial = PARTIAL_MARK_PATTERN.search(text, end)
        self._partial = partial.group(0) if partial else ''

    @staticmethod
    def _parse_exit_code(value):
        # OSC 133 allows key=value options after the exit code.
        code = value.removeprefix(';').split(';', 1)[0]
        return int(code) if re.fullmatch(r'-?[0-9]{1,10}', code) else None

    def public_state(self):
        if not self.available:
            return None
        return {
            'source': 'osc_133',
            'untrusted': True,
            'running': self.running,
            'completed_count': self.completed_count,
            'exit_code': self.exit_code,
            'finished_output_seq': self.finished_output_seq,
        }


def integrate_shell(shell_config, environment, windows_path=None):
    """Return (command, environment additions) that load the marks, or None for other shells."""
    command = shell_config['shell_command']
    if isinstance(command, str):
        command = [command]
    kind = shell_config.get('shell_kind')
    # A login bash ignores --rcfile, and macOS ships a bash without PS0.
    if kind == 'bash' and len(command) == 1:
        return [*command, '--rcfile', str(SCRIPT_DIR / 'rcfile.bash')], {}
    if kind == 'zsh':
        additions = {'ZDOTDIR': str(SCRIPT_DIR / 'zsh')}
        if environment.get('ZDOTDIR'):
            additions['STANDTERM_USER_ZDOTDIR'] = environment['ZDOTDIR']
        return list(command), additions
    if kind in {'powershell', 'pwsh'} and len(command) == 1:
        script = SCRIPT_DIR / 'standterm.ps1'
        path = (windows_path(script) if windows_path else str(script)).replace("'", "''")
        # Running the text avoids changing the user's script execution policy.
        return [*command, '-NoExit', '-Command',
                f"Invoke-Expression (Get-Content -Raw -LiteralPath '{path}')"], {}
    return None


def wsl_windows_path(path):
    return subprocess.run(['wslpath', '-w', str(path)], check=True, capture_output=True,
                          text=True, timeout=5).stdout.strip()
