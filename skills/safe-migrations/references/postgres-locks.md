# PostgreSQL locks for migrations

What each statement locks, for how long, and why. Lock names are the ones in `pg_locks`.

## Contents
1. Lock modes: what blocks what
2. The lock queue: why "instant" DDL causes outages
3. Statement reference
4. Version differences
5. Useful queries

## 1. Lock modes: what blocks what

| Mode | Taken by (examples) | Blocks |
|---|---|---|
| ACCESS SHARE | `SELECT` | only ACCESS EXCLUSIVE |
| ROW SHARE | `SELECT ... FOR UPDATE/SHARE` | EXCLUSIVE, ACCESS EXCLUSIVE |
| ROW EXCLUSIVE | `INSERT`, `UPDATE`, `DELETE`, `MERGE` | SHARE and stronger |
| SHARE UPDATE EXCLUSIVE | `VACUUM`, `ANALYZE`, `CREATE INDEX CONCURRENTLY`, `REINDEX CONCURRENTLY`, `VALIDATE CONSTRAINT`, `ALTER TABLE ... SET STATISTICS`, `COMMENT ON` | other DDL and VACUUM. **Reads and writes continue.** |
| SHARE | `CREATE INDEX` (non-concurrent) | **all writes**. Reads continue. |
| SHARE ROW EXCLUSIVE | `ADD FOREIGN KEY` (both tables), `CREATE TRIGGER` | **all writes**. Reads continue. |
| EXCLUSIVE | `REFRESH MATERIALIZED VIEW CONCURRENTLY` | all writes and `FOR UPDATE`; plain reads continue |
| ACCESS EXCLUSIVE | most `ALTER TABLE`, `DROP`, `TRUNCATE`, `VACUUM FULL`, `CLUSTER`, `LOCK TABLE` | **everything, including plain SELECT** |

Locks are held until the end of the transaction, not the end of the statement. When a migration tool wraps a whole file in one transaction, the strongest lock of any statement is held until the last statement finishes.

## 2. The lock queue: why "instant" DDL causes outages

`ALTER TABLE users ADD COLUMN note text` is metadata-only and takes about 1 ms once it has its lock. But:

1. A report query has been reading `users` for 3 minutes (ACCESS SHARE).
2. The migration asks for ACCESS EXCLUSIVE and **waits** for it.
3. Every new query on `users`, even a primary-key SELECT, queues **behind the migration**.
4. The app's connection pool fills up, and requests time out for 3 minutes.

The fix is `SET lock_timeout = '5s'` (or less) before the DDL: if the lock cannot be taken quickly, the migration fails cleanly, the queue drains, and you retry. See `recipes.md#always-set-a-lock-timeout`. A `statement_timeout` is also worth setting, so that a statement that turns out to be slow is cancelled.

## 3. Statement reference

Cost legend: **instant** = metadata only; **scan** = reads the whole table while holding the lock; **rewrite** = copies the table and rebuilds every index while holding the lock.

### Columns

| Statement | Lock | Cost | Notes |
|---|---|---|---|
| `ADD COLUMN c type` (nullable, no default) | ACCESS EXCLUSIVE | instant | |
| `ADD COLUMN c type DEFAULT <constant or stable expr>` | ACCESS EXCLUSIVE | instant (11+), **rewrite** (<11) | `now()` and `CURRENT_TIMESTAMP` count as stable: instant |
| `ADD COLUMN c type DEFAULT <volatile>` (`random()`, `gen_random_uuid()`, `clock_timestamp()`, `nextval()`, `uuidv7()`) | ACCESS EXCLUSIVE | **rewrite** | |
| `ADD COLUMN c serial / bigserial / GENERATED ... AS IDENTITY` | ACCESS EXCLUSIVE | **rewrite** | |
| `ADD COLUMN c ... GENERATED ALWAYS AS (expr) STORED` | ACCESS EXCLUSIVE | **rewrite** | PG 18 `VIRTUAL` generated columns are instant |
| `ADD COLUMN c type NOT NULL` (no default) | ACCESS EXCLUSIVE | **fails** if the table has rows | |
| `ADD COLUMN c type REFERENCES t` | SHARE ROW EXCLUSIVE on both + ACCESS EXCLUSIVE | brief | prefer adding the FK separately with `NOT VALID` |
| `DROP COLUMN` | ACCESS EXCLUSIVE | instant | space reclaimed only by later rewrites; breaks code that still uses it |
| `RENAME COLUMN` | ACCESS EXCLUSIVE | instant | breaks code that still uses the old name |
| `ALTER COLUMN SET/DROP DEFAULT` | ACCESS EXCLUSIVE | instant | affects new rows only |
| `ALTER COLUMN DROP NOT NULL` | ACCESS EXCLUSIVE | instant | |
| `ALTER COLUMN SET NOT NULL` | ACCESS EXCLUSIVE | **scan** | PG 12+: no scan if a validated `CHECK (c IS NOT NULL)` exists |
| `ALTER COLUMN TYPE` | ACCESS EXCLUSIVE | **rewrite** in general | no rewrite for binary-coercible changes: `varchar(n)` to `varchar(m>n)` or `text`, `numeric(p,s)` to `numeric(p2>p,s)`, `timestamp` to `timestamptz` when the session TimeZone is UTC (PG 12+). `int` to `bigint` **always rewrites**. |
| `ALTER COLUMN SET STATISTICS` | SHARE UPDATE EXCLUSIVE | instant | |

### Constraints and indexes

