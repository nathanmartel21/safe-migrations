#!/usr/bin/env python3
"""lint_migration.py - static safety linter for PostgreSQL migrations.

Reads one or more .sql files (or stdin with "-") and reports statements that
would take dangerous locks, rewrite tables, scan tables under a lock, break
application code that is still running, or fail on a non-empty table.

No dependencies: Python 3.8+ standard library only.

Usage:
  lint_migration.py migration.sql [more.sql ...] [--pg-version 16]
                    [--transaction wrapped|none] [--format text|json|github]
                    [--strict]
  lint_migration.py --list-rules
  lint_migration.py --explain SM008

Exit codes: 0 = no errors, 1 = errors found (or warnings with --strict),
2 = usage or input error.

Suppress a finding by putting a comment in or just before the statement:
  -- safe-migrations: ignore SM001 (table has 40 rows, reviewed by @alice)
  -- safe-migrations: ignore-all
Declare that a file is executed outside a transaction:
  -- safe-migrations: no-transaction
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field, asdict
from typing import Dict, List, Optional, Set, Tuple

# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

RULES: Dict[str, Dict[str, str]] = {
    "SM001": {
        "name": "create-index-non-concurrent",
        "severity": "error",
        "why": "CREATE INDEX takes a SHARE lock: every INSERT/UPDATE/DELETE on the table waits for the whole index build.",
        "fix": "Use CREATE INDEX CONCURRENTLY (outside a transaction block). If it fails, drop the INVALID index and retry.",
        "ref": "recipes.md#create-an-index",
    },
    "SM002": {
        "name": "concurrently-in-transaction",
        "severity": "error",
        "why": "CONCURRENTLY operations cannot run inside a transaction block: the migration will fail. Most migration tools wrap each file in a transaction.",
        "fix": "Put the statement in its own migration and disable the transaction for it (Rails: disable_ddl_transaction!, Django: atomic = False, Alembic: autocommit_block(), Knex: config.transaction = false, ...). If your runner already executes this file outside a transaction, add '-- safe-migrations: no-transaction' or pass --transaction none.",
        "ref": "frameworks.md",
    },
    "SM003": {
        "name": "drop-index-non-concurrent",
        "severity": "warning",
        "why": "DROP INDEX takes an ACCESS EXCLUSIVE lock on the table: it waits behind running queries and blocks every read and write queued after it.",
        "fix": "Use DROP INDEX CONCURRENTLY (outside a transaction block).",
        "ref": "recipes.md#drop-an-index",
    },
    "SM004": {
        "name": "add-column-volatile-default",
        "severity": "error",
        "why": "A volatile DEFAULT (random(), gen_random_uuid(), clock_timestamp(), nextval(), ...) forces PostgreSQL to rewrite the whole table under an ACCESS EXCLUSIVE lock.",
        "fix": "Add the column without a default (or with a constant one), set the default in a second statement, then backfill existing rows in batches.",
        "ref": "recipes.md#add-a-column-with-a-default",
    },
    "SM005": {
        "name": "add-column-default-before-pg11",
        "severity": "error",
        "why": "Before PostgreSQL 11, ADD COLUMN ... DEFAULT rewrites the whole table under an ACCESS EXCLUSIVE lock.",
        "fix": "Add the column without a default, then ALTER COLUMN ... SET DEFAULT, then backfill in batches.",
        "ref": "recipes.md#add-a-column-with-a-default",
    },
    "SM006": {
        "name": "add-column-not-null-without-default",
        "severity": "error",
        "why": "ADD COLUMN ... NOT NULL without a DEFAULT fails as soon as the table contains one row.",
        "fix": "Give it a constant DEFAULT (instant on PostgreSQL 11+), or add it nullable, backfill, then enforce NOT NULL with a validated CHECK constraint.",
        "ref": "recipes.md#add-a-not-null-column",
    },
    "SM007": {
        "name": "add-column-rewrites-table",
        "severity": "error",
        "why": "Adding a SERIAL/BIGSERIAL, IDENTITY or GENERATED ... STORED column fills every existing row: full table rewrite under an ACCESS EXCLUSIVE lock.",
        "fix": "Add a plain nullable column, attach a sequence default, backfill in batches; for generated values, compute them with a trigger + batched backfill.",
        "ref": "recipes.md#add-a-column-with-a-default",
    },
    "SM008": {
        "name": "set-not-null",
        "severity": "error",
        "why": "SET NOT NULL scans the whole table while holding an ACCESS EXCLUSIVE lock (no reads, no writes).",
        "fix": "On PostgreSQL 12+: ADD CONSTRAINT ... CHECK (col IS NOT NULL) NOT VALID; VALIDATE CONSTRAINT in a separate transaction; then SET NOT NULL (no scan) and drop the CHECK.",
        "ref": "recipes.md#make-a-column-not-null",
    },
    "SM009": {
        "name": "alter-column-type",
        "severity": "error",
        "why": "Changing a column type usually rewrites the table and all its indexes under an ACCESS EXCLUSIVE lock. Exceptions: varchar(n) -> text, varchar(n) -> varchar(larger n), numeric precision increase.",
        "fix": "Add a new column of the new type, keep it in sync with a trigger, backfill in batches, then swap in a short transaction (expand/contract).",
        "ref": "recipes.md#change-a-column-type",
    },
    "SM010": {
        "name": "foreign-key-validated-immediately",
        "severity": "error",
        "why": "Adding a FOREIGN KEY validates every existing row while blocking writes on BOTH tables (SHARE ROW EXCLUSIVE).",
        "fix": "ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID; then VALIDATE CONSTRAINT in a separate transaction (it only takes SHARE UPDATE EXCLUSIVE).",
        "ref": "recipes.md#add-a-foreign-key",
    },
    "SM011": {
        "name": "check-constraint-validated-immediately",
        "severity": "error",
        "why": "Adding a CHECK constraint scans the whole table under an ACCESS EXCLUSIVE lock.",
        "fix": "ADD CONSTRAINT ... CHECK (...) NOT VALID; then VALIDATE CONSTRAINT in a separate transaction.",
        "ref": "recipes.md#add-a-check-constraint",
    },
    "SM012": {
        "name": "unique-or-primary-key-builds-index",
        "severity": "error",
        "why": "ADD UNIQUE / PRIMARY KEY builds an index while holding an ACCESS EXCLUSIVE lock for the whole build.",
        "fix": "CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... UNIQUE USING INDEX (or PRIMARY KEY USING INDEX), which is instant.",
        "ref": "recipes.md#add-a-unique-constraint-or-primary-key",
    },
    "SM013": {
        "name": "exclusion-constraint",
        "severity": "error",
        "why": "ADD EXCLUDE builds an index and checks every row under an ACCESS EXCLUSIVE lock; it cannot be added NOT VALID or USING INDEX.",
        "fix": "Schedule it in a maintenance window, or enforce the rule in a new table / trigger first.",
        "ref": "postgres-locks.md",
    },
    "SM014": {
        "name": "rename-column",
        "severity": "error",
        "why": "Application instances still running the previous release keep using the old name: their queries fail from the moment the migration commits until the rollout finishes.",
        "fix": "Rename only in the code (Prisma @map, Django db_column, Rails alias_attribute, ...) or use expand/contract: add the new column, dual-write, backfill, switch reads, drop the old column in a later release.",
        "ref": "recipes.md#rename-a-column",
    },
    "SM015": {
        "name": "rename-table",
        "severity": "error",
        "why": "Running application instances still query the old table name and start failing immediately.",
        "fix": "Rename the table and create a simple view with the old name in the same transaction (simple views are updatable), then drop the view once no code uses it.",
        "ref": "recipes.md#rename-a-table",
    },
    "SM016": {
        "name": "drop-column",
        "severity": "warning",
        "why": "Code still running (and ORMs that SELECT every column) breaks if it references the column. The drop itself is fast but takes an ACCESS EXCLUSIVE lock.",
        "fix": "First release code that no longer reads or writes the column (Rails: ignored_columns), then drop it in a later migration with a lock_timeout.",
        "ref": "recipes.md#drop-a-column",
    },
    "SM017": {
        "name": "drop-table",
        "severity": "warning",
        "why": "Any code still referencing the table fails; the data is gone for good.",
        "fix": "Make sure no deployed code uses the table, take a backup or rename it first, then drop it in a later release.",
        "ref": "recipes.md#drop-a-column",
    },
    "SM018": {
        "name": "missing-lock-timeout",
        "severity": "warning",
        "why": "Even an instant ALTER waits for its lock behind any long-running query, and every query on the table queues behind it: a 1 ms migration can cause minutes of downtime.",
        "fix": "Start the migration with SET lock_timeout = '5s' (and retry on failure) so a blocked migration gives up instead of freezing the table.",
        "ref": "recipes.md#always-set-a-lock-timeout",
    },
    "SM019": {
        "name": "unbatched-backfill",
        "severity": "warning",
        "why": "An UPDATE/DELETE over the whole table locks every touched row for the duration, bloats the table and can saturate replication.",
        "fix": "Backfill in batches of 1k-10k rows (keyset pagination on the primary key), each in its own transaction, outside the schema migration.",
        "ref": "recipes.md#backfill-data",
    },
    "SM020": {
        "name": "backfill-in-ddl-transaction",
        "severity": "warning",
        "why": "DML in the same transaction as DDL keeps the DDL locks (often ACCESS EXCLUSIVE) until the data change finishes.",
        "fix": "Move the data change to a separate migration or a background job, and commit the schema change first.",
        "ref": "recipes.md#backfill-data",
    },
    "SM021": {
        "name": "validate-in-same-transaction",
        "severity": "error",
        "why": "VALIDATE CONSTRAINT in the same transaction as the ADD ... NOT VALID keeps the ADD's strong lock during the whole validation scan, which defeats the purpose of NOT VALID.",
        "fix": "Commit after ADD ... NOT VALID, then VALIDATE CONSTRAINT in a separate migration / transaction.",
        "ref": "recipes.md#add-a-foreign-key",
    },
    "SM022": {
        "name": "table-rewrite-command",
        "severity": "error",
        "why": "VACUUM FULL, CLUSTER, SET TABLESPACE and SET LOGGED/UNLOGGED rewrite the whole table under an ACCESS EXCLUSIVE lock.",
        "fix": "Use pg_repack / pg_squeeze for online rewrites, or schedule a maintenance window.",
        "ref": "postgres-locks.md",
    },
    "SM023": {
        "name": "reindex-non-concurrent",
        "severity": "error",
        "why": "REINDEX without CONCURRENTLY blocks writes to the table (and reads that use the index) for the whole rebuild.",
        "fix": "Use REINDEX ... CONCURRENTLY (PostgreSQL 12+), outside a transaction block.",
        "ref": "postgres-locks.md",
    },
    "SM024": {
        "name": "explicit-lock-or-truncate",
        "severity": "warning",
        "why": "LOCK TABLE and TRUNCATE take an ACCESS EXCLUSIVE lock; TRUNCATE also deletes every row.",
        "fix": "Make sure this is intentional, keep the transaction very short and set a lock_timeout.",
        "ref": "postgres-locks.md",
    },
    "SM025": {
        "name": "enum-add-value-in-transaction",
        "severity": "error",
        "why": "Before PostgreSQL 12, ALTER TYPE ... ADD VALUE cannot run inside a transaction block.",
        "fix": "Run it in its own migration with the transaction disabled.",
        "ref": "frameworks.md",
    },
    "SM026": {
        "name": "refresh-matview-non-concurrent",
        "severity": "warning",
        "why": "REFRESH MATERIALIZED VIEW without CONCURRENTLY blocks every read of the view during the refresh.",
        "fix": "Create a unique index on the view and use REFRESH MATERIALIZED VIEW CONCURRENTLY.",
        "ref": "postgres-locks.md",
    },
}

# --------------------------------------------------------------------------
# SQL splitting
# --------------------------------------------------------------------------


@dataclass
class Statement:
    index: int
    line: int
    raw: str          # original text (with comments)
    clean: str        # comments removed, string literals emptied, whitespace collapsed
    comments: str     # comments in or immediately before the statement
    code: str = ""    # comments removed, literals kept, whitespace collapsed (for display)


_DOLLAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")


def split_statements(sql: str) -> List[Statement]:
    """Split SQL into statements, aware of quotes, dollar quotes and comments."""
    stmts: List[Statement] = []
    i, n = 0, len(sql)
    line = 1
    raw: List[str] = []
    clean: List[str] = []
    code: List[str] = []
    comments: List[str] = []
    start_line: Optional[int] = None

    def flush():
        nonlocal raw, clean, code, comments, start_line
        c = re.sub(r"\s+", " ", "".join(clean)).strip()
        if c:
            stmts.append(Statement(len(stmts) + 1, start_line or line,
                                   "".join(raw).strip(), c, "\n".join(comments),
                                   re.sub(r"\s+", " ", "".join(code)).strip()))
            comments = []
        raw, clean, code, start_line = [], [], [], None

    at_line_start = True
    while i < n:
        ch = sql[i]
        # psql meta-command (\set, \i, ...) - ignore the line
        if at_line_start and ch == "\\":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            i = j
            continue
        if ch == "\n":
            line += 1
            at_line_start = True
            raw.append(ch)
            clean.append(" ")
            code.append(" ")
            i += 1
            continue
        if not ch.isspace():
            at_line_start = False
        # line comment
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j == -1 else j
            comments.append(sql[i:j])
            raw.append(sql[i:j])
            i = j
            continue
        # block comment (nested)
        if sql.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j):
                    depth += 1
                    j += 2
                elif sql.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            text = sql[i:j]
            comments.append(text)
            raw.append(text)
            line += text.count("\n")
            clean.append(" ")
            code.append(" ")
            i = j
            continue
        if start_line is None and not ch.isspace() and ch != ";":
            start_line = line
        # string literal
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'" and j + 1 < n and sql[j + 1] == "'":
                    j += 2
                    continue
                if sql[j] == "\\" and i > 0 and sql[i - 1] in "eE":
                    j += 2
                    continue
                if sql[j] == "'":
                    break
                j += 1
            text = sql[i:j + 1]
            raw.append(text)
            clean.append("''")
            code.append(text)
            line += text.count("\n")
            i = j + 1
            continue
        # quoted identifier
        if ch == '"':
            j = sql.find('"', i + 1)
            j = n - 1 if j == -1 else j
            text = sql[i:j + 1]
            raw.append(text)
            clean.append(text)
            code.append(text)
            i = j + 1
            continue
        # dollar quote
        if ch == "$":
            m = _DOLLAR.match(sql, i)
            if m:
                tag = m.group(0)
                j = sql.find(tag, m.end())
                j = n if j == -1 else j + len(tag)
                text = sql[i:j]
                raw.append(text)
                clean.append("$$...$$")
                code.append(text)
                line += text.count("\n")
                i = j
                continue
        if ch == ";":
            flush()
            i += 1
            continue
        raw.append(ch)
        clean.append(ch)
        code.append(ch)
        i += 1
    flush()
    return stmts


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

IDENT = r'(?:"[^"]+"|[A-Za-z_][\w$]*)'
QNAME = rf"{IDENT}(?:\s*\.\s*{IDENT}){{0,2}}"
F = re.I | re.S


def norm_name(q: str) -> str:
    """Last part of a (possibly schema-qualified) name, unquoted, lowercased if unquoted."""
    parts = re.findall(IDENT, q)
    last = parts[-1] if parts else q
    if last.startswith('"'):
        return last.strip('"')
    return last.lower()


def split_top_level(s: str, sep: str = ",") -> List[str]:
    out, depth, cur = [], 0, []
    for ch in s:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


VOLATILE_FUNCS = re.compile(
    r"\b(random|gen_random_uuid|uuid_generate_v[14]|uuid_generate_v1mc|clock_timestamp|"
    r"timeofday|statement_timestamp|nextval|txid_current|uuidv7|gen_random_bytes)\s*\(", re.I)

SUPPRESS = re.compile(r"safe-migrations:\s*ignore(?:-all|\s+((?:SM\d{3}[\s,]*)+))", re.I)
NO_TX = re.compile(r"safe-migrations:\s*no-transaction", re.I)


@dataclass
class Finding:
    file: str
    line: int
    rule: str
    name: str
    severity: str
    table: Optional[str]
    statement: str
    message: str
    fix: str
    ref: str


@dataclass
class Context:
    pg_version: int
    in_tx: bool
    explicit_tx: bool
    new_tables: Set[str] = field(default_factory=set)
    lock_timeout_set: bool = False
    lock_timeout_reported: bool = False
    ddl_tables_in_tx: Set[str] = field(default_factory=set)
    not_valid_constraints: Dict[str, Tuple[str, bool]] = field(default_factory=dict)  # name -> (table, added_in_current_tx)
    validated_not_null: Set[Tuple[str, str]] = field(default_factory=set)
    pending_not_null_checks: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # constraint -> (table, col)
    tx_id: int = 0


# --------------------------------------------------------------------------
# Linting
# --------------------------------------------------------------------------

RE_BEGIN = re.compile(r"^(BEGIN|START\s+TRANSACTION)\b", F)
RE_COMMIT = re.compile(r"^(COMMIT|END|ROLLBACK|ABORT)\b", F)
RE_LOCK_TIMEOUT = re.compile(
    r"^(SET\s+(SESSION\s+|LOCAL\s+)?LOCK_TIMEOUT\b|SELECT\s+SET_CONFIG\s*\(\s*''\s*,)", F)
RE_CREATE_TABLE = re.compile(
    rf"^CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:GLOBAL|LOCAL)\s+)?(?:TEMP(?:ORARY)?\s+|UNLOGGED\s+)?"
    rf"TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", F)
RE_CREATE_MATVIEW = re.compile(
    rf"^CREATE\s+MATERIALIZED\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?({QNAME})", F)
RE_CREATE_INDEX = re.compile(
    rf"^CREATE\s+(UNIQUE\s+)?INDEX\s+(CONCURRENTLY\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    rf"(?:(?!ON\b){QNAME}\s+)?ON\s+(?:ONLY\s+)?({QNAME})", F)
RE_DROP_INDEX = re.compile(r"^DROP\s+INDEX\s+(CONCURRENTLY\b)?", F)
RE_DROP_TABLE = re.compile(rf"^DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?(.+)$", F)
RE_REINDEX = re.compile(r"^REINDEX\s+(?:\([^)]*\)\s*)?(INDEX|TABLE|SCHEMA|DATABASE|SYSTEM)\s+(CONCURRENTLY\b)?", F)
RE_VACUUM_FULL = re.compile(r"^VACUUM\s+(\([^)]*\bFULL\b[^)]*\)|FULL\b)", F)
RE_CLUSTER = re.compile(r"^CLUSTER\b", F)
RE_TRUNCATE = re.compile(rf"^TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?({QNAME})", F)
RE_LOCK = re.compile(rf"^LOCK\s+(?:TABLE\s+)?(?:ONLY\s+)?({QNAME})", F)
RE_REFRESH = re.compile(r"^REFRESH\s+MATERIALIZED\s+VIEW\s+(CONCURRENTLY\b)?", F)
RE_ENUM_ADD = re.compile(r"^ALTER\s+TYPE\s+\S+\s+ADD\s+VALUE\b", F)
RE_UPDATE = re.compile(rf"^(?:WITH\s+.+?\)\s*)?UPDATE\s+(?:ONLY\s+)?({QNAME})", F)
RE_DELETE = re.compile(rf"^(?:WITH\s+.+?\)\s*)?DELETE\s+FROM\s+(?:ONLY\s+)?({QNAME})", F)
RE_ALTER_TABLE = re.compile(
    rf"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?({QNAME})\s*\*?\s+(.*)$", F)
RE_ALTER_INDEX_RENAME = re.compile(r"^ALTER\s+INDEX\b", F)

ADD_NON_COLUMN = re.compile(r"^ADD\s+(CONSTRAINT|PRIMARY|UNIQUE|CHECK|FOREIGN|EXCLUDE)\b", F)
COL_CONSTRAINT_KW = r"(?:CONSTRAINT|NOT\s+NULL|NULL|CHECK|DEFAULT|GENERATED|UNIQUE|PRIMARY\s+KEY|REFERENCES|COLLATE)"


DOWN_FILE = re.compile(r"(^|[/\\._-])(down|rollback|revert)([/\\._-]|$)", re.I)


def lint_sql(sql: str, filename: str = "<stdin>", pg_version: int = 16,
             transaction: str = "wrapped", down: Optional[bool] = None) -> List[Finding]:
    """down: the file is a rollback (auto-detected from names like *.down.sql):
    dropping what the up migration created is expected there, so SM016/SM017 are skipped."""
    if down is None:
        down = bool(DOWN_FILE.search(filename))
    stmts = split_statements(sql)
    explicit = any(RE_BEGIN.match(s.clean) for s in stmts)
    if NO_TX.search(sql):
        transaction = "none"
    in_tx = False if explicit else (transaction == "wrapped")
    ctx = Context(pg_version=pg_version, in_tx=in_tx, explicit_tx=explicit)
    findings: List[Finding] = []

    for st in stmts:
        c = st.clean
        suppressed: Set[str] = set()
        suppress_all = False
        for m in SUPPRESS.finditer(st.comments):
            if m.group(1):
                suppressed.update(re.findall(r"SM\d{3}", m.group(1).upper()))
            else:
                suppress_all = True

        def report(rule: str, table: Optional[str], extra: str = "", severity: Optional[str] = None):
            if suppress_all or rule in suppressed:
                return
            if down and rule in ("SM016", "SM017"):
                return
            r = RULES[rule]
            msg = r["why"] + (f" {extra}" if extra else "")
            shown = st.code or c
            excerpt = shown if len(shown) <= 160 else shown[:157] + "..."
            findings.append(Finding(filename, st.line, rule, r["name"], severity or r["severity"],
                                    table, excerpt, msg, r["fix"], r["ref"]))

        def existing(t: Optional[str]) -> bool:
            return t is not None and t not in ctx.new_tables

        def needs_lock_timeout(t: Optional[str]):
            if existing(t) and not ctx.lock_timeout_set and not ctx.lock_timeout_reported:
                ctx.lock_timeout_reported = True
                report("SM018", t)

        # ---- transaction control -------------------------------------
        if RE_BEGIN.match(c):
            ctx.in_tx = True
            ctx.tx_id += 1
            ctx.ddl_tables_in_tx.clear()
            continue
        if RE_COMMIT.match(c):
            ctx.in_tx = False
            ctx.tx_id += 1
            ctx.ddl_tables_in_tx.clear()
            for k, (t, _) in list(ctx.not_valid_constraints.items()):
                ctx.not_valid_constraints[k] = (t, False)
            continue
        if RE_LOCK_TIMEOUT.match(c) or re.match(r"^SET\s+(SESSION\s+|LOCAL\s+)?LOCK_TIMEOUT", c, F):
            ctx.lock_timeout_set = True
            continue
        if re.match(r"^SELECT\s+SET_CONFIG", c, F) and "LOCK_TIMEOUT" in st.raw.upper():
            ctx.lock_timeout_set = True
            continue

        # ---- CREATE TABLE / MATVIEW ------------------------------------
        m = RE_CREATE_TABLE.match(c) or RE_CREATE_MATVIEW.match(c)
        if m:
            ctx.new_tables.add(norm_name(m.group(1)))
            # inline REFERENCES on a new table lock the referenced table briefly
            for ref in re.findall(rf"\bREFERENCES\s+({QNAME})", c, F):
                needs_lock_timeout(norm_name(ref))
            continue

        # ---- CREATE INDEX -----------------------------------------------
        m = RE_CREATE_INDEX.match(c)
        if m:
            table = norm_name(m.group(3))
            if m.group(2):
                if ctx.in_tx:
                    report("SM002", table)
            elif existing(table):
                report("SM001", table, f'Table: "{table}".')
                needs_lock_timeout(table)
            continue

        m = RE_DROP_INDEX.match(c)
        if m:
            if m.group(1):
                if ctx.in_tx:
                    report("SM002", None)
            else:
                report("SM003", None)
                needs_lock_timeout("?")
            continue

        m = RE_REINDEX.match(c)
        if m:
            if m.group(2):
                if ctx.in_tx:
                    report("SM002", None)
            else:
                report("SM023", None)
            continue

        if RE_VACUUM_FULL.match(c) or RE_CLUSTER.match(c):
            report("SM022", None)
            continue

        m = RE_REFRESH.match(c)
        if m:
            if m.group(1):
                if ctx.in_tx:
                    report("SM002", None)
            else:
                report("SM026", None)
            continue

        m = RE_TRUNCATE.match(c) or RE_LOCK.match(c)
        if m:
            t = norm_name(m.group(1))
            if existing(t):
                report("SM024", t)
                needs_lock_timeout(t)
            continue

        if RE_ENUM_ADD.match(c):
            if ctx.pg_version < 12 and ctx.in_tx:
                report("SM025", None)
            continue

        m = RE_DROP_TABLE.match(c)
        if m:
            names = [norm_name(x) for x in split_top_level(re.sub(r"\b(CASCADE|RESTRICT)\b", "", m.group(1), flags=re.I))]
            for t in names:
                if existing(t):
                    report("SM017", t, f'Table: "{t}".')
                    needs_lock_timeout(t)
            continue

        # ---- DML ---------------------------------------------------------
        m = RE_UPDATE.match(c) or RE_DELETE.match(c)
        if m:
            t = norm_name(m.group(1))
            if existing(t):
                if not re.search(r"\bWHERE\b", c, re.I):
                    report("SM019", t, f'Table: "{t}" (no WHERE clause: every row).')
                if ctx.in_tx and ctx.ddl_tables_in_tx:
                    report("SM020", t, "Tables altered earlier in this transaction: "
                           + ", ".join(sorted(ctx.ddl_tables_in_tx)) + ".")
            continue

        # ---- ALTER TABLE ---------------------------------------------------
        m = RE_ALTER_TABLE.match(c)
        if m:
            table = norm_name(m.group(1))
            rest = m.group(2).strip()
            is_existing = existing(table)
            if is_existing:
                ctx.ddl_tables_in_tx.add(table)

            if re.match(r"^RENAME\s+TO\b", rest, F) or re.match(r"^SET\s+SCHEMA\b", rest, F):
                if is_existing:
                    report("SM015", table, f'Table: "{table}".')
                    needs_lock_timeout(table)
                continue
            if re.match(r"^RENAME\s+CONSTRAINT\b", rest, F):
                continue
            if re.match(r"^RENAME\b", rest, F):
                if is_existing:
                    report("SM014", table, f'Table: "{table}".')
                    needs_lock_timeout(table)
                continue

            for sub in split_top_level(rest):
                lint_alter_sub(sub, table, is_existing, ctx, report)
            if is_existing and not re.match(r"^VALIDATE\s+CONSTRAINT\b", rest, F):
                needs_lock_timeout(table)
            continue

    return findings


def lint_alter_sub(sub: str, table: str, is_existing: bool, ctx: Context, report) -> None:
    s = sub.strip()
    u = s.upper()

    # ADD COLUMN
    if re.match(r"^ADD\b", s, F) and not ADD_NON_COLUMN.match(s):
        coldef = re.sub(r"^ADD\s+(COLUMN\s+)?(IF\s+NOT\s+EXISTS\s+)?", "", s, flags=F)
        if not is_existing:
            return
        has_default = re.search(r"\bDEFAULT\b", coldef, F)
        if re.search(r"\b(SMALL|BIG)?SERIAL[248]?\b", coldef, F) or \
                re.search(r"\bGENERATED\b.*\bSTORED\b", coldef, F) or \
                re.search(r"\bGENERATED\b.*\bAS\s+IDENTITY\b", coldef, F):
            report("SM007", table, f'Table: "{table}".')
        elif has_default:
            default_expr = re.split(rf"\bDEFAULT\b", coldef, maxsplit=1, flags=F)[1]
            default_expr = re.split(rf"\s+(?:{COL_CONSTRAINT_KW})\b", default_expr, maxsplit=1, flags=F)[0]
            if VOLATILE_FUNCS.search(default_expr):
                report("SM004", table, f'Table: "{table}", default: {default_expr.strip()}.')
            elif ctx.pg_version < 11:
                report("SM005", table, f'Table: "{table}" (PostgreSQL {ctx.pg_version}).')
        if re.search(r"\bNOT\s+NULL\b", coldef, F) and not has_default \
                and not re.search(r"\bGENERATED\b|\bSERIAL", coldef, F):
            report("SM006", table, f'Table: "{table}".')
        if re.search(r"\b(UNIQUE|PRIMARY\s+KEY)\b", coldef, F):
            report("SM012", table, f'Table: "{table}" (inline constraint on the new column).')
        if re.search(r"\bREFERENCES\b", coldef, F):
            report("SM010", table, "Inline REFERENCES on ADD COLUMN validates immediately; "
                   "add the column first, then the FK with NOT VALID.", severity="warning")
        if re.search(r"\bCHECK\s*\(", coldef, F):
            report("SM011", table, f'Table: "{table}" (inline CHECK on the new column).')
        return

    # ADD CONSTRAINT / table constraints
    if re.match(r"^ADD\b", s, F):
        if not is_existing:
            return
        cname_m = re.match(rf"^ADD\s+CONSTRAINT\s+({IDENT})", s, F)
        cname = norm_name(cname_m.group(1)) if cname_m else None
        not_valid = re.search(r"\bNOT\s+VALID\b", s, F)
        using_index = re.search(r"\bUSING\s+INDEX\b", s, F)
        if re.search(r"\bFOREIGN\s+KEY\b", s, F):
            if not not_valid:
                report("SM010", table, f'Table: "{table}".')
            elif cname:
                ctx.not_valid_constraints[cname] = (table, ctx.in_tx)
        elif re.search(r"\bCHECK\s*\(", s, F):
            if not not_valid:
                report("SM011", table, f'Table: "{table}".')
            elif cname:
                ctx.not_valid_constraints[cname] = (table, ctx.in_tx)
                nn = re.search(rf"\bCHECK\s*\(\s*\(?\s*({IDENT})\s+IS\s+NOT\s+NULL\s*\)?\s*\)", s, F)
                if nn:
                    ctx.pending_not_null_checks[cname] = (table, norm_name(nn.group(1)))
        elif re.search(r"\b(UNIQUE|PRIMARY\s+KEY)\b", s, F) and not using_index:
            report("SM012", table, f'Table: "{table}".')
        elif re.search(r"\bEXCLUDE\b", s, F):
            report("SM013", table, f'Table: "{table}".')
        return

    # VALIDATE CONSTRAINT
    m = re.match(rf"^VALIDATE\s+CONSTRAINT\s+({IDENT})", s, F)
    if m:
        cname = norm_name(m.group(1))
        info = ctx.not_valid_constraints.get(cname)
        if info and info[1] and ctx.in_tx:
            report("SM021", table, f'Constraint "{cname}" was added NOT VALID earlier in this transaction.')
        if cname in ctx.pending_not_null_checks:
            ctx.validated_not_null.add(ctx.pending_not_null_checks[cname])
        return

    # ALTER COLUMN
    m = re.match(rf"^ALTER\s+(?:COLUMN\s+)?({IDENT})\s+(.*)$", s, F)
    if m:
        col = norm_name(m.group(1))
        action = m.group(2).strip()
        if not is_existing:
            return
        if re.match(r"^SET\s+NOT\s+NULL\b", action, F):
            if (table, col) in ctx.validated_not_null and ctx.pg_version >= 12:
                return
            report("SM008", table, f'Column: "{table}.{col}".')
            return
        tm = re.match(r"^(?:SET\s+DATA\s+)?TYPE\s+(.+?)(?:\s+(?:USING|COLLATE)\b.*)?$", action, F)
        if tm:
            newtype = tm.group(1).strip().upper()
            if re.match(r"^(TEXT|VARCHAR|CHARACTER\s+VARYING|CITEXT)$", newtype) or \
                    re.match(r"^(VARCHAR|CHARACTER\s+VARYING)\s*\(\s*\d+\s*\)$", newtype):
                report("SM009", table, f'Column: "{table}.{col}" -> {newtype}. Safe only if the old type is '
                       f'varchar/text and you are not shrinking it; verify.', severity="warning")
            else:
                report("SM009", table, f'Column: "{table}.{col}" -> {newtype}.')
        return

    # DROP COLUMN
    if re.match(r"^DROP\s+(COLUMN\s+)?(IF\s+EXISTS\s+)?(?!CONSTRAINT\b)", s, F) and \
            not re.match(r"^DROP\s+(CONSTRAINT|DEFAULT|NOT\s+NULL|IDENTITY|EXPRESSION)\b", s, F):
        if is_existing:
            col = re.sub(r"^DROP\s+(COLUMN\s+)?(IF\s+EXISTS\s+)?", "", s, flags=F).split()[0]
            report("SM016", table, f'Column: "{table}.{norm_name(col)}".')
        return

    # Table rewrites
    if re.match(r"^SET\s+(TABLESPACE|LOGGED|UNLOGGED)\b", s, F) and is_existing:
        report("SM022", table, f'Table: "{table}".')
        return


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def format_text(findings: List[Finding], files: List[str]) -> str:
    out = []
    for f in findings:
        out.append(f"{f.file}:{f.line}  {f.severity.upper():7}  {f.rule} {f.name}")
        out.append(f"    {f.statement}")
        out.append(f"    why: {f.message}")
        out.append(f"    fix: {f.fix}")
        out.append(f"    see: references/{f.ref}")
        out.append("")
    e = sum(f.severity == "error" for f in findings)
    w = sum(f.severity == "warning" for f in findings)
    out.append(f"{len(files)} file(s) checked: {e} error(s), {w} warning(s).")
    if not findings:
        out.append("No hazards detected by static rules. Still check table sizes, "
                   "deploy order and code compatibility (see SKILL.md).")
    return "\n".join(out)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Static safety linter for PostgreSQL migrations.")
    p.add_argument("files", nargs="*", help="SQL files ('-' for stdin)")
    p.add_argument("--pg-version", type=int, default=16, help="target PostgreSQL major version (default 16)")
    p.add_argument("--transaction", choices=["wrapped", "none"], default="wrapped",
                   help="how the runner executes a file without explicit BEGIN: 'wrapped' in one "
                        "transaction (default: Rails, Django, Flyway, Alembic, Prisma...) or 'none'")
    p.add_argument("--format", choices=["text", "json", "github"], default="text")
    p.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    p.add_argument("--list-rules", action="store_true")
    p.add_argument("--explain", metavar="RULE")
    a = p.parse_args(argv)

    if a.list_rules:
        for rid, r in RULES.items():
            print(f"{rid}  {r['severity']:7}  {r['name']}")
        return 0
    if a.explain:
        r = RULES.get(a.explain.upper())
        if not r:
            print(f"unknown rule {a.explain}", file=sys.stderr)
            return 2
        print(f"{a.explain.upper()} {r['name']} ({r['severity']})\n\nWhy: {r['why']}\n\nFix: {r['fix']}\n\n"
              f"See: references/{r['ref']}")
        return 0
    if not a.files:
        p.print_usage(sys.stderr)
        return 2

    findings: List[Finding] = []
    for path in a.files:
        try:
            sql = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
        except OSError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        findings += lint_sql(sql, "<stdin>" if path == "-" else path, a.pg_version, a.transaction)

    if a.format == "json":
        print(json.dumps({"findings": [asdict(f) for f in findings],
                          "errors": sum(f.severity == "error" for f in findings),
                          "warnings": sum(f.severity == "warning" for f in findings)}, indent=2))
    elif a.format == "github":
        for f in findings:
            level = "error" if f.severity == "error" else "warning"
            print(f"::{level} file={f.file},line={f.line},title={f.rule} {f.name}::{f.message} Fix: {f.fix}")
    else:
        print(format_text(findings, a.files))

    if any(f.severity == "error" for f in findings):
        return 1
    if a.strict and findings:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
