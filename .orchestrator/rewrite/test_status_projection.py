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

REWRITE_DIR = Path(__file__).resolve().parent
ORCHESTRATOR_DIR = REWRITE_DIR.parent
SCRIPTS_DIR = ORCHESTRATOR_DIR.parent / "scripts"

with patch.dict(sys.modules), patch.object(
    sys, "path", [str(REWRITE_DIR), str(ORCHESTRATOR_DIR), *sys.path]
):
    import status_projection


def _run_import_probe(import_root: Path, code: str) -> None:
    # Neither import order may inherit or populate the test runner's module cache.
    probe = "import sys\nsys.path.insert(0, sys.argv[1])\n" + dedent(code)
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(import_root)],
        check=True,
        timeout=30,
    )


class StatusProjectionModuleTests(unittest.TestCase):
    def test_module_imports_with_no_circular_dependency(self) -> None:
        _run_import_probe(SCRIPTS_DIR, """
            import importlib
            import ai_status
            from rewrite import status_projection

            assert ai_status.write_current_work is status_projection.write_current_work
            importlib.reload(status_projection)
        """)

    def test_lazy_ai_status_handback_resolves(self) -> None:
        _run_import_probe(ORCHESTRATOR_DIR, """
            from rewrite import status_projection

            assert "ai_status" not in sys.modules
            ai_status = status_projection._ai_status_module()
            assert hasattr(ai_status, "canonical_agent_name")
            assert hasattr(ai_status, "load_config")
            assert hasattr(ai_status, "task_resolver")
        """)

    def test_pure_rendering_helpers_work_standalone(self) -> None:
        self.assertEqual(status_projection.display_task_title({"title": "X"}), "X")
        self.assertEqual(
            status_projection.display_task_status({"status": "in_progress"}), "in_progress"
        )
        self.assertEqual(status_projection.task_status_is_nonterminal({"status": "todo"}), True)
        self.assertEqual(status_projection.task_status_is_nonterminal({"status": "done"}), False)

    def test_entry_points_are_exported(self) -> None:
        for name in (
            "write_current_work",
            "build_dashboard_bundle",
            "write_dashboard_bundle",
            "dashboard_orchestrator_state",
            "sync_docs_site",
        ):
            self.assertTrue(callable(getattr(status_projection, name)), name)


if __name__ == "__main__":
    unittest.main()