| Statement | Lock | Cost | Notes |
|---|---|---|---|
| `CREATE INDEX` | SHARE | **build** | blocks writes for the whole build |
| `CREATE INDEX CONCURRENTLY` | SHARE UPDATE EXCLUSIVE | build, online | not inside a transaction; waits for older transactions; on failure leaves an INVALID index to drop |
| `DROP INDEX` | ACCESS EXCLUSIVE (on the table) | instant | waits in the lock queue like any DDL |
| `DROP INDEX CONCURRENTLY` | SHARE UPDATE EXCLUSIVE | online | not inside a transaction |
| `REINDEX` | SHARE on the table, ACCESS EXCLUSIVE on the index | **build** | queries that would use the index block too |
| `REINDEX CONCURRENTLY` (12+) | SHARE UPDATE EXCLUSIVE | online | not inside a transaction |
| `ADD CONSTRAINT ... CHECK (...)` | ACCESS EXCLUSIVE | **scan** | |
| `ADD CONSTRAINT ... CHECK (...) NOT VALID` | ACCESS EXCLUSIVE | instant | new and updated rows are checked from now on |
| `ADD CONSTRAINT ... FOREIGN KEY` | SHARE ROW EXCLUSIVE on **both tables** | **scan** | |
| `ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID` | SHARE ROW EXCLUSIVE on both | instant | |
| `VALIDATE CONSTRAINT` | SHARE UPDATE EXCLUSIVE (+ ROW SHARE on the referenced table) | scan, online | must be in a **different transaction** from the `ADD ... NOT VALID`, or the stronger lock is still held |
| `ADD UNIQUE (...)` / `ADD PRIMARY KEY (...)` | ACCESS EXCLUSIVE | **build** | |
| `ADD CONSTRAINT ... UNIQUE USING INDEX idx` | ACCESS EXCLUSIVE | instant | build `idx` CONCURRENTLY first |
| `ADD CONSTRAINT ... PRIMARY KEY USING INDEX idx` | ACCESS EXCLUSIVE | instant **if** the columns are already NOT NULL, else scan | |
| `ADD CONSTRAINT ... EXCLUDE` | ACCESS EXCLUSIVE | **build + scan** | no `NOT VALID`, no `USING INDEX` |
| `DROP CONSTRAINT` | ACCESS EXCLUSIVE | instant | |
| `ADD CONSTRAINT ... NOT NULL ... NOT VALID` (PG 18+) | ACCESS EXCLUSIVE | instant | then `VALIDATE CONSTRAINT`; an alternative to the CHECK trick |

### Tables and others

| Statement | Lock | Cost |
|---|---|---|
| `CREATE TABLE` | none on existing tables (a `REFERENCES` takes SHARE ROW EXCLUSIVE on the referenced table, briefly) | instant |
| `DROP TABLE`, `TRUNCATE` | ACCESS EXCLUSIVE | instant (data gone) |
| `ALTER TABLE ... RENAME TO` | ACCESS EXCLUSIVE | instant (breaks old code) |
| `VACUUM FULL`, `CLUSTER` | ACCESS EXCLUSIVE | **rewrite** (use `pg_repack` / `pg_squeeze` online) |
| `ALTER TABLE ... SET TABLESPACE` / `SET LOGGED` / `SET UNLOGGED` | ACCESS EXCLUSIVE | **rewrite** |
| `CREATE TRIGGER` | SHARE ROW EXCLUSIVE | instant |
| `ALTER TYPE ... ADD VALUE` (enum) | ACCESS EXCLUSIVE on the type | instant; not in a transaction before PG 12; the new value cannot be used in the same transaction |
| `REFRESH MATERIALIZED VIEW` | ACCESS EXCLUSIVE on the view | full recompute; `CONCURRENTLY` needs a unique index and takes EXCLUSIVE |
| `ATTACH PARTITION` | SHARE UPDATE EXCLUSIVE on the parent (12+), ACCESS EXCLUSIVE on the partition | scan of the partition unless a matching validated CHECK exists |
| `DETACH PARTITION` | ACCESS EXCLUSIVE on the parent; `CONCURRENTLY` (14+) is online | |

## 4. Version differences

| Version | Change that matters for migrations |
|---|---|
| 11 | `ADD COLUMN ... DEFAULT <non-volatile>` no longer rewrites. Procedures can `COMMIT` (batched backfills in SQL). |
| 12 | `REINDEX CONCURRENTLY`. `SET NOT NULL` skips the scan when a validated `CHECK (c IS NOT NULL)` exists. `ALTER TYPE ... ADD VALUE` allowed in a transaction. `timestamp` to `timestamptz` without rewrite when TimeZone is UTC. |
| 14 | `DETACH PARTITION CONCURRENTLY`. |
| 18 | `NOT NULL` constraints can be added `NOT VALID` and validated later. Generated columns are `VIRTUAL` by default (instant to add). `uuidv7()`. |

## 5. Useful queries

Who blocks whom right now:

```sql
SELECT pid, pg_blocking_pids(pid) AS blocked_by, state, now() - query_start AS running_for, left(query, 80)
FROM pg_stat_activity
WHERE cardinality(pg_blocking_pids(pid)) > 0;
```

Long-running transactions that would make a migration wait (check before deploying DDL):

```sql
SELECT pid, now() - xact_start AS xact_age, state, left(query, 80)
FROM pg_stat_activity
WHERE xact_start IS NOT NULL AND now() - xact_start > interval '30 seconds'
ORDER BY xact_age DESC;
```

Table sizes (decide how careful to be):

```sql
SELECT relname, n_live_tup, pg_size_pretty(pg_total_relation_size(relid)) AS total_size
FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 20;
```

Invalid indexes left by a failed `CREATE INDEX CONCURRENTLY`:

```sql
SELECT indexrelid::regclass FROM pg_index WHERE NOT indisvalid;
```
