"""DTG-CLEAN-M1 characterization tests for the standalone status-projection
module -- not a re-test of scripts/test_ai_status.py's extensive coverage
(which already exercises this exact code through ai_status.py's re-export
and continues to pass unchanged), but proof that this module is genuinely
usable on its own: no circular import, and the lazy ai_status handback
resolves for the functions that need shared infrastructure.
"""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]


class StatusProjectionModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        # The lazy handback imports ai_status, which also changes interpreter state.
        self.enterContext(patch.dict(sys.modules))
        self.enterContext(patch.object(sys, "path", [str(REPO_ROOT / ".orchestrator"), *sys.path]))
        self.enterContext(patch.object(sys, "dont_write_bytecode", True))
        from rewrite import status_projection

        self.projection = status_projection

    def test_module_imports_with_no_circular_dependency(self) -> None:
        # Start cold so a cached projection cannot hide an import cycle.
        probe = dedent("""\
            import importlib
            import sys

            sys.path.insert(0, sys.argv[1])
            import ai_status
            from rewrite import status_projection

            assert ai_status.write_current_work is status_projection.write_current_work
            importlib.reload(status_projection)
        """)
        subprocess.run(
            [sys.executable, "-I", "-B", "-c", probe, str(REPO_ROOT / "scripts")],
            check=True,
            timeout=30,
        )

    def test_lazy_ai_status_handback_resolves(self) -> None:
        ai_status = self.projection._ai_status_module()
        self.assertTrue(hasattr(ai_status, "canonical_agent_name"))
        self.assertTrue(hasattr(ai_status, "load_config"))
        self.assertTrue(hasattr(ai_status, "task_resolver"))

    def test_pure_rendering_helpers_work_standalone(self) -> None:
        self.assertEqual(self.projection.display_task_title({"title": "X"}), "X")
        self.assertEqual(
            self.projection.display_task_status({"status": "in_progress"}), "in_progress"
        )
        self.assertEqual(self.projection.task_status_is_nonterminal({"status": "todo"}), True)
        self.assertEqual(self.projection.task_status_is_nonterminal({"status": "done"}), False)

    def test_entry_points_are_exported(self) -> None:
        for name in (
            "write_current_work",
            "build_dashboard_bundle",
            "write_dashboard_bundle",
            "dashboard_orchestrator_state",
            "sync_docs_site",
        ):
            self.assertTrue(callable(getattr(self.projection, name)), name)


if __name__ == "__main__":
    unittest.main()
