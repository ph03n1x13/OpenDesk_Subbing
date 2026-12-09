"""
tests/test_frontend_js.py — Runs Node ES-Module Frontend Tests Inside pytest / unittest
=======================================================================================
"""

from __future__ import annotations

import shutil
import subprocess
import unittest

from pipeline.utils import PROJECT_ROOT


@unittest.skipUnless(shutil.which("node"), "Node.js binary not available")
class FrontendDomJsTests(unittest.TestCase):
    def test_node_es_module_dom_suite(self) -> None:
        """Execute `tests/frontend_dom_tests.mjs` and syntax-check all `web/js/*.js` modules."""
        js_dir = PROJECT_ROOT / "web" / "js"
        for js_file in sorted(js_dir.glob("*.js")):
            chk = subprocess.run(
                ["node", "--check", str(js_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(chk.returncode, 0, f"Syntax error in {js_file.name}: {chk.stderr}")

        suite = PROJECT_ROOT / "tests" / "frontend_dom_tests.mjs"
        res = subprocess.run(
            ["node", "--test", str(suite)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            res.returncode,
            0,
            f"Frontend DOM test suite failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
