"""Run source tests from a disposable cwd, never from the application's data directory."""
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def main():
    # The legacy launcher is tracked under data/. Never copy live runtime state.
    launcher = subprocess.check_output(['git', '-C', str(ROOT), 'show', 'HEAD:data/start.py'])
    with tempfile.TemporaryDirectory(prefix='ols-source-tests-') as tmp:
        run = Path(tmp).resolve()
        data = run / 'data'
        data.mkdir()
        (data / 'start.py').write_bytes(launcher)
        (data / '__init__.py').touch()
        prior = Path.cwd()
        os.chdir(run)
        try:
            sys.dont_write_bytecode = True
            os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
            sys.path[:0] = [str(run), str(ROOT), str(ROOT / 'tests')]
            for name, expected in [('data.start', data / 'start.py'), ('common.sqlInit', ROOT / 'common/sqlInit.py'),
                                   ('service.syncJob.jobClient', ROOT / 'service/syncJob/jobClient.py')]:
                if Path(importlib.import_module(name).__file__).resolve() != expected:
                    raise RuntimeError('Unexpected import path for ' + name)
            suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'), 'test_*.py')
            for name, module in sys.modules.copy().items():
                if name.startswith('test_') and Path(module.__file__).resolve().parent != ROOT / 'tests':
                    raise RuntimeError('Unexpected test module: ' + name)
            return not unittest.TextTestRunner().run(suite).wasSuccessful()
        finally:
            os.chdir(prior)


if __name__ == '__main__':
    sys.exit(main())
