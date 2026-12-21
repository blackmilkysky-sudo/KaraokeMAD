"""Run offline regression tests in an isolated temporary tree on the test drive."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


def main(args):
    repo = Path(__file__).resolve().parents[1]
    default = repo / 'mad' / 'check'
    root = Path(os.environ.get('KARAOKEMAD_TEST_ROOT') or default).resolve()
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='regression-', dir=root) as folder:
        env = dict(os.environ, TEMP=folder, TMP=folder, TMPDIR=folder,
                   QT_QPA_PLATFORM='offscreen', PYTHONDONTWRITEBYTECODE='1')
        for key in ('APPDATA', 'LOCALAPPDATA'):
            target = Path(folder) / key
            target.mkdir()
            env[key] = str(target)
        print(f'测试临时目录 {folder}', flush=True)
        cmd = [sys.executable, '-B', '-X', 'utf8', '-m', 'unittest', *(args or ['discover'])]
        return subprocess.run(cmd, cwd=repo, env=env).returncode


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
