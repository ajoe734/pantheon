"""Timing and peak RSS of one evaluation in a fresh process.

  python timing.py CASE            # prints one JSON line: seconds, peak/baseline RSS, numba compile
Run three times per checkout (base, head), one CPU (taskset -c 0), no profiler. numba and cache
settings are untouched; ``first_call_seconds`` of the fresh process includes numba compilation and
``numba_compile_seconds`` is the sum of numba's own dispatcher compile times.
"""
import json
import os
import sys
import threading
import time
from pathlib import Path

import equality as common

compile_times = []
page = os.sysconf("SC_PAGE_SIZE")


def rss():
    return int(Path("/proc/self/statm").read_text().split()[1]) * page


def main(case):
    from numba.core import event

    class _Compile(event.Listener):
        def on_start(self, ev):
            self.t = time.monotonic()

        def on_end(self, ev):
            compile_times.append(time.monotonic() - self.t)

    event.install_listener("numba:compile", _Compile())
    ds, market, _ = common.build()
    base = rss()
    peak = [base]
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak[0] = max(peak[0], rss())
            stop.wait(0.02)

    th = threading.Thread(target=sample, daemon=True)
    th.start()
    t0 = time.monotonic()
    try:
        common.evaluate(case, ds, market)
    finally:
        seconds = time.monotonic() - t0
        stop.set()
        th.join()
    print(json.dumps({"case": case, "seconds": round(seconds, 2), "baseline_rss_mib": round(base / 2**20, 1),
                      "peak_rss_mib": round(peak[0] / 2**20, 1),
                      "increment_mib": round((peak[0] - base) / 2**20, 1),
                      "numba_compile_seconds": round(sum(compile_times), 2),
                      "services_from": __import__("services").__file__}))


main(sys.argv[1])
