"""Tests for compose file, fetch policy, README installation guide, and zero-secret check (AC1, AC8)."""

from __future__ import annotations

import configparser
import json
import re
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from collector_stack import cli
from collector_stack.bundle import BundleWriter, CollectedItem, PackResult, is_packed
from collector_stack.config import DEFAULT_POLICY_PATH, load_collector_config

COLLECTOR_DIR = Path(__file__).resolve().parent.parent


def test_compose_policy_caddy_systemd_and_readme_are_complete() -> None:
    compose_path = COLLECTOR_DIR / "docker-compose.yml"
    policy_path = COLLECTOR_DIR / "fetch-policy.json"
    caddy_path = COLLECTOR_DIR / "Caddyfile"
    readme_path = COLLECTOR_DIR / "README.md"

    assert compose_path.is_file()
    assert policy_path.is_file()
    assert caddy_path.is_file()
    assert readme_path.is_file()

    compose_text = compose_path.read_text(encoding="utf-8")
    assert "diygod/rsshub:" in compose_text
    assert "collector-worker:" in compose_text
    assert "bundle-server:" in compose_text
    assert '"443:443"' in compose_text

    caddy_text = caddy_path.read_text(encoding="utf-8")
    assert "Strict-Transport-Security" in caddy_text
    assert "X-Content-Type-Options" in caddy_text
    assert "-Server" in caddy_text
    assert "Bearer {$COLLECTOR_BUNDLE_TOKEN}" in caddy_text
    assert "/status.json" in caddy_text
    assert "/bundles/*" in caddy_text
    assert "route {" in caddy_text
    assert caddy_text.index("@missing_or_bad_token") < caddy_text.index("file_server {")

    readme_text = readme_path.read_text(encoding="utf-8")
    for required_section in (
        "ufw allow 443/tcp",
        "/etc/pantheon-collector/author_hmac.salt",
        "docker compose up -d",
        "systemctl enable",
        "/var/lib/pantheon-collector/library/books",
    ):
        assert required_section in readme_text, f"README missing install step: {required_section}"

    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    assert len(config.sources) >= 18


def test_documented_source_timers_match_enabled_policy_cadences() -> None:
    config = load_collector_config(DEFAULT_POLICY_PATH, env={})
    enabled = {sid: source for sid, source in config.sources.items() if source.enabled}
    faster = {sid for sid, source in enabled.items() if source.cadence_seconds < 21600}
    timer_intervals = {
        "pantheon-collector-hourly": ("*-*-* *:15:00", 3600),
        "pantheon-collector": ("*-*-* 00/6:15:00", 21600),
    }
    for template, (calendar, _) in timer_intervals.items():
        unit = configparser.ConfigParser(interpolation=None)
        assert unit.read(COLLECTOR_DIR / "systemd" / f"{template}@.timer")
        assert unit["Timer"]["OnCalendar"] == calendar
        assert unit["Timer"]["Unit"] == "pantheon-collector@%i.service"
        assert unit["Timer"].getboolean("Persistent")
        assert unit["Install"]["WantedBy"] == "timers.target"
        if template == "pantheon-collector-hourly":
            assert unit["Timer"]["RandomizedDelaySec"] == "0"
            assert unit["Timer"]["AccuracySec"] == "1s"

    readme = (COLLECTOR_DIR / "README.md").read_text(encoding="utf-8")
    step = readme.split("### Step 2.5", 1)[1].split("### Step 2.6", 1)[0]
    commands = step.split("```bash\n", 1)[1].split("```", 1)[0]
    # Execute the actual documented loops with sudo replaced by a logger: no
    # systemctl or filesystem command reaches the host, even on a root runner.
    result = subprocess.run(
        ["bash", "-euc", 'sudo() { printf "%s\\n" "$*"; }\n' + commands],
        cwd=COLLECTOR_DIR, check=True, capture_output=True, text=True, timeout=10,
    )
    active = {sid: set(timer_intervals) for sid in enabled}
    scheduled: dict[str, str] = {}
    for line in result.stdout.splitlines():
        args = shlex.split(line)
        if args[:1] != ["systemctl"] or len(args) != 4:
            continue
        match = re.fullmatch(r"(pantheon-collector(?:-hourly)?)@(.+)\.timer", args[3])
        if match is None:
            continue  # Prune timer is separate from per-source scheduling.
        template, sid = match.groups()
        assert sid in enabled, f"README schedules disabled or unknown source {sid}"
        assert args[2] == "--now"
        if args[1] == "disable":
            active[sid].discard(template)
        else:
            assert args[1] == "enable"
            assert not active[sid] - {template}, f"Disable alternate timer first for {sid}"
            assert sid not in scheduled, f"README enables multiple timers for {sid}"
            active[sid].add(template)
            scheduled[sid] = template

    assert scheduled.keys() == enabled.keys(), "README must schedule every enabled source"
    assert {sid for sid, timer in scheduled.items() if timer == "pantheon-collector-hourly"} == faster
    for sid, template in scheduled.items():
        assert active[sid] == {template}, f"Expected exactly one active timer for {sid}"
        interval = timer_intervals[template][1]
        assert interval <= enabled[sid].cadence_seconds, f"{sid} needs a faster timer than {template}"


