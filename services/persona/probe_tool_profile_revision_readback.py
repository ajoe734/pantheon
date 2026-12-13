#!/usr/bin/env python3
# acceptance-owner: PERSONA-TOOL-P1-B-20261201
"""Read-only P1-B tool-profile revision readback (verification lives in acceptance/).

The hosted entry point is ``acceptance/probes/persona-tool-profile-revision-readback`` (runs in the
``persona`` compose container). This module keeps the library import path used by the P1-B tests and
a manual CLI, both delegating to the single verifier so the two cannot drift.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from acceptance.persona_tool_probe_support import (
    SKIP_EXIT,
    adapter_getter,
    governance_getter,
    persona_getter,
    resolve_probe_env,
    run_per_persona,
    skip_report,
)
from acceptance.persona_tool_profile_revision_check import verify_profile_revision_readback

__all__ = ["verify_profile_revision_readback", "main"]


def main() -> int:
    cfg = resolve_probe_env()
    if cfg["missing"]:
        print(json.dumps(skip_report("persona-tool-profile-revision-readback", cfg["missing"]), indent=2, sort_keys=True))
        return SKIP_EXIT
    persona_get, gov_get, gateway_get = persona_getter(cfg), governance_getter(cfg), adapter_getter(cfg)
    code, report = run_per_persona(
        "persona-tool-profile-revision-readback", cfg,
        lambda pid: verify_profile_revision_readback(
            persona_get=persona_get, governance_get=gov_get, tenant_id=cfg["tenant_id"],
            persona_id=pid, decision_id=cfg["decision_id"], gateway_get=gateway_get))
    print(json.dumps(report, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
