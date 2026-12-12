#!/bin/sh
# usage: run.sh <source-tree> <store-dir> <mode> <log> ; one throwaway 768 MiB container, no network, read-only mounts.
here=$(cd "$(dirname "$0")" && pwd)
name="rc3-ac1-$3-$$"
timeout 420 docker run --name "$name" --memory 768m --memory-swap 768m --network none \
  -v "$1":/workspace:ro -v "$2":/store:ro -v "$here":/repro:ro -w /workspace \
  -e CARD_DELAY="${CARD_DELAY:-0}" -e RUNS="${RUNS:-0}" -e ROW_BYTES="${ROW_BYTES:-0}" "${IMAGE:-rc3-ac1-repro:local}" python /repro/driver.py "$3" > "$4" 2>&1
rc=$?
echo "{\"exit_code\": $rc, \"oom_killed\": $(docker inspect -f '{{.State.OOMKilled}}' "$name")}" >> "$4"
docker rm -f "$name" >/dev/null
tail -n 1 "$4"
