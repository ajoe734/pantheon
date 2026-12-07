#!/usr/bin/env python3
"""Write/check the widget registry release manifest (checksum drift guard)."""
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "services", "control-plane"))
from bff.agora import widget_registry as wr  # noqa: E402


def main(argv):
    if "--write" in argv:
        with open(wr._RELEASE_MANIFEST_PATH, "w") as f:
            f.write(json.dumps(wr.build_release_manifest(), indent=2) + "\n")
        print("wrote", wr._RELEASE_MANIFEST_PATH)
        return 0
    problems = wr.check_registry_drift()
    for p in problems:
        print("DRIFT:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
