"""The supported package API must not pull in research dependencies."""

import subprocess
import sys
import unittest


class PublicAPITests(unittest.TestCase):
    def test_core_and_cli_without_optional_dependencies(self):
        code = """
import importlib.abc
import sys

class RejectOptional(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'numpy', 'scipy', 'cryptography', 'psutil', 'zstandard'}:
            raise ModuleNotFoundError('Optional dependency blocked: ' + fullname)

sys.meta_path.insert(0, RejectOptional())
from archon import ArchonEngine, CompressionMode, GlobalConfig, ResourceLimits, LimitExceeded
from archon.cli.archon_cli import cli
engine = ArchonEngine()
original = bytes(range(256)) * 4
assert ArchonEngine().decompress(engine.compress(original, CompressionMode.FAST)) == original
assert ResourceLimits(max_output_bytes=0).max_output_bytes == 0
assert issubclass(LimitExceeded, ValueError)
"""
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
