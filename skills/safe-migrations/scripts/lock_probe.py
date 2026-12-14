#!/usr/bin/env python3
"""lock_probe.py - run a migration against a throwaway PostgreSQL in Docker and
report, for every statement, the table locks it took, whether it rewrote the
table, how long it ran and whether it failed.

Static rules say what *should* happen; this shows what *does* happen on the
exact PostgreSQL version you target, with data shaped like yours.

Usage:
  lock_probe.py migration.sql [--setup schema_and_seed.sql] [--pg-version 16]
                [--format text|json] [--keep]

--setup   SQL run before the migration: create the tables the migration
          touches and seed rows (e.g. INSERT ... SELECT FROM generate_series(1, 1000000))
          so that rewrites and scans show up in the timings.

How it works: the migration runs in one session inside a transaction, so the
locks each statement takes are still held and visible in pg_locks right after
it. Statements that cannot run in a transaction (CONCURRENTLY, VACUUM, ...)
are run on their own; their locks cannot be observed, so the documented lock is
reported instead. A change of relfilenode means the table was rewritten.

Requires: docker. No Python dependencies.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lint_migration import split_statements  # noqa: E402

IMPACT = {
    "AccessShareLock": "blocks only ACCESS EXCLUSIVE (normal SELECT)",
    "RowShareLock": "blocks EXCLUSIVE / ACCESS EXCLUSIVE",
    "RowExclusiveLock": "normal INSERT/UPDATE/DELETE lock",
    "ShareUpdateExclusiveLock": "blocks other DDL/VACUUM; reads and writes continue",
    "ShareLock": "BLOCKS WRITES (reads continue)",
    "ShareRowExclusiveLock": "BLOCKS WRITES (reads continue)",
    "ExclusiveLock": "BLOCKS WRITES (plain reads continue)",
    "AccessExclusiveLock": "BLOCKS READS AND WRITES",
}
STRENGTH = ["AccessShareLock", "RowShareLock", "RowExclusiveLock", "ShareUpdateExclusiveLock",
            "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock", "AccessExclusiveLock"]

NON_TX = re.compile(r"\bCONCURRENTLY\b|^VACUUM\b|^(CREATE|DROP)\s+DATABASE\b|^ALTER\s+SYSTEM\b", re.I)
TX_CTRL = re.compile(r"^(BEGIN|START\s+TRANSACTION|COMMIT|END|ROLLBACK|ABORT)\b", re.I)
LOCK_TIMEOUT = re.compile(r"^SET\s+(SESSION\s+|LOCAL\s+)?(LOCK_TIMEOUT|STATEMENT_TIMEOUT)\b", re.I)

LOCKS_Q = ("SELECT '@@LOCK', c.relname, c.relkind, l.mode FROM pg_locks l "
           "JOIN pg_class c ON c.oid = l.relation WHERE l.pid = pg_backend_pid() "
           "AND l.locktype = 'relation' AND l.granted "
           "AND c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r','p','m');")
NODES_Q = ("SELECT '@@NODE', relname, relfilenode FROM pg_class "
           "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r','p','m');")


def sh(args, **kw):
    return subprocess.run(args, capture_output=True, text=True, **kw)


def start_container(pg_version: str) -> str:
    name = f"safe-migrations-probe-{uuid.uuid4().hex[:8]}"
    r = sh(["docker", "run", "-d", "--rm", "--name", name, "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            f"postgres:{pg_version}-alpine"])
    if r.returncode != 0:
        raise RuntimeError(f"docker run failed: {r.stderr.strip()}")
    deadline = time.time() + 90
    while time.time() < deadline:
        logs = sh(["docker", "logs", name]).stderr + sh(["docker", "logs", name]).stdout
        if "PostgreSQL init process complete" in logs and \
                sh(["docker", "exec", name, "pg_isready", "-U", "postgres", "-h", "127.0.0.1"]).returncode == 0:
            return name
        time.sleep(0.5)
    stop_container(name)
    raise RuntimeError("PostgreSQL did not become ready in 90s")


def stop_container(name: str) -> None:
    sh(["docker", "rm", "-f", name])


def psql(name: str, script: str):
    return sh(["docker", "exec", "-i", name, "psql", "-U", "postgres", "-h", "127.0.0.1", "-X", "-q",
               "-v", "ON_ERROR_STOP=1", "-At", "-F", "|", "-f", "-"], input=script)


def build_script(statements) -> str:
    """Each statement runs in its own transaction so that the locks it takes are
    observed in isolation (they are queried just before its COMMIT)."""
    out = ["\\set VERBOSITY terse", NODES_Q.replace("@@NODE", "@@NODE0")]
    for st in statements:
        if TX_CTRL.match(st.clean):
            continue
        text = st.raw.rstrip().rstrip(";")
        non_tx = bool(NON_TX.search(st.clean))
        out.append(f"\\echo @@STMT {st.index}")
        if not non_tx:
            out.append("BEGIN;")
        out.append("\\timing on")
        out.append(text + ";")
        out.append("\\timing off")
        if not non_tx:
            out.append(LOCKS_Q)
            out.append("COMMIT;")
        out.append(NODES_Q)
    return "\n".join(out) + "\n"


def parse(stdout: str, stderr: str, statements):
    by_idx = {st.index: st for st in statements}
    results = []
    cur = None
    prev_nodes = {}
    for line in stdout.splitlines():
        if line.startswith("@@NODE0|"):
            _, rel, node = line.split("|")
            prev_nodes[rel] = node
        elif line.startswith("@@STMT "):
            if cur:
                results.append(cur)
            idx = int(line.split()[1])
            st = by_idx[idx]
            cur = {"index": idx, "line": st.line, "statement": (st.code or st.clean)[:160],
                   "duration_ms": None, "locks": {}, "rewritten": [], "observed": False,
                   "error": None}
        elif line.startswith("Time: ") and cur is not None:
            m = re.match(r"Time: ([\d.]+) ms", line)
            if m:
                cur["duration_ms"] = float(m.group(1))
        elif line.startswith("@@LOCK|") and cur is not None:
            _, rel, _kind, mode = line.split("|")
            cur["observed"] = True
            cur["locks"].setdefault(rel, [])
            if mode not in cur["locks"][rel]:
                cur["locks"][rel].append(mode)
        elif line.startswith("@@NODE|") and cur is not None:
            _, rel, node = line.split("|")
            if rel in prev_nodes and prev_nodes[rel] != node:
                cur["rewritten"].append(rel)
            prev_nodes[rel] = node
    if cur:
        results.append(cur)
    # psql stops at the first error: attach it to the last statement started
    err = "\n".join(l for l in stderr.splitlines() if "ERROR" in l or "FATAL" in l)
    if err and results:
        results[-1]["error"] = re.sub(r"^psql:<stdin>:\d+:\s*", "", err.strip())
    for r in results:
        st = by_idx[r["index"]]
        r["strongest"] = {rel: strongest(m) for rel, m in r["locks"].items()}
        if not r["observed"] and not r["error"] and NON_TX.search(st.clean):
            r["note"] = ("ran outside a transaction: lock not observable "
                         "(CONCURRENTLY and VACUUM take SHARE UPDATE EXCLUSIVE: reads and writes continue)")
        elif LOCK_TIMEOUT.match(st.clean):
            r["note"] = "timeout setting"
    return results


def strongest(modes):
    return max(modes, key=lambda m: STRENGTH.index(m) if m in STRENGTH else -1)


def format_text(results, pg_version, wrapped: bool) -> str:
    out = [f"Lock probe on postgres:{pg_version}-alpine "
           "(each statement observed in its own transaction)", ""]
    for r in results:
        out.append(f"#{r['index']} (line {r['line']}): {r['statement']}")
        if r["error"]:
            out.append(f"    FAILED: {r['error']}")
        if r["duration_ms"] is not None:
            out.append(f"    time: {r['duration_ms']:.1f} ms")
        for rel, m in r["strongest"].items():
            out.append(f"    lock: {rel}: {m} -> {IMPACT.get(m, '')}")
        if r["rewritten"]:
            out.append(f"    REWRITE: {', '.join(r['rewritten'])} (relfilenode changed: the whole table was copied)")
        if r.get("note"):
            out.append(f"    note: {r['note']}")
        out.append("")
    out.append("Summary:")
    ae = [f"{rel} (#{r['index']}, {r['duration_ms'] or 0:.0f} ms)" for r in results
          for rel, m in r["strongest"].items() if m == "AccessExclusiveLock"]
    wb = [f"{rel} (#{r['index']}, {r['duration_ms'] or 0:.0f} ms)" for r in results
          for rel, m in r["strongest"].items()
          if m in ("ShareLock", "ShareRowExclusiveLock", "ExclusiveLock")]
    out.append("  blocks reads+writes (ACCESS EXCLUSIVE): " + (", ".join(ae) or "none"))
    out.append("  blocks writes: " + (", ".join(wb) or "none"))
    rw = [f"{rel} (#{r['index']})" for r in results for rel in r["rewritten"]]
    out.append("  table rewrites: " + (", ".join(rw) or "none"))
    failed = [r for r in results if r["error"]]
    out.append("  failed: " + (f"#{failed[0]['index']} (later statements did not run)" if failed else "no"))
    if wrapped:
        held = {}
        total = 0.0
        for r in results:
            total += r["duration_ms"] or 0
            for rel, m in r["strongest"].items():
                if rel not in held or STRENGTH.index(m) > STRENGTH.index(held[rel][0]):
                    held[rel] = (m, r["index"], total - (r["duration_ms"] or 0))
        lines = [f"{rel}: {m} from #{i} until COMMIT (~{total - t0:.0f} ms + network/app time)"
                 for rel, (m, i, t0) in held.items()
                 if m in ("AccessExclusiveLock", "ShareLock", "ShareRowExclusiveLock", "ExclusiveLock")]
        if lines:
            out.append("  if the whole file runs in ONE transaction (most migration tools), locks accumulate:")
            out += [f"    {l}" for l in lines]
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Observe the locks a migration takes on a real PostgreSQL (Docker).")
    p.add_argument("migration")
    p.add_argument("--setup", help="SQL to run first (schema + seed data)")
    p.add_argument("--pg-version", default="16")
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.add_argument("--keep", action="store_true", help="keep the container running (prints its name)")
    p.add_argument("--transaction", choices=["wrapped", "none"], default="wrapped",
                   help="how your runner executes the file, for the cumulative-lock summary (default wrapped)")
    a = p.parse_args(argv)

    if sh(["docker", "version", "--format", "{{.Server.Version}}"]).returncode != 0:
        print("error: docker is not available (is the daemon running?)", file=sys.stderr)
        return 2
    try:
        migration = open(a.migration, encoding="utf-8").read()
        setup = open(a.setup, encoding="utf-8").read() if a.setup else ""
    except OSError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    statements = split_statements(migration)
    name = start_container(a.pg_version)
    try:
        if setup:
            r = psql(name, setup)
            if r.returncode != 0:
                print(f"error: setup failed:\n{r.stderr}", file=sys.stderr)
                return 2
        r = psql(name, build_script(statements))
        results = parse(r.stdout, r.stderr, statements)
    finally:
        if a.keep:
            print(f"container kept: {name}", file=sys.stderr)
        else:
            stop_container(name)

    if a.format == "json":
        print(json.dumps({"pg_version": a.pg_version, "statements": results}, indent=2))
    else:
        print(format_text(results, a.pg_version, a.transaction == "wrapped"))
    return 1 if any(x["error"] for x in results) else 0


if __name__ == "__main__":
    sys.exit(main())
