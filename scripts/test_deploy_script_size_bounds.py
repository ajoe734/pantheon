"""Headroom guard for the two size bounds deploy_nonprod_vm.sh is under.

Restore copies three functions out of the script, each under its own cap
(RESTORE_FUNCTION_CAPS). The dev transport sends the REMOTE heredoc, behind an
exported command prefix, under MAX_SCRIPT_BYTES. Neither bound is on the
script's total length.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import dev_remote_guarded_exec as sender
from scripts import dev_remote_watchdog as watchdog
from scripts import fetch_dev_artifact_evidence as restore

DEPLOY_SCRIPT = Path(__file__).resolve().parent / "deploy_nonprod_vm.sh"

MIN_HEADROOM_BYTES = 8 * 1024
# Room for the exported command prefix, whose values are only known at run time.
# The transport's "remote script bytes=" log line shows the real total. ssh_bash's
# root prefix built from synthetic values, 512 B per credential-like value and
# 96 B per other value, is 39119 B.
PREFIX_ALLOWANCE_BYTES = 48 * 1024

Bounds = dict[str, tuple[int, int]]


def _remote_script_bytes(script: Path, workdir: Path) -> int:
    """Size of ssh_bash's own writer's output for its own REMOTE body, no prefix."""
    source = script.read_text(encoding="utf-8")
    writer = source.split(
        'PANTHEON_DEV_TRANSPORT_EXPORT_PREFIX="${command_prefix% bash -s}" python3 -c \'\n', 1
    )[1].split('\n\' "${remote_script}"', 1)[0]
    body = source.split("\n  run_remote_payload <<'REMOTE'\n", 1)[1].split("\nREMOTE\n", 1)[0] + "\n"
    target = workdir / "remote.sh"
    target.unlink(missing_ok=True)  # the writer creates its output exclusively
    subprocess.run(
        [sys.executable, "-c", writer, str(target)], input=body.encode("utf-8"), check=True,
        env={**os.environ, "PANTHEON_DEV_TRANSPORT_EXPORT_PREFIX": ""}, timeout=20,
    )
    return target.stat().st_size


def _measure(script: Path, workdir: Path) -> Bounds:
    """Every bound as label -> (bytes, limit)."""
    assert sender.MAX_SCRIPT_BYTES == watchdog.MAX_SCRIPT_BYTES, (
        f"transport limits differ: dev_remote_guarded_exec={sender.MAX_SCRIPT_BYTES} "
        f"dev_remote_watchdog={watchdog.MAX_SCRIPT_BYTES}")
    caps = dict(restore.RESTORE_FUNCTION_CAPS)
    # Measure without the caps so an oversized function is still reported by size.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(restore, "RESTORE_FUNCTION_CAPS", dict.fromkeys(caps, 1 << 30))
        bounds = {
            f"restore {name}": (len(restore._extract_shell_function(script, name).encode("utf-8")), cap)
            for name, cap in caps.items()
        }
    fixed = _remote_script_bytes(script, workdir)
    bounds["transport"] = (fixed + PREFIX_ALLOWANCE_BYTES, sender.MAX_SCRIPT_BYTES)
    return bounds


def _report(bounds: Bounds) -> str:
    return "\n".join(
        f"[size-headroom] {label}: bytes={size} limit={limit} left={limit - size}"
        + (f" (includes prefix allowance={PREFIX_ALLOWANCE_BYTES})" if label == "transport" else "")
        for label, (size, limit) in bounds.items()
    )


def _assert_headroom(bounds: Bounds) -> None:
    assert all(limit - size >= MIN_HEADROOM_BYTES for size, limit in bounds.values()), (
        f"each bound needs {MIN_HEADROOM_BYTES} bytes of headroom\n{_report(bounds)}")


def test_deploy_script_keeps_size_headroom(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bounds = _measure(DEPLOY_SCRIPT, tmp_path)
    with capsys.disabled():  # show the numbers on a passing CI run too
        print("\n" + _report(bounds))
    _assert_headroom(bounds)


@pytest.mark.parametrize("label", [*(f"restore {name}" for name in restore.RESTORE_FUNCTION_CAPS), "transport"])
def test_headroom_below_minimum_fails_with_numbers(tmp_path: Path, label: str) -> None:
    """Pad a temporary copy to exactly the minimum headroom, then one byte more."""
    source = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    size, limit = _measure(DEPLOY_SCRIPT, tmp_path)[label]
    if label == "transport":
        at = source.index("\nREMOTE\n", source.index("run_remote_payload <<'REMOTE'\n")) + 1
    else:
        opening = f"{label.removeprefix('restore ')}() {{\n"
        at = source.index(opening) + len(opening)
    sample = tmp_path / "deploy_nonprod_vm.sh"

    def padded(left: int) -> Bounds:
        padding = "#" * (limit - size - left - 1) + "\n"
        sample.write_text(source[:at] + padding + source[at:], encoding="utf-8")
        return _measure(sample, tmp_path)

    # Padding a restore function inside the REMOTE heredoc also inflates transport,
    # so assert only the mutated bound here; test_deploy_script_keeps_size_headroom checks all four.
    _assert_headroom({label: padded(MIN_HEADROOM_BYTES)[label]})
    with pytest.raises(AssertionError, match=f"{label}: bytes={limit - MIN_HEADROOM_BYTES + 1} "
                                             f"limit={limit} left={MIN_HEADROOM_BYTES - 1}"):
        _assert_headroom({label: padded(MIN_HEADROOM_BYTES - 1)[label]})


def test_differing_transport_limits_fail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watchdog, "MAX_SCRIPT_BYTES", sender.MAX_SCRIPT_BYTES - 1)
    with pytest.raises(AssertionError, match="transport limits differ"):
        _measure(DEPLOY_SCRIPT, tmp_path)
