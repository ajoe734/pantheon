"""Process-wide exclusion between the two whole-market evaluations that share one worker container.

CARD-GATE-EVALUATION-READY-20261210: the scheduled AlphaTemplate evaluation (a thread of the alpha-replication
worker) and one hypothesis-card gate evaluation each hold a 60-symbol governed dataset in memory. The container
limit is 768 MB, so the two never run at the same time. The weekly batch waits for a card evaluation (it is a
background cycle with hours of slack); a card evaluation never waits: it is deferred, with a named reason and
nothing spent, while a batch runs.
"""
from __future__ import annotations

import threading

MARKET_EVALUATION_LOCK = threading.Lock()
TEMPLATE_BATCH_RUNNING_REASON = "template_evaluation_batch_running"


def memory_refusal(probe=None, increment_bytes: int | None = None) -> str | None:
    """Template search's own memory check, before one whole-market evaluation starts.

    ``process_rss_bytes`` + the 60-symbol evaluation increment must stay within 90% of
    ``container_memory_limit_bytes``; an unreadable RSS or limit refuses too. Returns the named reason
    (``market_evaluation_over_memory:<rss>+<increment>:<limit>``) or ``None`` when the evaluation may start."""
    import os

    from services.research import template_demand_search as tds

    increment = increment_bytes or tds.EVALUATION_MEMORY_INCREMENT_BYTES
    if probe is not None:
        rss, limit = probe()
    else:
        rss = tds.process_rss_bytes()
        limit = tds.container_memory_limit_bytes(
            tds.CGROUP_MEMORY_MAX_PATH,
            os.getenv("ALPHA_REPLICATION_MEMORY_LIMIT_BYTES") or tds.DEFAULT_MEMORY_LIMIT_BYTES)
    if rss is None or limit is None or (rss + increment) * 10 > limit * 9:
        return (f"market_evaluation_over_memory:{'unreadable' if rss is None else rss}+{increment}:"
                f"{'unreadable' if limit is None else limit}")
    return None
