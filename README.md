<p align="center">
  <img src="assets/logo.svg" alt="safe-migrations" width="560">
</p>

<p align="center">
  <a href="https://github.com/nathanmartel21/safe-migrations/actions/workflows/test.yml"><img src="https://github.com/nathanmartel21/safe-migrations/actions/workflows/test.yml/badge.svg" alt="tests"></a>
  <img src="https://img.shields.io/badge/PostgreSQL-12%20%E2%86%92%2017-336791" alt="PostgreSQL 12 to 17">
  <img src="https://img.shields.io/badge/dependencies-0-brightgreen" alt="zero dependencies">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT"></a>
</p>

**A Claude Code skill that stops your agent from shipping database migrations that lock or break production.** It ships with a zero-dependency PostgreSQL migration linter (26 rules), a Docker *lock probe* that shows the locks a migration really takes on a real server, and a GitHub Action, so the same checks also guard human-written migrations in CI.

```
> add an index on orders.customer_id

  ✗ CREATE INDEX orders_customer_id_idx ON orders (customer_id);
      blocks every INSERT/UPDATE/DELETE on orders for the whole build

  ✓ -- migration 0043, transaction disabled
    CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_customer_id_idx ON orders (customer_id);
```

## Why

A migration can be *correct* and still take production down. There are two classic ways:

1. **Locks.** Most DDL takes a lock that blocks writes, or reads *and* writes, while it rewrites or scans the table. Even an "instant" `ALTER TABLE` waits behind any long query, and every new query queues behind it: a 1 ms statement can freeze a table for minutes.
2. **Code compatibility.** During a rolling deploy, old and new versions of the app run side by side. A rename or a drop breaks the old pods the moment it commits.

Coding agents write a lot of migrations now, usually through an ORM that hides the SQL. Prisma turns a field rename into `DROP COLUMN` + `ADD COLUMN`, and Django adds a non-concurrent index for every `ForeignKey`. Established linters exist (`strong_migrations`, `squawk`, `django-pg-zero-downtime-migrations`), but each covers one ecosystem and none of them **rewrites** the migration or plans the rollout. That is the gap this skill fills.

## What's inside

| Component | What it does |
|---|---|
| **Skill** (`skills/safe-migrations/SKILL.md`) | Triggers on any migration or DDL work. It gathers the facts that decide safety (version, table size, deploy model, tool), gets the real SQL out of the ORM, lints it, rewrites it with tested recipes, verifies it, and delivers the files plus the rollout order. |
| **Linter** (`scripts/lint_migration.py`) | 26 rules, Python stdlib only. Knows tables created in the same file, transaction wrapping, PostgreSQL versions, rollback files and suppression comments. Text, JSON or GitHub annotations. |
| **Lock probe** (`scripts/lock_probe.py`) | Runs a migration on a throwaway `postgres:<version>-alpine` container and reports, per statement, the lock taken, its duration, whether the table was **rewritten** (relfilenode change) and whether it failed. |
| **References** | Lock matrix per statement and version, step-by-step safe recipes (executed by the test suite), 17 migration tools (Rails, Django, Alembic, Prisma, Drizzle, Knex, TypeORM, Sequelize, Laravel, Ecto, EF Core, Flyway, Liquibase, golang-migrate, dbmate, sqitch, Atlas) and MySQL online DDL. |
| **GitHub Action** (`action.yml`) | The linter in CI, with inline PR annotations. |

## Install

### As a Claude Code plugin

```
/plugin marketplace add nathanmartel21/safe-migrations
/plugin install safe-migrations@safe-migrations
```

### As a plain skill

```bash
git clone https://github.com/nathanmartel21/safe-migrations
cp -r safe-migrations/skills/safe-migrations ~/.claude/skills/          # every project
# or: cp -r safe-migrations/skills/safe-migrations <project>/.claude/skills/
```

The skill also works with any agent that reads `SKILL.md` files.

There is nothing else to set up. Claude uses the skill on its own when a task touches a migration: "add a column", "add an index", "rename this field", "review this migration", "make email required"...

## Use

Just ask. Some prompts from the benchmark:

- *"can you review this migration before I merge it? it runs automatically on deploy (we use golang-migrate) against prod: postgres 15, users has ~40M rows"*
- *"add a nullable `coupon` foreign key on Order plus a composite index on (customer, created_at). shop_order is ~120M rows, no downtime please"*
- *"rename `email` to `primaryEmail` on the User model in our prisma schema. 6 replicas with rolling deploys"*

### The linter, on its own

```bash
python3 skills/safe-migrations/scripts/lint_migration.py migrations/*.sql --pg-version 16
```

