#!/usr/bin/env bash
# Read-only contract replay: authenticated BFF routes with owner HTTP doubles.
# No live environment, credentials, writes or network calls are required.
set -euo pipefail
TASK_REPO_ROOT=$(git rev-parse --show-toplevel)
cd "$TASK_REPO_ROOT"
TASK_TEST_PYTHON=${PANTHEON_PY:-"$TASK_REPO_ROOT/.venv-pantheon/bin/python3"}
exec "$TASK_TEST_PYTHON" -m pytest -q \
  services/control-plane/bff/tests/test_management_display_names.py \
  services/control-plane/bff/tests/test_meetings_views.py \
  -k 'real_shaped_meeting or unavailable_meeting_source or normal_detail or gate_panel_detail_and_list_share_names or private_servant_chair'
