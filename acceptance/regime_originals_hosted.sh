#!/usr/bin/env bash
# Capture the regime originals on the dev VM and check them there (acceptance/README.md).
#
#   ACCEPTANCE_TENANT_ID=tenant-dev ACCEPTANCE_SESSION=YYYY-MM-DD bash acceptance/regime_originals_hosted.sh
#
# Transport: scripts/dev_vm_ssh.sh exec (credentials prepared by the caller). Identities: the existing
# viewer dev-login, and ACCEPTANCE_REGISTRY_URL/TOKEN only when the caller already has them; none is
# created, minted or borrowed. Nothing calls evaluate or changes a service or a saved file. Raw records
# stay in a umask 077 temp directory on the host, removed on exit; stdout is one JSON summary of counts,
# hashes, versions and fixed codes. Exit 0 only when that summary's verdict is "passed".
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export TENANT="${ACCEPTANCE_TENANT_ID:-tenant-dev}"
export SESSION="${ACCEPTANCE_SESSION:-}"
if [[ -z "$SESSION" ]]; then
  SESSION="$(cd "$script_dir/.." && python3 -c 'from datetime import datetime, timezone
from acceptance.persona_day import cycle_day
print(cycle_day(datetime.now(timezone.utc)))')"
fi

assemble() {  # <transport exit> <host lines file>
  python3 -I - "$1" "$2" <<'PY'
import json, os, re, sys

transport, path = int(sys.argv[1]), sys.argv[2]
tenant, session = os.environ["TENANT"], os.environ["SESSION"]
seen, gaps = {}, set()
for line in open(path, encoding="utf-8", errors="replace"):
    parts = line.rstrip("\n").split(" ", 2)
    if len(parts) != 3 or parts[0] != "RGM":
        continue  # anything else the host printed is dropped, never echoed
    kind, value = parts[1], parts[2]
    if kind == "gap" and re.fullmatch(r"[a-z_]+\.[a-z_]+", value):
        gaps.add(value)
    elif kind in ("capture", "check", "before", "after"):
        try:
            seen[kind] = json.loads(value)
        except ValueError:
            gaps.add(f"{kind}.unreadable")
    elif kind == "cleanup":
        seen[kind] = value
capture, check = seen.get("capture"), seen.get("check")
if transport == 255:
    gaps.add("host.connection_failed")
elif transport:
    gaps.add("host.run_failed")
if not isinstance(capture, dict):
    gaps.add("capture.not_run")
else:
    gaps.update(capture.get("missing", []))
    if capture.get("session") != session or capture.get("tenant") != tenant:
        gaps.add("capture.wrong_scope")
if not isinstance(check, dict):
    gaps.add("check.not_run")
else:
    gaps.update(f"check.missing.{name}" for name in check.get("missing", []))
    gaps.update(f"check.{reason}" for reason in check.get("reasons", []))
if "before" not in seen or "after" not in seen:
    gaps.add("deployment.unknown")
elif seen["before"] != seen["after"]:
    gaps.add("deployment.changed_during_run")
if seen.get("cleanup") != "ok":
    gaps.add("host.cleanup_unconfirmed")
passed = (not gaps and capture.get("complete") is True
          and check.get("verdict") == "passed" and check.get("exit_code") == 0)
print(json.dumps({"report": "regime-originals-hosted-v1", "tenant": tenant, "session": session,
                  "verdict": "passed" if passed else "not_passed", "gaps": sorted(gaps),
                  "capture": capture, "regime_hosted": check,
                  "deployment": {"before": seen.get("before"), "after": seen.get("after")}}, sort_keys=True))
sys.exit(0 if passed else 1)
PY
}