```
migrations/20261210_users_billing.sql:3  ERROR    SM009 alter-column-type
    ALTER TABLE users ALTER COLUMN id TYPE bigint
    why: Changing a column type usually rewrites the table and all its indexes under an ACCESS EXCLUSIVE lock. ...
    fix: Add a new column of the new type, keep it in sync with a trigger, backfill in batches, then swap ...
    see: references/recipes.md#change-a-column-type
...
1 file(s) checked: 7 error(s), 3 warning(s).
```

Options: `--transaction none` (the runner does not wrap files in a transaction), `--format json|github`, `--strict` (fail on warnings), `--list-rules`, `--explain SM008`. Suppress a reviewed finding with `-- safe-migrations: ignore SM001 <reason>`.

### The lock probe

```bash
python3 skills/safe-migrations/scripts/lock_probe.py migration.sql --setup schema_and_seed.sql --pg-version 16
```

Real output, with 300k seeded rows:

```
#2 (line 2): ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free'
    time: 1.5 ms
    lock: users: AccessExclusiveLock -> BLOCKS READS AND WRITES

#3 (line 3): ALTER TABLE users ALTER COLUMN id TYPE bigint
    time: 1492.6 ms
    lock: users: AccessExclusiveLock -> BLOCKS READS AND WRITES
    REWRITE: users (relfilenode changed: the whole table was copied)

#7 (line 7): ALTER TABLE users ADD COLUMN broken int NOT NULL
    FAILED: ERROR:  column "broken" of relation "users" contains null values

Summary:
  blocks reads+writes (ACCESS EXCLUSIVE): users (#2, 1 ms), users (#3, 1493 ms)
  table rewrites: users (#3)
  if the whole file runs in ONE transaction (most migration tools), locks accumulate:
    users: AccessExclusiveLock from #2 until COMMIT (~1799 ms + network/app time)
```

### In CI

```yaml
- uses: nathanmartel21/safe-migrations@v1
  with:
    paths: db/migrations/**/*.sql
    pg-version: "16"
    # transaction: none   # if your runner does not wrap files in a transaction
```

## Rules

| Rule | Severity | Catches |
|---|---|---|
| SM001 | error | `CREATE INDEX` without `CONCURRENTLY` on an existing table |
| SM002 | error | `CONCURRENTLY` inside a transaction (the migration would fail) |
| SM003 | warning | `DROP INDEX` without `CONCURRENTLY` |
| SM004 | error | `ADD COLUMN` with a volatile default (rewrite) |
| SM005 | error | `ADD COLUMN ... DEFAULT` before PostgreSQL 11 (rewrite) |
| SM006 | error | `ADD COLUMN ... NOT NULL` without a default (fails on non-empty tables) |
| SM007 | error | `ADD COLUMN` serial / identity / generated stored (rewrite) |
| SM008 | error | `SET NOT NULL` without a validated `CHECK` (scan under ACCESS EXCLUSIVE) |
| SM009 | error | `ALTER COLUMN ... TYPE` (rewrite; warning for varchar/text widening) |
| SM010 | error | Foreign key without `NOT VALID` (blocks writes on both tables) |
| SM011 | error | `CHECK` constraint without `NOT VALID` |
| SM012 | error | `UNIQUE` / `PRIMARY KEY` without `USING INDEX` |
| SM013 | error | Exclusion constraint |
| SM014 | error | Column rename (breaks running code) |
| SM015 | error | Table rename / `SET SCHEMA` |
| SM016 | warning | Drop column (skipped in rollback files) |
| SM017 | warning | Drop table (skipped in rollback files) |
| SM018 | warning | No `lock_timeout` before DDL on an existing table |
| SM019 | warning | `UPDATE` / `DELETE` without `WHERE` (unbatched backfill) |
| SM020 | warning | DML in the same transaction as DDL |
| SM021 | error | `VALIDATE CONSTRAINT` in the same transaction as its `NOT VALID` |
| SM022 | error | `VACUUM FULL`, `CLUSTER`, `SET TABLESPACE`, `SET LOGGED/UNLOGGED` |
| SM023 | error | `REINDEX` without `CONCURRENTLY` |
| SM024 | warning | `LOCK TABLE`, `TRUNCATE` |
| SM025 | error | `ALTER TYPE ... ADD VALUE` in a transaction before PostgreSQL 12 |
| SM026 | warning | `REFRESH MATERIALIZED VIEW` without `CONCURRENTLY` |

## Benchmark