def test_daily_timer_unit_and_corporate_actions_readme() -> None:
    timer_path = COLLECTOR_DIR / "systemd" / "pantheon-collector-daily@.timer"
    service_path = COLLECTOR_DIR / "systemd" / "pantheon-collector@.service"
    assert timer_path.is_file(), "pantheon-collector-daily@.timer must exist"
    assert service_path.is_file(), "pantheon-collector@.service must exist"

    raw_text = timer_path.read_text(encoding="utf-8")
    in_timer_section = False
    on_calendar_values: list[str] = []
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_timer_section = line == "[Timer]"
            continue
        if in_timer_section and "=" in line:
            key, value = line.split("=", 1)
            if key.strip() == "OnCalendar":
                on_calendar_values.append(value.strip())

    assert on_calendar_values == ["*-*-* 10:45:00 UTC"], (
        "pantheon-collector-daily@.timer must define a single daily OnCalendar slot at 10:45:00 UTC "
        f"(18:45 Asia/Taipei), got {on_calendar_values!r}"
    )

    unit = configparser.ConfigParser(interpolation=None, strict=True)
    assert unit.read(timer_path, encoding="utf-8")
    assert unit["Timer"]["OnCalendar"] == "*-*-* 10:45:00 UTC"
    assert unit["Timer"].getboolean("Persistent") is True
    delay_sec = int(unit["Timer"]["RandomizedDelaySec"])
    assert 0 <= delay_sec <= 300, f"RandomizedDelaySec must be <= 300, got {delay_sec}"
    assert unit["Timer"]["Unit"] == "pantheon-collector@%i.service"
    assert unit["Install"]["WantedBy"] == "timers.target"

    readme = (COLLECTOR_DIR / "README.md").read_text(encoding="utf-8")
    assert "enable --now pantheon-collector@collector-tw-corporate-actions.timer" not in readme
    assert "enable --now \"pantheon-collector@collector-tw-corporate-actions.timer\"" not in readme
    corp_section = readme.split("## Taiwan corporate actions", 1)[1]
    corp_flat = re.sub(r"\s+", " ", corp_section)
    assert "systemctl enable --now pantheon-collector-daily@collector-tw-corporate-actions.timer" in corp_section
    assert "pantheon-collector@collector-tw-corporate-actions.timer" in corp_section
    assert re.search(
        r"never\b[^.]*6-hourly[^.]*pantheon-collector@",
        corp_flat,
        flags=re.IGNORECASE,
    ), "Corporate-action README section must explicitly warn never to enable the 6-hourly pantheon-collector@ timer"