host_script() {
  local name
  for name in TENANT SESSION PANTHEON_DEPLOY_WORKTREE_ROOT ACCEPTANCE_BFF_URL ACCEPTANCE_VIEWER_CLIENT_ID \
    ACCEPTANCE_VIEWER_CLIENT_SECRET ACCEPTANCE_REGISTRY_URL ACCEPTANCE_REGISTRY_TOKEN; do
    printf 'export %s=%q\n' "$name" "${!name:-}"
  done
  # main is parsed whole before it runs, and reads nothing from the script stream.
  cat <<'HOST'
set -uo pipefail
umask 077

emit() { printf 'RGM %s %s\n' "$1" "$2"; }

compose() { timeout 60s docker compose -p pantheon -f docker-compose.yml "$@"; }

fingerprint() {  # checkout and running images of the services read; empty when any is unreadable
  local out service id image sha
  sha="$(git rev-parse HEAD)" && [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1
  out="{\"checkout_sha\":\"$sha\""
  for service in persona registry operator-bff; do
    id="$(compose ps -q "$service")" && [[ "$id" =~ ^[0-9a-f]+$ ]] || return 1
    image="$(timeout 30s docker inspect -f '{{.Image}}' "$id")" && [[ "$image" =~ ^sha256:[0-9a-f]+$ ]] || return 1
    out+=",\"$service\":{\"container\":\"$id\",\"image\":\"$image\"}"
  done
  printf '%s}' "$out"
}

# One throwaway container of the deployed persona image: it has the checker's code and dependencies.
tool() {  # <network> <args...>
  local network="$1"
  shift
  timeout 100s docker run --rm -i --pull never --name "$container" --network "$network" --read-only \
    --tmpfs /tmp --user "$(id -u):$(id -g)" -v "$work:/work" -w /workspace -e PYTHONDONTWRITEBYTECODE=1 \
    -e ACCEPTANCE_BFF_URL -e ACCEPTANCE_VIEWER_CLIENT_ID -e ACCEPTANCE_VIEWER_CLIENT_SECRET \
    -e ACCEPTANCE_REGISTRY_URL -e ACCEPTANCE_REGISTRY_TOKEN --entrypoint python "$image" "$@"
}

cleanup() {
  timeout 30s docker rm -f "$container" >/dev/null 2>&1
  if rm -rf -- "$work" && [[ ! -e "$work" ]]; then emit cleanup ok; else emit cleanup failed; fi
}

main() {
  local before after report code rc id root
  [[ "$TENANT" =~ ^[a-z0-9][a-z0-9-]{0,63}$ && "$SESSION" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] \
    || { emit gap scope.invalid; return 1; }
  root="${PANTHEON_DEPLOY_WORKTREE_ROOT:-$HOME/pantheon-ci-deploy/managed-deploy-worktrees}"
  cd "$root/dev-root" && [[ -f docker-compose.yml ]] || { emit gap host.compose_dir_missing; return 1; }
  work="$(mktemp -d "${TMPDIR:-/tmp}/regime-originals.XXXXXX")" || { emit gap host.tempdir_failed; return 1; }
  container="$(basename "$work" | tr . -)"
  trap cleanup EXIT
  trap 'exit 1' HUP INT TERM PIPE

  before="$(fingerprint)" || { emit gap host.services_unreadable; return 1; }
  emit before "$before"
  id="$(compose ps -q persona)"
  image="$(timeout 30s docker inspect -f '{{.Image}}' "$id")" || { emit gap host.services_unreadable; return 1; }

  compose cp "persona:/data/bff/regime_originals/$TENANT/$SESSION" "$work/originals" >/dev/null \
    || emit gap originals.copy_failed
  mkdir -p "$work/originals"
  if tool none -I acceptance/regime_capture.py --print-strategy-export >"$work/export.py"; then
    # On failure the unreadable or empty file stays, and capture lists it.
    compose exec -T registry python - "$TENANT" "$SESSION" <"$work/export.py" >"$work/originals/strategies.json" \
      || emit gap strategies.export_failed
  else
    emit gap strategies.export_failed
  fi
  [[ -n "$ACCEPTANCE_REGISTRY_URL" && -n "$ACCEPTANCE_REGISTRY_TOKEN" ]] || emit gap registry.read_identity_missing

  if report="$(tool host -I acceptance/regime_capture.py --tenant "$TENANT" --session "$SESSION" \
    --originals /work/originals --out /work/capture </dev/null)"; then
    emit capture "$report"
    rc=0
    code="$(tool none -m acceptance.regime_hosted /work/capture --tenant "$TENANT" --session "$SESSION" \
      </dev/null)" || rc=$?
    if [[ "$rc" -le 1 && -n "$code" ]]; then emit check "$code"; else emit gap check.failed; fi
  else
    emit gap capture.failed
  fi

  if after="$(fingerprint)"; then emit after "$after"; else emit gap host.services_unreadable; fi
}

# Tool diagnostics can quote records, so none of them leaves the host.
main </dev/null 2>/dev/null
HOST
}

lines="$(mktemp)"
trap 'rm -f -- "$lines"' EXIT
rc=0
host_script | timeout 420s "$script_dir/../scripts/dev_vm_ssh.sh" exec 'bash -s' >"$lines" || rc=$?
assemble "$rc" "$lines"
