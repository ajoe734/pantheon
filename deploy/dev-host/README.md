# Development-Host systemd User Units

## GitHub Workflow Dispatch Timers

GitHub Actions `schedule` triggers currently start 7 to 14 hours late or are dropped, so time-sensitive Taiwan market refresh slots are dispatched on time from the development host via systemd user timers (`~/.config/systemd/user/`).

## Dispatch Slots

Every development-host timer that dispatches `.github/workflows/dev-tw-market-refresh.yml` on `ajoe734/pantheon` (`--ref dev`):

| Unit | `OnCalendar` | Equivalent UTC / Asia/Taipei | `Persistent` | Workflow Input / Command | Purpose & Broker Behavior |
| --- | --- | --- | --- | --- | --- |
| `pantheon-tw-refresh-dispatch.timer` (existing host unit) | `Mon..Fri 06:40 UTC` | 06:40Z / 14:40 Taipei | `true` | none (`dev-tw-market-refresh.yml --ref dev`) | Post-close official, TAIFEX, chip, fundamentals + 480 s broker side leg when window open |
| `pantheon-tw-refresh-dispatch.timer` (existing host unit) | `Mon..Fri 07:40 UTC` | 07:40Z / 15:40 Taipei | `true` | none (`dev-tw-market-refresh.yml --ref dev`) | Second afternoon refresh + 480 s broker side leg when window open |
| `pantheon-tw-refresh-dispatch.timer` (existing host unit) | `Mon..Fri 10:50 UTC` | 10:50Z / 18:50 Taipei | `true` | none (`dev-tw-market-refresh.yml --ref dev`) | Post-quiet-window / post-18:00 Taipei refresh + 480 s broker side leg when window open |
| `pantheon-tw-refresh-dispatch.timer` (existing host unit) | `Mon..Sat 07:30 Asia/Taipei` | Sun..Fri 23:30Z / 07:30 Taipei | `true` | none (`dev-tw-market-refresh.yml --ref dev`) | Pre-open prior-close refresh; broker leg skipped (`23:25Z..00:55Z` quiet slot) |
| `pantheon-tw-refresh-dispatch.timer` (existing host unit) | `Mon..Sat 08:25 Asia/Taipei` | Mon..Sat 00:25Z / 08:25 Taipei | `true` | none (`dev-tw-market-refresh.yml --ref dev`) | Pre-open backup refresh; broker leg skipped (`23:25Z..00:55Z` quiet slot) |
| `pantheon-tw-broker-window-dispatch.timer` (`deploy/dev-host/systemd/`) | `Mon..Fri 11:30 UTC` | 11:30Z / 19:30 Taipei | `false` | `-f broker_window=true` | Dedicated whole-market broker window #1 (pre-lease coverage short-circuit, 3900 s admission, up to 3600 s lease wait clamped inside admission cutoff, broker-only 2400 s collect / 2820 s profile / 48 m step + 600 s restore) |
| `pantheon-tw-broker-window-dispatch.timer` (`deploy/dev-host/systemd/`) | `Mon..Fri 13:30 UTC` | 13:30Z / 21:30 Taipei | `false` | `-f broker_window=true` | Dedicated whole-market broker window #2 (same dedicated budgets; resumes from durable cursor) |

`Persistent=false` is mandatory on `pantheon-tw-broker-window-dispatch.timer` so a missed firing (host reboot or downtime) is never replayed late into a quiet/market window or onto another slot.

## Runtime Budget

