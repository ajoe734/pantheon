"""Postmortems test environment.

``services.incident.reference_validation`` builds a ``RuntimeManagerClient`` at
import time, and that client refuses to start without
``PANTHEON_RUNTIME_MANAGER_URL``.  The production compose service supplies the
same value (docker-compose.yml, ``postmortems`` service environment), so the
tests only mirror what the deployed container already has.
"""
from __future__ import annotations

import os

os.environ.setdefault("PANTHEON_RUNTIME_MANAGER_URL", "http://runtime-manager:8081")

# Pre-existing chain tests call the read routes anonymously. Reads are refused by default in
# production; the scoped-read tests in test_main_routes.py explicitly delenv/setenv this value.
os.environ.setdefault("POSTMORTEMS_READ_AUTH", "legacy_anonymous")
