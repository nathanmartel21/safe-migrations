---
name: safe-migrations
description: Write, review and fix database schema migrations so they never lock or break production (zero-downtime PostgreSQL, also MySQL). Use this skill whenever a task creates, edits, reviews or runs a migration or any DDL - adding/dropping/renaming a column or table, adding an index, a NOT NULL, a foreign key, a unique or check constraint, changing a column type, backfilling data - in raw SQL or through an ORM or migration tool (Rails, Django, Prisma, Alembic, Knex, TypeORM, Drizzle, Sequelize, Laravel, Ecto, EF Core, Flyway, Liquibase, golang-migrate, dbmate, sqitch). Use it even when the user never says "downtime", "lock" or "production" - an innocent "add an index on orders.customer_id" or "rename this field" is exactly when it matters.
---

# Safe migrations

A migration that is correct can still take production down. The two classic ways:

1. **Locks.** Most DDL takes a lock that blocks writes, or reads *and* writes, on the table. If the statement is slow (it rewrites or scans the table), the app is down for that long. Even an *instant* statement is dangerous: it waits behind any long-running query, and every new query on the table queues behind it. A 1 ms `ALTER TABLE` can freeze a table for minutes.
2. **Code compatibility.** During a deploy, old and new versions of the app run at the same time, before and after the migration. Renaming or dropping something the old code still uses breaks it immediately.

Your job is to deliver the change the user asked for in a form that avoids both, while staying proportionate: a new table or a 200-row lookup table does not need a five-phase plan, and false alarms teach people to ignore warnings.

## Workflow

### 1. Get the facts that decide what is safe

Find out, from the repository first, and ask only for what you cannot infer:

- **Engine and version**: PostgreSQL 11+ makes `ADD COLUMN ... DEFAULT <constant>` instant; 12+ lets `SET NOT NULL` reuse a validated CHECK. MySQL: see `references/mysql.md`.
- **Table size and traffic**: a table you cannot size is a big, busy production table. Say that you assumed it.
- **Deploy model**: rolling deploys, several replicas or background workers mean old code runs alongside the new schema.
- **Migration tool**: whether it wraps each migration in a transaction (most do) and how to opt out. See `references/frameworks.md`.

### 2. Get the actual SQL

Reason about the SQL that will run, not the ORM call: ORMs add things silently (Django creates an index for every ForeignKey, Prisma turns a rename into DROP + ADD, Rails' `add_reference` adds an index and maybe a FK). `references/frameworks.md` shows how to print the SQL for each tool (`sqlmigrate`, `alembic upgrade --sql`, `prisma migrate diff --script`, `php artisan migrate --pretend`, ...).

### 3. Run the linter

```bash
python3 <skill-dir>/scripts/lint_migration.py path/to/migration.sql --pg-version 16
# --transaction none   if the runner does NOT wrap the file in a transaction
# --format json        for machine-readable output
# --explain SM008      to read a rule
```

It catches the mechanical hazards (26 rules: non-concurrent index builds, rewrites, validating constraints, renames, missing `lock_timeout`, unbatched backfills, CONCURRENTLY inside a transaction, ...). Treat its output as a checklist, not a verdict: it cannot know table sizes, which code reads a column, or whether a table is new in an earlier migration.

It already knows that tables created earlier in the same file are new (no warnings for their indexes or constraints) and that rollback files (`*.down.sql`, `down/`, `rollback`) are expected to drop things. So run it first and add a suppression comment (`-- safe-migrations: ignore SM001 <reason>`) only for a finding it actually reported and that you judged safe. Pre-emptive suppressions are noise for the next reviewer.

If you cannot run scripts, apply the same checks by reading `references/postgres-locks.md`.

### 4. Rewrite with the safe recipes

`references/recipes.md` holds a tested recipe for each risky operation. The patterns behind all of them:

- **Set a `lock_timeout`** before DDL on an existing table, and retry on timeout. This is what turns "outage" into "migration retried". Prefer `SET LOCAL lock_timeout = '5s'` in a transactional migration: most runners reuse one connection for every migration, so a plain `SET` leaks into the next file, where it can abort a `CREATE INDEX CONCURRENTLY` half-way and leave an INVALID index.
- **Build indexes CONCURRENTLY**, outside a transaction. Same for dropping them.
- **Add constraints `NOT VALID`, then `VALIDATE CONSTRAINT` in a separate transaction.** Unique / primary key: build the unique index concurrently, then `ADD CONSTRAINT ... USING INDEX`.
- **Never rewrite a big table in place.** Changing a type, adding a volatile default: add a new column, sync it with a trigger, backfill in batches, swap.
- **Expand / contract** for anything the running code depends on (rename, drop, type change, NOT NULL on a column old code does not fill). Expand the schema compatibly, deploy code that works with both, migrate data, then contract in a *later* release.
- **Backfill in batches**, each its own short transaction, outside the schema migration.
- **One risky operation per migration**, so a failure or a lock timeout leaves a clean state.

### 5. Verify on a real PostgreSQL (when Docker is available)

Use it when the answer depends on it: you are unsure what lock or rewrite a statement causes on the target version, or the user needs evidence (a review that says "this locks `users` for ~20 s per million rows" is more convincing than "this may lock"). Skip it when the static analysis is unambiguous, for example a brand-new table. A probe takes a few seconds plus the seed time, so seed enough rows to make costs visible (100k-1M), not production volumes.

```bash
python3 <skill-dir>/scripts/lock_probe.py migration.sql --setup schema_and_seed.sql --pg-version 16
```

It starts a throwaway `postgres:<version>-alpine` container, runs the setup (create the tables and seed rows with `generate_series` so rewrites show up in timings), then runs each statement and reports the lock it took, how long it held it, whether the table was rewritten, and whether it failed. Use it to check your rewritten version too.

### 6. Deliver

**When you write a migration**: the migration file(s), already in their safe form and split per phase, plus a short note with
- the rollout order (which migration runs before or after which code deploy),
- for each non-obvious choice, one line on why (e.g. "`NOT VALID` + separate `VALIDATE`: avoids blocking writes on `orders` during the scan"),
- assumptions you made (version, size, tool).

**When you review a migration**: start with a verdict (safe / safe with changes / unsafe), then a table of findings ordered by impact:

| # | Statement | What happens in production | Fix |
|---|---|---|---|

then the corrected migration(s) and the rollout order. Name the concrete consequence ("blocks all writes to `orders` for the length of the index build"), not a vague "may cause locking".

Keep the output proportionate. If everything is safe, say so in one line and explain the one or two reasons why.

## Reference files

- `references/postgres-locks.md`: lock modes, what each statement takes, rewrite vs scan vs metadata-only, version differences. Read when you need to know what a statement does.
- `references/recipes.md`: step-by-step safe versions of every risky operation (index, NOT NULL, FK, unique, type change, rename, drop, backfill, enum, lock timeout + retry).
- `references/frameworks.md`: printing the SQL and disabling the transaction in Rails, Django, Alembic, Prisma, Knex, TypeORM, Drizzle, Sequelize, Laravel, Ecto, EF Core, Flyway, Liquibase, golang-migrate, dbmate, sqitch, plus each tool's footguns.
- `references/mysql.md`: InnoDB online DDL (`ALGORITHM=INSTANT/INPLACE`, `LOCK=NONE`), metadata locks, gh-ost / pt-online-schema-change. The scripts are PostgreSQL-only.
