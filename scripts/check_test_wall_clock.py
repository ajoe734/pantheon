#!/usr/bin/env python3
"""Fail when a test asserts on measured real elapsed time or CPU time.

Rule (stated once in docs/operations/test-wall-clock-baseline/README.md): a test
must not assert on a real clock read. This check reads test sources with ``ast``
(never imports or runs them) and flags ``assert`` statements and unittest
``assertX`` calls whose operands use a real clock read directly, through a local
name, or through a same-module helper that returns a value derived from one.

The file set is the one scripts/ci_test_inventory.py defines: tracked test files
minus the exemptions in docs/operations/ci-test-inventory.json.

Existing violations are listed in docs/operations/test-wall-clock-baseline/<area>.json
(tooling, bff, source-data, other). An entry is keyed by path and function
qualified name with a count. The check fails on a flagged assertion that is not
in the baseline or exceeds its count, and on a stale entry (count higher than
found, or a file or function that is gone), so the baseline only shrinks. CI
never rewrites it; `generate` is a manual command.

Usage:
  python3 scripts/check_test_wall_clock.py check
  python3 scripts/check_test_wall_clock.py report      # JSON of flagged assertions
  python3 scripts/check_test_wall_clock.py generate    # manual: rewrite baseline files
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:  # run as a script or imported as scripts.check_test_wall_clock
    from scripts import ci_test_inventory as inv
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import ci_test_inventory as inv  # type: ignore

BASELINE_DIR = "docs/operations/test-wall-clock-baseline"
README = f"{BASELINE_DIR}/README.md"
SCHEMA_VERSION = 1

# One fixed table: first matching prefix wins; everything else is "other".
AREA_PREFIXES: tuple[tuple[str, str], ...] = (
    ("services/control-plane/bff/", "bff"),
    (".orchestrator/", "tooling"),
    ("scripts/", "tooling"),
    ("services/source_ingestion/", "source-data"),
    ("services/telemetry/", "source-data"),
    ("services/search/", "source-data"),
    ("services/memory/", "source-data"),
    ("services/knowledge/", "source-data"),
    ("services/incidents/", "source-data"),
    ("services/registry/", "source-data"),
    ("services/loop-control/", "source-data"),
    ("services/foundation/", "source-data"),
    ("services/reconciliation-drift/", "source-data"),
)
AREAS = ("tooling", "bff", "source-data", "other")
SWEEP_TASKS = {
    "tooling": "TEST-WALL-CLOCK-SWEEP-TOOLING-20261209",
    "bff": "TEST-WALL-CLOCK-SWEEP-BFF-20261209",
    "source-data": "TEST-WALL-CLOCK-SWEEP-SOURCE-DATA-20261209",
    "other": "TEST-WALL-CLOCK-SWEEP-SERVICES-20261209",
}

CLOCK_FUNCS = {
    "monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "time", "time_ns",
    "process_time", "process_time_ns", "thread_time", "thread_time_ns",
}
CLOCK_MODULES = {"time"}
DATETIME_FUNCS = {"now", "utcnow"}
# Names that stand for "the datetime class" or "the event loop" when called on.
LOOP_CALLS = {"get_running_loop", "get_event_loop", "new_event_loop"}


# Cheap text prefilter: a source with none of these cannot contain a clock read.
_CLOCK_HINT = re.compile(r"monotonic|perf_counter|process_time|thread_time|time_ns|\btime\b|utcnow|\.now\(")


_DURATION_KEY = re.compile(r"(_ms|_s|_sec|_secs|_seconds|elapsed|latency|duration|took|wall|cpu)$|^(ms|elapsed|latency|duration|took|wall)", re.I)


_TIMING_CONTAINER = re.compile(r"(duration|elapsed|timing|latenc|took)", re.I)


class _Module:
    """Clock-name resolution for one module: what `time`, `datetime`, ... mean."""

    def __init__(self, tree: ast.Module):
        self.time_mods: set[str] = set()          # names bound to the time module
        self.clock_names: set[str] = set()        # names imported from time
        self.datetime_mods: set[str] = set()      # names bound to the datetime module
        self.datetime_classes: set[str] = set()   # names bound to datetime.datetime
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name == "time":
                        self.time_mods.add(a.asname or "time")
                    elif a.name == "datetime":
                        self.datetime_mods.add(a.asname or "datetime")
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                if node.module == "time":
                    for a in node.names:
                        if a.name in CLOCK_FUNCS:
                            self.clock_names.add(a.asname or a.name)
                elif node.module == "datetime":
                    for a in node.names:
                        if a.name == "datetime":
                            self.datetime_classes.add(a.asname or "datetime")

    def is_clock_call(self, call: ast.Call) -> bool:
        f = call.func
        if isinstance(f, ast.Name):
            return f.id in self.clock_names
        if not isinstance(f, ast.Attribute):
            return False
        base = f.value
        if f.attr in CLOCK_FUNCS and isinstance(base, ast.Name) and base.id in self.time_mods:
            return True
        if f.attr in DATETIME_FUNCS:
            if isinstance(base, ast.Name) and base.id in self.datetime_classes:
                return True
            if (isinstance(base, ast.Attribute) and base.attr == "datetime"
                    and isinstance(base.value, ast.Name) and base.value.id in self.datetime_mods):
                return True
        if f.attr == "time" and not call.args:  # event-loop time
            if isinstance(base, ast.Name) and re.search(r"loop", base.id, re.I):
                return True
            if isinstance(base, ast.Attribute) and re.search(r"loop", base.attr, re.I):
                return True
            if isinstance(base, ast.Call):
                bf = base.func
                name = bf.attr if isinstance(bf, ast.Attribute) else getattr(bf, "id", "")
                if name in LOOP_CALLS:
                    return True
        return False


def _dotted(node: ast.AST) -> str | None:
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def _patches_clock(own_nodes, mod: "_Module") -> bool:
    """True when the scope patches the real ``time`` module clock.

    Only a patch whose *target* is the time module counts: ``setattr(time, "monotonic", f)``,
    ``setattr(pkg.time, "monotonic", f)``, ``patch("time.monotonic")``,
    ``patch("pkg.mod.time.monotonic")``. Patching ``time`` on some other object, or
    putting a clock in the replacement value, leaves real clock reads real.
    """
    str_form = re.compile(r"(^|\.)time\.(%s)$" % "|".join(sorted(CLOCK_FUNCS)))
    for node in own_nodes:
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        fname = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
        if fname not in {"setattr", "patch", "object"} or not node.args:
            continue
        first = node.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            if str_form.search(first.value):
                return True
            continue
        if len(node.args) < 2:
            continue
        name = node.args[1]
        if not (isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value in CLOCK_FUNCS):
            continue
        d = _dotted(first)
        if d and (d in mod.time_mods or d.endswith(".time")):
            return True
    return False


class _Scope:
    def __init__(self, qual: str, node: ast.AST, patched: bool):
        self.qual = qual
        self.node = node
        self.patched = patched


def _walk_scopes(tree: ast.Module):
    """Yield (qualname, node) for the module and every function; qualname uses dots."""
    yield "<module>", tree

    def rec(body, prefix):
        for n in body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q = f"{prefix}{n.name}"
                yield q, n
                yield from rec(n.body, q + ".")
            elif isinstance(n, ast.ClassDef):
                yield from rec(n.body, f"{prefix}{n.name}.")
            else:
                for field in ("body", "orelse", "finalbody", "handlers"):
                    sub = getattr(n, field, None)
                    if isinstance(sub, list):
                        yield from rec([s for s in sub if isinstance(s, ast.stmt) or isinstance(s, ast.ExceptHandler)], prefix)
    yield from rec(tree.body, "")


def _own_nodes(scope_node: ast.AST):
    """Nodes belonging to this scope, not descending into nested defs or classes."""
    stack = list(ast.iter_child_nodes(scope_node))
    while stack:
        n = stack.pop()
        yield n
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(n))


def _target_names(t: ast.AST) -> list[str]:
    if isinstance(t, ast.Name):
        return [t.id]
    if isinstance(t, ast.Attribute):
        d = _dotted(t)
        return [d] if d else []
    if isinstance(t, ast.Subscript):
        # row["k"] = x records into a mapping: it does not make the mapping a measurement
        if isinstance(t.slice, ast.Constant) and isinstance(t.slice.value, str):
            return []
        return _target_names(t.value)
    if isinstance(t, (ast.Tuple, ast.List)):
        out: list[str] = []
        for e in t.elts:
            out += _target_names(e)
        return out
    if isinstance(t, ast.Starred):
        return _target_names(t.value)
    return []


class _Analyzer:
    def __init__(self, tree: ast.Module):
        self.mod = _Module(tree)
        self.tree = tree
        self.scopes = list(_walk_scopes(tree))
        self.owns = {q: list(_own_nodes(n)) for q, n in self.scopes}
        own_patch = {q: _patches_clock(self.owns[q], self.mod) for q, _ in self.scopes if q != "<module>"}
        self.patched = {"<module>": False}
        for q, _ in self.scopes:
            if q != "<module>":
                parts = q.split(".")
                self.patched[q] = any(own_patch.get(".".join(parts[:i]), False) for i in range(1, len(parts) + 1))
        self.helpers: set[str] = set()      # short names of same-module functions returning a clock value
        self.self_attrs: set[str] = set()   # tainted self.* attributes (module wide)
        self.module_names: set[str] = set()  # tainted module-level names
        self.helper_tuple: dict[str, set[int]] = {}  # helpers returning a tuple: tainted positions
        self.dict_names: set[str] = set()    # names assigned a dict literal
        self.list_pos: dict[str, set[int]] = {}  # list name -> tainted tuple positions of what was appended
        self.free_taint: dict[str, set[str]] = {}  # enclosing scope -> free names tainted by nested scopes

    # Calls that pass a clock value through (arithmetic-like); every other call
    # yields a clock value only through a same-module helper that returns one.
    _PASS_THROUGH = {
        "round", "abs", "max", "min", "float", "int", "sum", "sorted", "list", "tuple", "set",
        "total_seconds", "timestamp", "median", "mean", "fmean", "percentile", "quantile",
        "all", "any",
    }
    _ASYNC_PASS = {"asyncio.run", "asyncio.wait_for", "asyncio.gather", "asyncio.ensure_future",
                   "asyncio.shield", "run", "wait_for", "gather", "run_until_complete"}

    def _unwrap(self, expr: ast.AST) -> ast.AST:
        """Strip `await x` and asyncio.run(x) / loop.run_until_complete(x) wrappers."""
        while True:
            if isinstance(expr, ast.Await):
                expr = expr.value
            elif (isinstance(expr, ast.Call) and len(expr.args) >= 1
                  and (_dotted(expr.func) or "") in {"asyncio.run", "asyncio.wait_for", "wait_for"}
                  or isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
                  and expr.func.attr == "run_until_complete" and expr.args):
                expr = expr.args[0]
            else:
                return expr

    def _expr_tainted(self, expr: ast.AST, tainted: set[str], scope_patched: bool) -> bool:
        """True when expr is a scalar (or list of scalars) derived from a real clock read.

        A clock value inside a dict literal, an f-string or a call argument to an
        unrelated function (a token expiry, a log line) does not make the result a
        measurement, so it does not propagate.
        """
        t = self._expr_tainted
        if isinstance(expr, ast.Await):
            return t(expr.value, tainted, scope_patched)
        if isinstance(expr, ast.Call):
            dn = _dotted(expr.func) or ""
            if dn in self._ASYNC_PASS and any(t(a, tainted, scope_patched) for a in expr.args):
                return True
            if isinstance(expr.func, ast.Attribute) and expr.func.attr == "run_until_complete" and any(
                    t(a, tainted, scope_patched) for a in expr.args):
                return True
            if not scope_patched and self.mod.is_clock_call(expr):
                return True
            f = expr.func
            short = f.id if isinstance(f, ast.Name) else (
                f.attr if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name)
                and f.value.id in {"self", "cls"} else None)
            if short and short in self.helpers:
                return True
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if name in {"all", "any"} and expr.args and isinstance(expr.args[0], (ast.GeneratorExp, ast.ListComp)):
                comp = expr.args[0]  # a bool of the element, not of the iterable
                inner = set(tainted)
                for g in comp.generators:
                    if not t(g.iter, tainted, scope_patched):
                        continue
                    if isinstance(g.target, (ast.Tuple, ast.List)):
                        pos = self.list_pos.get(_dotted(g.iter) or "")
                        for i, te in enumerate(g.target.elts):
                            if pos is None or i in pos:
                                inner.update(_target_names(te))
                    else:
                        inner.update(_target_names(g.target))
                return t(comp.elt, inner, scope_patched)
            if name in self._PASS_THROUGH:
                if any(t(a, tainted, scope_patched) for a in expr.args):
                    return True
                if isinstance(f, ast.Attribute) and t(f.value, tainted, scope_patched):
                    return True
            return False
        if isinstance(expr, ast.Name):
            return expr.id in tainted
        if isinstance(expr, ast.Attribute):
            d = _dotted(expr)
            if d is not None:
                if d in tainted or (d.startswith("self.") and d in self.self_attrs):
                    return True
            return expr.attr in {"seconds", "microseconds"} and t(expr.value, tainted, scope_patched)
        if isinstance(expr, ast.BinOp):
            return t(expr.left, tainted, scope_patched) or t(expr.right, tainted, scope_patched)
        if isinstance(expr, ast.UnaryOp):
            return t(expr.operand, tainted, scope_patched)
        if isinstance(expr, ast.Compare):
            return t(expr.left, tainted, scope_patched) or any(t(c, tainted, scope_patched) for c in expr.comparators)
        if isinstance(expr, ast.BoolOp):
            return any(t(v, tainted, scope_patched) for v in expr.values)
        if isinstance(expr, ast.IfExp):
            return t(expr.body, tainted, scope_patched) or t(expr.orelse, tainted, scope_patched)
        if isinstance(expr, ast.Subscript):
            sl = expr.slice
            base = _dotted(expr.value) or ""
            if _TIMING_CONTAINER.search(base.rsplit(".", 1)[-1]) and t(expr.value, tainted, scope_patched):
                return True  # durations["obtain"]: the container is named for timings
            if isinstance(expr.value, ast.Call):  # helper()[i] on a tuple-returning helper
                f = expr.value.func
                short = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else None)
                pos = self.helper_tuple.get(short or "")
                if pos is not None and isinstance(sl, ast.Constant) and isinstance(sl.value, int):
                    return sl.value in pos
            if isinstance(sl, ast.Constant) and isinstance(sl.value, str) and not _DURATION_KEY.search(sl.value):
                return False  # a non-duration field of a mapping that also holds timings
            return t(expr.value, tainted, scope_patched)
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return any(t(e, tainted, scope_patched) for e in expr.elts)
        if isinstance(expr, (ast.ListComp, ast.GeneratorExp, ast.SetComp)):
            return t(expr.elt, tainted, scope_patched) or any(t(g.iter, tainted, scope_patched) for g in expr.generators)
        if isinstance(expr, ast.Starred):
            return t(expr.value, tainted, scope_patched)
        if isinstance(expr, ast.Dict):
            # only entries whose key names a duration: {"median_ms": ...} yes, {"exp": ...} no
            return any(
                isinstance(k, ast.Constant) and isinstance(k.value, str) and _DURATION_KEY.search(k.value)
                and t(v, tainted, scope_patched)
                for k, v in zip(expr.keys, expr.values)
            )
        return False

    def _unpack(self, target: ast.AST, value: ast.AST):
        """Elementwise (target, taint-test) pairs for `a, b = x, y` and `a, b = tuple_helper()`; else None."""
        if not isinstance(target, (ast.Tuple, ast.List)):
            return None
        value = self._unwrap(value)
        if isinstance(value, ast.Call) and (_dotted(value.func) or "") == "asyncio.gather":
            value = ast.Tuple(elts=[self._unwrap(a) for a in value.args], ctx=ast.Load())
        if (isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts)
                and not any(isinstance(e, ast.Starred) for e in target.elts + value.elts)):
            return [(te, (lambda tn, pa, ve=ve: self._expr_tainted(ve, tn, pa))) for te, ve in zip(target.elts, value.elts)]
        if isinstance(value, ast.Call):
            f = value.func
            sh = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            pos = self.helper_tuple.get(sh)
            if pos is not None and sh not in self.helpers:
                return [(te, (lambda tn, pa, i=i: i in pos)) for i, te in enumerate(target.elts)]
        return None

    def _scope_taint(self, qual: str, own: list) -> set[str]:
        patched = self.patched.get(qual, False)
        tainted = set(self.module_names) if qual != "<module>" else set()
        # A nested function that records a clock value into a free variable of this
        # scope (durations[name] = time.monotonic() - start) taints that variable here.
        tainted |= self.free_taint.get(qual, set())
        own = [n for n in own if isinstance(n, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For, ast.AsyncFor))
               or (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute))]
        changed = True
        while changed:
            changed = False
            for n in own:
                targets: list[str] = []
                value = None
                if isinstance(n, ast.Assign):
                    value = n.value
                    if isinstance(value, ast.Dict):
                        for t in n.targets:
                            self.dict_names.update(_target_names(t))
                    for t in n.targets:
                        pairs = self._unpack(t, value)
                        if pairs is None:
                            targets += _target_names(t)
                            continue
                        for te, taint_fn in pairs:  # elementwise unpacking
                            if taint_fn(tainted, patched):
                                for nm in _target_names(te):
                                    if nm not in tainted:
                                        tainted.add(nm)
                                        changed = True
                elif isinstance(n, (ast.AugAssign, ast.AnnAssign)) and n.value is not None:
                    value = n.value
                    targets = _target_names(n.target)
                    if isinstance(n, ast.AugAssign) and any(t in tainted for t in targets):
                        continue
                elif isinstance(n, ast.NamedExpr):
                    value = n.value
                    targets = _target_names(n.target)
                elif isinstance(n, (ast.For, ast.AsyncFor)):
                    value = n.iter
                    targets = _target_names(n.target)
                elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in {
                    "append", "extend", "add", "insert", "update", "put", "setdefault",
                }:
                    recv = n.func.value
                    while isinstance(recv, ast.Subscript):
                        recv = recv.value
                    d = _dotted(recv)
                    if d and n.func.attr in {"append", "add"} and n.args and isinstance(n.args[0], ast.Tuple):
                        pos = {i for i, e in enumerate(n.args[0].elts) if self._expr_tainted(e, tainted, patched)}
                        if pos:
                            self.list_pos.setdefault(d, set()).update(pos)
                    if d and any(self._expr_tainted(a, tainted, patched) for a in n.args):
                        targets = [d]
                        value = ast.Constant(True)
                        if d not in tainted:
                            tainted.add(d)
                            changed = True
                        continue
                if value is None:
                    continue
                if self._expr_tainted(value, tainted, patched):
                    for t in targets:
                        if t not in tainted:
                            tainted.add(t)
                            changed = True
        return tainted

    def run(self) -> list[tuple[int, str]]:
        """Return [(line, qualname)] for each flagged assertion."""
        funcs = [(q, n) for q, n in self.scopes if not isinstance(n, ast.Module)]
        owns = self.owns
        # Scopes with no statement that can carry taint are skipped in the fixpoint.
        results: dict[str, set[str]] = {}
        results_funcs = {q for q, n in funcs if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for _ in range(4):
            before = (sum(map(len, self.free_taint.values())), len(self.helpers), len(self.self_attrs), len(self.module_names), sum(map(len, self.helper_tuple.values())))
            for q, n in self.scopes:
                tainted = self._scope_taint(q, owns[q])
                results[q] = tainted
                if q != "<module>":
                    local = {x.id for x in owns[q] if isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store)}
                    local |= {a.arg for a in getattr(n, "args").args} if hasattr(n, "args") else set()
                    free = {t for t in tainted if "." not in t and t not in local and t not in self.module_names}
                    if free:
                        parent = q.rsplit(".", 1)[0] if "." in q else "<module>"
                        # class scopes are not variable scopes: walk up to a function
                        while parent != "<module>" and parent not in results_funcs:
                            parent = parent.rsplit(".", 1)[0] if "." in parent else "<module>"
                        self.free_taint.setdefault(parent, set()).update(free)
                if q == "<module>":
                    self.module_names |= {t for t in tainted if "." not in t}
                for t in tainted:
                    if t.startswith("self."):
                        self.self_attrs.add(t)
            for q, n in funcs:
                short = q.rsplit(".", 1)[-1]
                patched = self.patched.get(q, False)
                tainted = results[q]
                for r in owns[q]:
                    if not isinstance(r, ast.Return) or r.value is None:
                        continue
                    if isinstance(r.value, ast.Tuple):
                        pos = {i for i, e in enumerate(r.value.elts) if self._expr_tainted(e, tainted, patched)}
                        if pos:
                            self.helper_tuple.setdefault(short, set()).update(pos)
                    elif self._expr_tainted(r.value, tainted, patched):
                        self.helpers.add(short)
            if before == (sum(map(len, self.free_taint.values())), len(self.helpers), len(self.self_attrs), len(self.module_names), sum(map(len, self.helper_tuple.values()))):
                break
        out: list[tuple[int, str]] = []
        for q, n in self.scopes:
            tainted = results[q]
            patched = self.patched.get(q, False)
            for a in owns[q]:
                operands: list[ast.AST] = []
                if isinstance(a, ast.Assert):
                    operands = [a.test]
                elif (isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute)
                      and re.match(r"assert[A-Z]", a.func.attr)):
                    if a.func.attr in {"assertRaises", "assertWarns", "assertRaisesRegex", "assertLogs"}:
                        continue
                    # Only the compared operands; a trailing message argument is not one.
                    n_ops = 1 if a.func.attr in {"assertTrue", "assertFalse", "assertIsNone", "assertIsNotNone"} else 2
                    operands = list(a.args)[:n_ops]
                if operands and any(self._expr_tainted(o, tainted, patched) for o in operands):
                    out.append((a.lineno, q))
        return sorted(set(out))


def flagged_in_source(source: str) -> list[tuple[int, str]]:
    """Flagged (line, function qualname) pairs for one test source."""
    if not _CLOCK_HINT.search(source) or "assert" not in source:
        return []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    return _Analyzer(tree).run()


def area_of(path: str) -> str:
    for prefix, area in AREA_PREFIXES:
        if path.startswith(prefix):
            return area
    return "other"


def scan_files(root: Path = REPO_ROOT, inventory_rel: str = inv.INVENTORY_PATH) -> list[str]:
    exempt, _ = inv.load_inventory(root, inventory_rel)
    return [t for t in inv.tracked_test_files(root) if t not in exempt]


def scan(root: Path = REPO_ROOT, inventory_rel: str = inv.INVENTORY_PATH) -> dict[tuple[str, str], list[int]]:
    found: dict[tuple[str, str], list[int]] = defaultdict(list)
    for rel in scan_files(root, inventory_rel):
        try:
            src = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "assert" not in src:
            continue
        for line, qual in flagged_in_source(src):
            found[(rel, qual)].append(line)
    return dict(found)


def load_baseline(root: Path = REPO_ROOT, base_rel: str = BASELINE_DIR) -> tuple[dict[tuple[str, str], dict], list[str]]:
    entries: dict[tuple[str, str], dict] = {}
    errors: list[str] = []
    for area in AREAS:
        p = root / base_rel / f"{area}.json"
        if not p.is_file():
            continue  # an empty area has no file
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as exc:
            errors.append(f"{base_rel}/{area}.json: not valid JSON ({exc})")
            continue
        for n, e in enumerate(data.get("entries", [])):
            path, func = e.get("path"), e.get("function")
            where = f"{base_rel}/{area}.json entry #{n}"
            if not path or not func or not isinstance(e.get("count"), int) or e["count"] < 1:
                errors.append(f"{where}: needs path, function and a positive integer count")
                continue
            if area_of(path) != area:
                errors.append(f"{where}: {path} belongs to area {area_of(path)}, not {area}")
            if not str(e.get("sweep_task", "")).strip():
                errors.append(f"{where}: {path}::{func} names no sweep task")
            if e.get("allowed") and not str(e.get("reason", "")).strip():
                errors.append(f"{where}: {path}::{func} is allowed without a reason")
            if (path, func) in entries:
                errors.append(f"{where}: {path}::{func} is listed twice")
            entries[(path, func)] = e
    return entries, errors


def check(root: Path = REPO_ROOT, inventory_rel: str = inv.INVENTORY_PATH, base_rel: str = BASELINE_DIR) -> list[str]:
    found = scan(root, inventory_rel)
    base, errors = load_baseline(root, base_rel)
    tracked = set(scan_files(root, inventory_rel))
    for (path, func), lines in sorted(found.items()):
        e = base.get((path, func))
        have = e["count"] if e else 0
        if len(lines) > have:
            errors.append(
                f"{path}:{lines[0]} in {func}: {len(lines)} assertion(s) use a measured real clock value "
                f"(baseline allows {have}); replace it as {README} describes"
            )
    for (path, func), e in sorted(base.items()):
        lines = found.get((path, func), [])
        if path not in tracked:
            errors.append(f"{path}: baseline entry {func} but the file is gone or exempt; remove the entry ({README})")
        elif not lines:
            errors.append(f"{path}: baseline entry {func} is stale (no flagged assertion left); remove the entry ({README})")
        elif e["count"] > len(lines):
            errors.append(
                f"{path}: baseline entry {func} counts {e['count']} but {len(lines)} found; lower the count ({README})"
            )
    return errors


def generate(root: Path = REPO_ROOT, inventory_rel: str = inv.INVENTORY_PATH, base_rel: str = BASELINE_DIR) -> dict[str, int]:
    found = scan(root, inventory_rel)
    old, _ = load_baseline(root, base_rel)
    by_area: dict[str, list[dict]] = {a: [] for a in AREAS}
    for (path, func), lines in sorted(found.items()):
        area = area_of(path)
        e: dict = {"path": path, "function": func, "count": len(lines), "sweep_task": SWEEP_TASKS[area]}
        prev = old.get((path, func))
        if prev and prev.get("allowed"):
            e["allowed"] = True
            e["reason"] = prev["reason"]
        by_area[area].append(e)
    out_dir = root / base_rel
    out_dir.mkdir(parents=True, exist_ok=True)
    counts = {}
    for area, entries in by_area.items():
        p = out_dir / f"{area}.json"
        counts[area] = len(entries)
        if not entries:
            p.unlink(missing_ok=True)
            continue
        doc = {"schema_version": SCHEMA_VERSION, "area": area, "rule": README, "entries": entries}
        p.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "report", "generate"])
    args = ap.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        if errors:
            print(f"{len(errors)} problem(s); the rule is in {README}", file=sys.stderr)
            return 1
        print("test wall-clock check: ok")
        return 0
    if args.command == "report":
        found = scan()
        rows = [{"path": p, "function": f, "lines": l, "area": area_of(p)} for (p, f), l in sorted(found.items())]
        print(json.dumps(rows, indent=1))
        return 0
    print(json.dumps(generate(), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
