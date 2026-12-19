import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from compare import load, replace


class FileRecoveryTests(unittest.TestCase):
    def test_interrupted_replace(self):
        script = """
import os, sys
from pathlib import Path
from compare import replace
replace(Path(sys.argv[1]), 2, lambda phase: os._exit(73) if phase == sys.argv[2] else None)
"""
        for phase, expected in [("before", 1), ("after", 2)]:
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "field"
                replace(path, 1)
                proc = subprocess.run([sys.executable, "-B", "-c", script, str(path), phase],
                                      cwd=Path(__file__).resolve().parents[1], timeout=10)
                self.assertEqual(proc.returncode, 73)
                self.assertEqual(load(path), expected)
