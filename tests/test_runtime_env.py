import mkl_compat  # noqa: F401  (must precede numpy import)
import os
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_with_clean_mkl_env(code):
    env = dict(os.environ)
    env.pop('MKL_THREADING_LAYER', None)
    return subprocess.run(
        [sys.executable, '-c', code],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


class RuntimeEnvironmentTests(unittest.TestCase):
    def test_ocsort_import_uses_sequential_mkl_before_numpy_import(self):
        result = _run_with_clean_mkl_env(
            'import ocsort, os, numpy as np; '
            'a = np.eye(7); '
            'assert np.dot(a, a).shape == (7, 7); '
            'assert np.dot(a, a).shape == (7, 7); '
            "print(os.environ.get('MKL_THREADING_LAYER', ''))"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'SEQUENTIAL')

    def test_app_import_uses_sequential_mkl_before_numpy_import(self):
        result = _run_with_clean_mkl_env(
            'import app, os; '
            "print(os.environ.get('MKL_THREADING_LAYER', ''))"
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'SEQUENTIAL')


if __name__ == '__main__':
    unittest.main()