- **1-for-1 replacement:** Two weekday dispatches (`11:30Z`, `13:30Z`) replace the removed GitHub cron `30 11,13 * * 1-5`.
- **Container & pause ceiling:** At most 4 `source-ingest` recreates and 116 controller-pause minutes per weekday (2 x 48 m broker step + 2 x 10 m restore), matching `SOURCE-BROKER-WHOLE-MARKET-PER-SYMBOL-20261201` (#8175).
- **Provider quota:** FinMind broker requests stay under 2,400/hour inside the shared 6,000/hour account cap.
- **Storage & jobs:** No new persistent writer or recurring job beyond these two systemd unit files; keyed `tw_broker_top` partitions, session cursors, request ledger, and receipts are already registered in `docs/operations/storage-manifest.json`.
- **Lease contention:** When another holder (such as a Dev Root deployment released after the 10:45Z persona quiet window) holds the shared dev environment lease, the broker window waits via the pinned lease CLI's `--wait-seconds` option (capped at 3600 s and clamped so collection + restore still finish before the 23:25Z quiet cutoff). If still busy, it exits 75 with a step summary line naming the holder and the next window resumes from the durable cursor.

## Install (after merge to `dev`)

Run on the development host from a clean `origin/dev` checkout containing the merged commit:

```bash
mkdir -p ~/.config/systemd/user
install -m 0644 \
  deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.service \
  deploy/dev-host/systemd/pantheon-tw-broker-window-dispatch.timer \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pantheon-tw-broker-window-dispatch.timer
systemctl --user list-timers --all 'pantheon-tw-*'
```

## Rollback

```bash
systemctl --user disable --now pantheon-tw-broker-window-dispatch.timer
rm -f \
  ~/.config/systemd/user/pantheon-tw-broker-window-dispatch.timer \
  ~/.config/systemd/user/pantheon-tw-broker-window-dispatch.service
systemctl --user daemon-reload
systemctl --user list-timers --all 'pantheon-tw-*'
```

## Docker Cleanup (`pantheon-docker-gc`)

`pantheon-docker-gc.timer` runs `pantheon-docker-gc.service` hourly (`OnCalendar=hourly`, `RandomizedDelaySec=5min`, `Persistent=true`).

| Step | Deletes | Never deletes |
| --- | --- | --- |
| `docker builder prune -f --max-used-space 20GB` | Build cache above 20 GB | |
| `docker image prune -f` | Dangling images | Images used by a container |
| `docker image prune -a -f --filter until=72h` | Unused images created more than 72 h ago | Images used by a container |
| `reap_disposable_containers.sh`, containers | Containers (running or stopped) whose `pantheon.disposable.expires-at` label has passed, with their anonymous volumes | Containers without that label, with an unreadable value or with a future value; named volumes; networks |
| `reap_disposable_containers.sh`, volumes | Every anonymous volume that no container uses, labelled or not | Named volumes; volumes used by any container, including a stopped one |

An abandoned labelled container stays at most until its expiry plus about one hour.

Start a throwaway container by hand with a purpose and a lifetime in hours (at most 72); everything after them goes to `docker run`:

```bash
python3 scripts/disposable_container.py debug-migration 4 -d -e POSTGRES_PASSWORD=postgres postgres:16-alpine
```

### Install (after merge to `dev`)

Run from a clean `origin/dev` checkout containing the merged commit. The script is copied to a fixed path because the host checkout is not kept current; repeat this step after the script changes.

```bash
mkdir -p ~/.config/systemd/user ~/.local/lib/pantheon
install -m 0755 deploy/dev-host/reap_disposable_containers.sh ~/.local/lib/pantheon/
install -m 0644 \
  deploy/dev-host/systemd/pantheon-docker-gc.service \
  deploy/dev-host/systemd/pantheon-docker-gc.timer \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now pantheon-docker-gc.timer
systemctl --user list-timers --all pantheon-docker-gc.timer
journalctl --user -u pantheon-docker-gc.service -n 50
```

### Uninstall

```bash
systemctl --user disable --now pantheon-docker-gc.timer
rm -f \
  ~/.config/systemd/user/pantheon-docker-gc.timer \
  ~/.config/systemd/user/pantheon-docker-gc.service \
  ~/.local/lib/pantheon/reap_disposable_containers.sh
systemctl --user daemon-reload
```
