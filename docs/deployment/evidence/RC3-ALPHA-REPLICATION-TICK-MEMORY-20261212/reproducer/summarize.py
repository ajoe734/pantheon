"""Per-stage peaks, outcomes and exit state of one driver.py log."""
import json, sys
for path in sys.argv[1:]:
    peaks, notes, last = {}, [], None
    for line in open(path):
        try:
            row = json.loads(line)
        except ValueError:
            notes.append(line.strip()[:200]); continue
        if "stage" in row:
            last = row
            seen = peaks.setdefault(row["stage"], {})
            for key in ("rss_mib", "cgroup_mib", "anon_mib"):
                seen[key] = max(seen.get(key, 0), row[key])
        else:
            notes.append(line.strip()[:300])
    print("==", path)
    for name, value in peaks.items():
        print(f"  {name}: {value}")
    print("  last sample:", last and {k: last[k] for k in ("stage", "rss_mib", "cgroup_mib")})
    print("  " + "\n  ".join(n for n in notes if "template_step" not in n))