def _unit(name: str) -> configparser.ConfigParser:
    unit = configparser.ConfigParser(interpolation=None)
    unit.optionxform = str  # systemd keys are case-sensitive
    assert unit.read(COLLECTOR_DIR / "systemd" / name, encoding="utf-8"), f"missing systemd unit {name}"
    return unit


def _pack_cli_args(root: Path, policy: Path) -> list[str]:
    """The pack unit's own CLI arguments, with the container paths mapped to local ones."""
    command = shlex.split(_unit("pantheon-collector-pack.service")["Service"]["ExecStart"])
    args = command[command.index("collector_stack.cli") + 1:]
    return [{"/app/fetch-policy.json": str(policy), "/data": str(root)}.get(arg, arg) for arg in args]


def test_pack_service_runs_like_prune_at_low_priority_inside_the_container() -> None:
    pack = _unit("pantheon-collector-pack.service")
    prune = _unit("pantheon-collector-prune.service")
    for key in ("Type", "WorkingDirectory", "User", "Group", "NoNewPrivileges"):
        assert pack["Service"][key] == prune["Service"][key]
    assert pack["Service"]["Type"] == "oneshot"
    assert pack["Unit"]["Requires"] == prune["Unit"]["Requires"] == "docker.service"

    # dockerd starts the container, so Nice=/IOSchedulingClass= would only reach the docker client.
    # The priority has to wrap the image's own entrypoint.
    dockerfile = (COLLECTOR_DIR / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = json.loads(re.search(r"^ENTRYPOINT (\[.*\])$", dockerfile, flags=re.MULTILINE).group(1))
    assert shlex.split(pack["Service"]["ExecStart"]) == [
        "/usr/bin/docker", "compose", "run", "--rm", "--entrypoint", "nice", "collector-worker",
        "-n", "19", "ionice", "-c", "3", *entrypoint,
        "--policy-file", "/app/fetch-policy.json", "--root-dir", "/data",
        "pack-bundles", "--max-bundles", "200", "--max-seconds", "3600",
    ]


def test_pack_timer_is_daily_after_prune() -> None:
    pack = _unit("pantheon-collector-pack.timer")
    prune = _unit("pantheon-collector-prune.timer")

    def daily_seconds(calendar: str) -> int:
        # Same form for both, without a time zone: the two run on the same host clock.
        match = re.fullmatch(r"\*-\*-\* (\d\d):(\d\d):(\d\d)", calendar)
        assert match, f"expected one daily slot, got {calendar!r}"
        hours, minutes, seconds = map(int, match.groups())
        return hours * 3600 + minutes * 60 + seconds

    assert daily_seconds(pack["Timer"]["OnCalendar"]) > daily_seconds(prune["Timer"]["OnCalendar"])
    assert pack["Timer"]["Unit"] == "pantheon-collector-pack.service"
    assert pack["Timer"].getboolean("Persistent")
    assert pack["Install"]["WantedBy"] == "timers.target"
    # After a reboot both missed runs start together, so the order must also hold between the services.
    after = _unit("pantheon-collector-pack.service")["Unit"]["After"].split()
    assert {"docker.service", "pantheon-collector-prune.service"} <= set(after)


def test_pack_service_caps_reach_the_packer_and_fit_the_systemd_timeout(tmp_path, monkeypatch, capsys) -> None:
    calls: list[dict] = []

    def record(root, **kwargs):
        calls.append(kwargs)
        return PackResult("finished")

    monkeypatch.setattr(cli, "pack_bundles", record)
    monkeypatch.setattr(cli, "_close_capture_reason", lambda root: f"asked for {root}")
    assert cli.main(_pack_cli_args(tmp_path, DEFAULT_POLICY_PATH)) == 0
    [call] = calls
    assert (call["max_bundles"], call["max_seconds"]) == (200, 3600)
    assert call["stop_reason"]() == f"asked for {tmp_path}"  # the existing close-capture guard, no second one
    timeout = int(_unit("pantheon-collector-pack.service")["Service"]["TimeoutStartSec"])
    assert timeout > call["max_seconds"], "systemd must not kill a run that is still inside its own cap"


def test_pack_service_changes_nothing_with_the_committed_policy(tmp_path, monkeypatch, capsys) -> None:
    """Packing stays off until COLLECTOR-MARKET-BUNDLE-PACK-20261222 has wired and verified a raw.zip reader."""
    source = "collector-tw-twse-price-history"
    raw_policy = json.loads(DEFAULT_POLICY_PATH.read_text(encoding="utf-8"))
    assert not {"archive_sources", "archive_after_days", "archive_retention_days"} & raw_policy.keys()
    bundle_dir = BundleWriter(tmp_path / "data").write_bundle(
        policy=load_collector_config(DEFAULT_POLICY_PATH, env={}).get_source(source),
        run_id="run-1", run_date="2026-10-01", status="complete",
        started_at="2026-10-01T08:00:00Z", finished_at="2026-10-01T08:01:00Z",
        items=[CollectedItem(
            item_id="row-1", url="https://example.invalid/x", fetched_at="2026-10-01T08:00:00Z", published_at=None,
            text=None, lang="zh-TW", hashed_author=None, raw_extension="json", raw_bytes=b'{"close": "10.5"}',
        )],
    ).bundle_dir
    # A Sunday, so the close window is not what keeps the bundle loose.
    monkeypatch.setattr(cli, "_utcnow", lambda: datetime(2026, 12, 20, 2, 0, tzinfo=timezone.utc))

    def tree() -> dict[str, tuple[int, bytes]]:
        return {
            str(p.relative_to(tmp_path)): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
            for p in tmp_path.rglob("*")
        }

    before = tree()
    assert cli.main(_pack_cli_args(tmp_path / "data", DEFAULT_POLICY_PATH)) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "disabled"
    assert tree() == before

    # Control: the same command packs this same bundle once a policy lists its source.
    listed = tmp_path / "listed-policy.json"
    listed.write_text(json.dumps({**raw_policy, "archive_sources": [source]}), encoding="utf-8")
    assert cli.main(_pack_cli_args(tmp_path / "data", listed)) == 0
    assert json.loads(capsys.readouterr().out)["packed_count"] == 1
    assert is_packed(bundle_dir)


def test_no_secret_or_real_token_is_committed() -> None:
    secret_patterns = [
        re.compile(r"AIza[0-9A-Za-z_-]{35}"),  # Google API key
        re.compile(r"ya29\.[0-9A-Za-z_-]+"),  # Google OAuth access token
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        re.compile(r"gh[pousr]_[0-9A-Za-z]{36,}"),  # GitHub token
        re.compile(r"sk-[0-9A-Za-z]{32,}"),  # OpenAI/LLM secret key
        re.compile(r'"type"\s*:\s*"service_account"'),  # GCP service account JSON
    ]

    for path in COLLECTOR_DIR.rglob("*"):
        if not path.is_file() or "__pycache__" in path.parts or ".pytest_cache" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pat in secret_patterns:
            assert not pat.search(text), f"Potential secret pattern {pat.pattern!r} found in {path}"
        assert not path.name.endswith(".salt"), f"Real salt file must not be committed: {path}"
        assert path.name != ".env", f".env file must not be committed: {path}"


def test_regime_readme_month_backfill_commands_match_container_entrypoint(capsys):
    from collector_stack.cli import main
    readme = (COLLECTOR_DIR / 'README.md').read_text(encoding='utf-8')
    section = readme.split('## Regime inputs:', 1)[1]
    script = section.split('```bash\n', 1)[1].split('```', 1)[0].replace('\\\n', '')
    commands = [shlex.split(line) for line in script.splitlines() if line.startswith('docker compose')]
    assert len(commands) == 3
    for command in commands:
        args = command[command.index('collector-worker') + 1:]
        assert args[0] == '--root-dir'  # Python/module already supplied by image ENTRYPOINT.
        if '--dry-run' not in args:
            args.append('--dry-run')
        assert main(args) == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan['first_date'] == '2012-01' and plan['min_interval_seconds'] >= 5
