#!/usr/bin/env bash
# Run hourly by pantheon-docker-gc.service.
# 1. Remove containers whose pantheon.disposable.expires-at label (epoch
#    seconds, written by scripts/disposable_container.py) has passed, together
#    with their anonymous volumes. No label, an unreadable value or a future
#    value means the container is kept.
# 2. Remove anonymous volumes that no container uses. Without --all, Docker 23+
#    never prunes a named volume.
# A failed removal does not stop the rest; the exit status reports it.
set -uo pipefail

label=pantheon.disposable.expires-at
now=$(date +%s)
status=0

ids=$(docker ps --all --quiet --no-trunc --filter "label=$label") || status=1
for id in $ids; do
  # A container that exits and removes itself between ps and inspect is not an error.
  expires=$(docker inspect --type container --format "{{index .Config.Labels \"$label\"}}" "$id" 2>/dev/null) || continue
  if [[ ! $expires =~ ^[0-9]{1,12}$ ]]; then
    echo "keep $id: unreadable expiry"
    continue
  fi
  ((10#$expires < now)) || continue
  if docker rm --force --volumes "$id" >/dev/null; then
    echo "removed expired container $id (expired at $expires)"
  else
    echo "failed to remove container $id" >&2
    status=1
  fi
done

docker volume prune --force || status=1
exit "$status"