Evaluated with [skill-creator](https://github.com/anthropics/skills): every task was run by an independent agent **with** and **without** the skill, in the same sandbox with Docker available, then graded against written assertions. Raw grades, timings and analyst notes are in [`benchmark/`](benchmark/), and the cases are in [`skills/safe-migrations/evals/`](skills/safe-migrations/evals/).

| Case | What it tests |
|---|---|
| `review-risky-migration` | Review a 7-statement golang-migrate migration on 40M / 300M-row tables, rolling deploys |
| `django-fk-and-index` | Add a FK + composite index on a 120M-row Django table without downtime |
| `prisma-rename-field` | Rename a Prisma field with 6 replicas on rolling deploys |
| `new-table-golang-migrate` | Create a new table: checks the skill does **not** over-engineer a safe change |

### Results (final skill version, 1 run per configuration)

| Model | Case | With skill | Without skill |
|---|---|---|---|
| Opus 5.5 | review-risky-migration | **8/8** · 446 s · 72k tok | 8/8 · 151 s · 45k tok |
| | django-fk-and-index | **7/7** · 132 s · 48k tok | 6/7 · 141 s · 50k tok |
| | prisma-rename-field | **5/5** · 68 s · 45k tok | 4/5 · 76 s · 33k tok |
| | new-table-golang-migrate | **5/5** · 56 s · 41k tok | 5/5 · 113 s · 35k tok |
| | **Pass rate** | **100%** | 91% |
| Haiku 5.5 | review-risky-migration | 7/8 · 85 s · 63k tok | 7/8 · 82 s · 47k tok |
| | django-fk-and-index | **7/7** · 142 s · 63k tok | 6/7 · 69 s · 44k tok |
| | prisma-rename-field | 5/5 · 79 s · 46k tok | 5/5 · 55 s · 38k tok |
| | new-table-golang-migrate | 5/5 · 29 s · 44k tok | 5/5 · 14 s · 32k tok |
| | **Pass rate** | **97%** | 93% |

### What the numbers say (and don't)

- **Current Claude models already know the theory.** Without the skill, Opus 5.5 and Haiku 5.5 found almost every hazard: `CONCURRENTLY`, `NOT VALID`, expand/contract, `@map`. Most assertions pass in both columns, so the pass-rate gap is small (+9 points on Opus, +4 on Haiku) and, with one run per configuration, it is **directional, not statistically significant**.
- **The real difference is verification.** On the two big-table cases, 3 of the 4 baseline runs answered *"no Postgres available, not tested"* even though Docker was installed, and shipped SQL nobody had executed. With the skill, 5 of 6 runs executed their migration on a real PostgreSQL with `lock_probe.py` and reported measured facts. For example: *"`users` was locked for reads and writes for 10.6 s with 400k rows; the fixed version holds ACCESS EXCLUSIVE for 6 ms"*.
- **Ecosystem footguns.** Without the skill, Opus did not warn that Prisma's own migration for a field rename drops the column (data loss for 8M users). With the skill, it showed the generated SQL and the linter output.
- **It costs time.** +55 s and +10k tokens on average for Opus, +29 s for Haiku, spent mostly on running the probe on large seeded tables. On the new-table case, where the skill tells the agent to skip the probe, Opus was twice as fast with the skill.
- **Iteration matters.** The first benchmark showed agents adding needless suppression comments, the linter flagging `DROP TABLE` in down migrations, and a plain `SET lock_timeout` leaking into a later `CREATE INDEX CONCURRENTLY` on the same connection. All three are fixed in this version.

In short: on frontier models this skill is less about knowledge and more about **discipline and proof**. It makes the agent apply the safe patterns every time, run the migration for real, and hand you numbers instead of "this might lock". The linter and the GitHub Action bring the same checks to migrations no agent ever sees.

## Tested

- `tests/test_lint.py`: 34 unit tests, including one unsafe example per rule, safe patterns that must stay silent, suppression, rollback files, the SQL splitter (dollar quotes, nested comments, psql meta-commands) and the CLI.
- `tests/test_postgres.py`: **every lock and rewrite claim is checked on a real PostgreSQL**, and every recipe in `references/recipes.md` runs end to end: index, volatile default + batched backfill, NOT NULL via CHECK, FK, CHECK, UNIQUE USING INDEX, the full `int` → `bigint` primary-key swap (no rewrite), and table rename + compatibility view. Verified locally and in CI on PostgreSQL 12, 14, 16 and 17.

```bash
python3 -m unittest tests.test_lint                                       # no dependencies
SAFE_MIGRATIONS_PG_VERSIONS="12 16 17" python3 -m unittest tests.test_postgres   # needs Docker
```

## Limitations

- The linter and the probe are **PostgreSQL-only**. MySQL / MariaDB get written guidance (`references/mysql.md`), not tooling.
- The linter is static. It cannot know table sizes, which code reads a column, or whether a table was created in an *earlier* migration, so the skill adds that judgment, and you can suppress reviewed findings.
- ORM-specific APIs change between versions. `references/frameworks.md` names the idioms. Check them against your installed version.
- The benchmark is small (4 cases, 1 run per configuration). More cases and repeated runs are welcome.

## Contributing

Issues and PRs are welcome, especially new rules with a failing SQL example, recipes for more tools, MySQL support in the linter, and harder eval cases. Run both test suites before opening a PR.

## License

[MIT](LICENSE)
