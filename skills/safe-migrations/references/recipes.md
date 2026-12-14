# Safe recipes (PostgreSQL)

Each recipe gives the unsafe version, then the safe one, split into **migrations** (files the migration tool runs) and **deploys** (application releases). "Phase" means a separate migration, usually a separate release. The recipes marked *(tested)* are executed on a real PostgreSQL by the repository's test suite.

## Contents
- [Always set a lock timeout](#always-set-a-lock-timeout)
- [Create an index](#create-an-index)
- [Drop an index](#drop-an-index)
- [Add a column with a default](#add-a-column-with-a-default)
- [Add a NOT NULL column](#add-a-not-null-column)
- [Make a column NOT NULL](#make-a-column-not-null)
- [Add a foreign key](#add-a-foreign-key)
- [Add a check constraint](#add-a-check-constraint)
- [Add a unique constraint or primary key](#add-a-unique-constraint-or-primary-key)
- [Change a column type](#change-a-column-type)
- [Rename a column](#rename-a-column)
- [Rename a table](#rename-a-table)
- [Drop a column](#drop-a-column)
- [Backfill data](#backfill-data)
- [Add an enum value](#add-an-enum-value)

---

## Always set a lock timeout

Every migration that touches an existing table starts with:

```sql
SET LOCAL lock_timeout = '5s';         -- give up instead of queueing everyone behind us
SET LOCAL statement_timeout = '15min'; -- optional: cap a statement that turns out to be slow
```

Prefer `SET LOCAL lock_timeout = '5s'` whenever the migration runs in a transaction (explicit `BEGIN`, or a runner that wraps the file): it ends with the transaction. Migration runners usually reuse **one connection** for every pending migration, so a plain `SET` leaks into the following files. A leaked `lock_timeout` applies to a later `CREATE INDEX CONCURRENTLY` too, which can then abort half-way and leave an INVALID index. In a non-transactional file (the one holding `CONCURRENTLY`), either set nothing or `RESET lock_timeout` at the end.

Pick the timeout from your latency budget: 2-5 s on a busy OLTP table, more on a quiet one. The recipes below write `SET lock_timeout` for brevity: use `SET LOCAL` when your runner wraps the file in a transaction (a `SET LOCAL` outside a transaction does nothing).

A lock timeout makes the migration **fail** instead of freezing the table, so it needs a retry. Retry only migrations that are transactional (all-or-nothing) or idempotent (`IF NOT EXISTS`, ...):

```bash
for attempt in 1 2 3 4 5; do
  psql -v ON_ERROR_STOP=1 -f migration.sql && break
  echo "lock timeout, retrying in $((attempt * 10))s"; sleep $((attempt * 10))
done
```

Many tools have a setting for this (Rails `strong_migrations` lock timeout retries, `django-pg-zero-downtime-migrations` `ZERO_DOWNTIME_MIGRATIONS_LOCK_TIMEOUT`). Also deploy DDL away from long-running jobs (reports, `pg_dump`, analytics): check `pg_stat_activity` first (see `postgres-locks.md`).

## Create an index

Unsafe (blocks writes for the whole build):

```sql
CREATE INDEX orders_customer_id_idx ON orders (customer_id);
```

Safe *(tested)*: one migration, **without** a transaction:

```sql
CREATE INDEX CONCURRENTLY IF NOT EXISTS orders_customer_id_idx ON orders (customer_id);
```

- It cannot run inside a transaction block: disable the tool's transaction for this migration (`frameworks.md`) and keep it alone in its file.
- It waits for every transaction that started before it; a long-running transaction delays it (but does not block the app).
- If it fails (deadlock, unique violation, cancel), it leaves an **INVALID** index that still slows down writes. Drop it and retry:

```sql
DROP INDEX CONCURRENTLY IF EXISTS orders_customer_id_idx;
```

- On a new, empty table created in the same migration, a plain `CREATE INDEX` is fine.

## Drop an index

```sql
DROP INDEX CONCURRENTLY IF EXISTS orders_customer_id_idx;   -- no transaction
```

## Add a column with a default

On PostgreSQL 11+, a constant (or stable, like `now()`) default is instant:

```sql
SET lock_timeout = '5s';
ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free';   -- instant, safe
```

A **volatile** default (`gen_random_uuid()`, `random()`, `clock_timestamp()`, a sequence) or a PostgreSQL < 11 database rewrites the table. Safe version *(tested)*:

```sql
-- migration 1
SET lock_timeout = '5s';
ALTER TABLE users ADD COLUMN public_id uuid;                          -- instant
ALTER TABLE users ALTER COLUMN public_id SET DEFAULT gen_random_uuid(); -- new rows only, instant
-- then: backfill existing rows in batches (see "Backfill data")
-- gen_random_uuid() is built in since PostgreSQL 13; on 12 and older: CREATE EXTENSION pgcrypto;
-- migration 2 (after the backfill): make it NOT NULL (see "Make a column NOT NULL")
```

## Add a NOT NULL column

`ADD COLUMN c text NOT NULL` without a default fails on a non-empty table. Either:
- give it a constant default (instant on 11+, see above), or
- add it nullable, deploy code that writes it, backfill, then [make it NOT NULL](#make-a-column-not-null).

Watch out for old code: while the old release still runs, it inserts rows without the new column. A NOT NULL column without a default makes those inserts fail. Add the default, or add the constraint only after every running release writes the column.

## Make a column NOT NULL

Unsafe (ACCESS EXCLUSIVE during a full scan):

```sql
ALTER TABLE users ALTER COLUMN plan SET NOT NULL;
```

Safe on PostgreSQL 12+ *(tested)*, three migrations:

```sql
-- migration 1: instant
SET lock_timeout = '5s';
ALTER TABLE users ADD CONSTRAINT users_plan_not_null CHECK (plan IS NOT NULL) NOT VALID;
```

```sql
-- migration 2: scans, but only takes SHARE UPDATE EXCLUSIVE (reads and writes continue)
ALTER TABLE users VALIDATE CONSTRAINT users_plan_not_null;
```

```sql
-- migration 3: instant, PostgreSQL uses the validated CHECK instead of scanning
SET lock_timeout = '5s';
ALTER TABLE users ALTER COLUMN plan SET NOT NULL;
ALTER TABLE users DROP CONSTRAINT users_plan_not_null;
```

Migrations 2 and 3 may share a file **only** if the runner does not wrap the file in one transaction. Migration 1 and 2 must never share a transaction (the ACCESS EXCLUSIVE lock from step 1 would be held during the scan).

On PostgreSQL 18+ you can also do `ALTER TABLE users ADD CONSTRAINT users_plan_not_null NOT NULL plan NOT VALID;` then `VALIDATE CONSTRAINT`.

## Add a foreign key

Unsafe (blocks writes on **both** tables while scanning):

```sql
ALTER TABLE orders ADD CONSTRAINT orders_user_id_fkey FOREIGN KEY (user_id) REFERENCES users (id);
```

Safe *(tested)*, two migrations:

```sql
-- migration 1: instant
SET lock_timeout = '5s';
ALTER TABLE orders ADD CONSTRAINT orders_user_id_fkey
  FOREIGN KEY (user_id) REFERENCES users (id) NOT VALID;
```

```sql
-- migration 2: online scan (SHARE UPDATE EXCLUSIVE on orders, ROW SHARE on users)
ALTER TABLE orders VALIDATE CONSTRAINT orders_user_id_fkey;
```

Index the referencing column (`orders.user_id`) **concurrently** if it is not already indexed: deletes on `users` scan `orders` otherwise. Some ORMs (Django) create this index automatically and non-concurrently.

When adding a *new* column with a FK: add the column (nullable, no `REFERENCES`), then the FK `NOT VALID`, then validate.

## Add a check constraint

Same pattern as foreign keys *(tested)*:

```sql
-- migration 1
SET lock_timeout = '5s';
ALTER TABLE orders ADD CONSTRAINT orders_amount_positive CHECK (amount > 0) NOT VALID;
-- migration 2
ALTER TABLE orders VALIDATE CONSTRAINT orders_amount_positive;
```

## Add a unique constraint or primary key

Unsafe (ACCESS EXCLUSIVE during the index build):

```sql
ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE (email);
```

Safe *(tested)*:

```sql
-- migration 1 (no transaction)
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS users_email_key ON users (email);
```

```sql
-- migration 2: instant
SET lock_timeout = '5s';
ALTER TABLE users ADD CONSTRAINT users_email_key UNIQUE USING INDEX users_email_key;
```

If duplicates exist, migration 1 fails and leaves an INVALID index: drop it, deduplicate, retry. For a primary key, make the columns NOT NULL first ([see above](#make-a-column-not-null)), otherwise `PRIMARY KEY USING INDEX` scans the table.

## Change a column type

Binary-coercible changes are instant: `varchar(n)` to `varchar(m)` with m > n, `varchar` to `text`, raising `numeric` precision. Everything else rewrites the table, including the classic `int` to `bigint`.

Unsafe:

```sql
ALTER TABLE orders ALTER COLUMN id TYPE bigint;   -- rewrite + ACCESS EXCLUSIVE for the whole copy
```

Safe *(tested)*: expand / contract, shown for an `int` primary key that is running out of ids. For a regular column, skip the primary-key and sequence steps.

```sql
-- migration 1: new column, kept in sync by a trigger
SET lock_timeout = '5s';
ALTER TABLE orders ADD COLUMN id_new bigint;
CREATE FUNCTION orders_sync_id_new() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.id_new := NEW.id;
  RETURN NEW;
END $$;
CREATE TRIGGER orders_sync_id_new BEFORE INSERT OR UPDATE ON orders
  FOR EACH ROW EXECUTE FUNCTION orders_sync_id_new();
```

```sql
-- step 2: backfill existing rows in batches (see "Backfill data"):
UPDATE orders SET id_new = id WHERE id > :last_id AND id <= :last_id + 10000 AND id_new IS NULL;
```

```sql
-- migration 3 (no transaction)
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS orders_id_new_key ON orders (id_new);
```

```sql
-- migration 4
SET lock_timeout = '5s';
ALTER TABLE orders ADD CONSTRAINT orders_id_new_not_null CHECK (id_new IS NOT NULL) NOT VALID;
```

```sql
-- migration 5
ALTER TABLE orders VALIDATE CONSTRAINT orders_id_new_not_null;
```

```sql
-- migration 6: the swap, one short transaction, every statement is instant
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE orders ALTER COLUMN id_new SET NOT NULL;           -- no scan: validated CHECK (PG 12+)
ALTER TABLE orders DROP CONSTRAINT orders_id_new_not_null;
ALTER TABLE orders DROP CONSTRAINT orders_pkey;
ALTER TABLE orders ADD CONSTRAINT orders_pkey PRIMARY KEY USING INDEX orders_id_new_key;
ALTER SEQUENCE orders_id_seq AS bigint;
ALTER SEQUENCE orders_id_seq OWNED BY orders.id_new;
ALTER TABLE orders ALTER COLUMN id DROP DEFAULT;
ALTER TABLE orders ALTER COLUMN id_new SET DEFAULT nextval('orders_id_seq');
DROP TRIGGER orders_sync_id_new ON orders;
DROP FUNCTION orders_sync_id_new();
ALTER TABLE orders RENAME COLUMN id TO id_old;
ALTER TABLE orders RENAME COLUMN id_new TO id;
COMMIT;
```

```sql
-- migration 7, in a later release once nothing reads id_old
SET lock_timeout = '5s';
ALTER TABLE orders DROP COLUMN id_old;
```

Notes:
- The renames in the swap are safe here because the name `id` keeps existing with the same values; the linter flags them anyway (suppress with `-- safe-migrations: ignore SM014 swap`).
- Foreign keys that reference `orders.id` depend on `orders_pkey`: migrate them first (new `bigint` column on the referencing table, same pattern), or `DROP CONSTRAINT orders_pkey` fails.
- For an identity column (`GENERATED ... AS IDENTITY`), use `ALTER TABLE ... ALTER COLUMN ... DROP IDENTITY` and add identity on the new column with `START WITH` the current value, instead of moving the sequence.

## Rename a column

The rename itself is instant, but running code breaks. Options, from simplest:

1. **Rename only in the code**, keep the database name: Prisma `primaryEmail String @map("email")`, Django `db_column="email"`, Rails `alias_attribute :primary_email, :email`, SQLAlchemy `primary_email = Column("email", ...)`, TypeORM `@Column({ name: "email" })`, Ecto `field :primary_email, :string, source: :email`. No migration at all.
2. **Expand / contract** when the database name must change:
   1. Migration: add the new column (nullable).
   2. Deploy: code writes **both** columns (or a trigger copies old to new) and reads the old one.
   3. Backfill the new column in batches.
   4. Deploy: code reads the new column, still writes both.
   5. Deploy: code stops using the old column (Rails: `ignored_columns`).
   6. Migration: drop the old column.

   A trigger can replace the dual-write in step 2:

   ```sql
   CREATE FUNCTION users_sync_email() RETURNS trigger LANGUAGE plpgsql AS $$
   BEGIN
     IF TG_OP = 'INSERT' OR NEW.email IS DISTINCT FROM OLD.email THEN
       NEW.primary_email := NEW.email;
     END IF;
     RETURN NEW;
   END $$;
   CREATE TRIGGER users_sync_email BEFORE INSERT OR UPDATE ON users
     FOR EACH ROW EXECUTE FUNCTION users_sync_email();
   ```

3. **Single release with downtime**, only if the user accepts it (internal tool, maintenance window).

Do not trust ORM auto-generated rename migrations: Prisma generates `DROP COLUMN` + `ADD COLUMN` (data loss) unless you edit the SQL.

## Rename a table

Safe *(tested)*: rename and leave a view with the old name in the same transaction; simple views are updatable, so old code keeps reading and writing.

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE customers RENAME TO clients;
CREATE VIEW customers AS SELECT * FROM clients;
COMMIT;
-- later release, once nothing uses "customers":
DROP VIEW customers;
```

`SELECT *` is expanded when the view is created: columns added to `clients` later do not appear in `customers`.

## Drop a column

1. Deploy code that no longer reads or writes the column. ORMs that list every column in their queries need to be told explicitly (Rails `self.ignored_columns += ["col"]`; Django: remove the field with `SeparateDatabaseAndState`, or use `django-deprecate-fields`).
2. Migration in a later release:

```sql
SET lock_timeout = '5s';
ALTER TABLE users DROP COLUMN legacy_flag;   -- instant
```

Dropping a table: same order. Rename it first (`ALTER TABLE x RENAME TO x_to_drop_20261214`) if you want a cheap undo window, and take a backup.

## Backfill data

Never `UPDATE big_table SET ...` in one statement, and never inside the schema migration's transaction. Update in batches of 1k-10k rows, each committed, with a pause, and walk the primary key (keyset) so every batch is an index range scan.

PostgreSQL 11+ procedure *(tested)*. `CALL` it outside a transaction block (it commits per batch):

```sql
CREATE OR REPLACE PROCEDURE backfill_users_plan(batch_size int DEFAULT 5000)
LANGUAGE plpgsql AS $$
DECLARE
  last_id bigint := 0;
  max_id  bigint;
BEGIN
  SELECT coalesce(max(id), 0) INTO max_id FROM users;
  WHILE last_id < max_id LOOP
    UPDATE users SET plan = 'free'
    WHERE id > last_id AND id <= last_id + batch_size AND plan IS NULL;
    last_id := last_id + batch_size;
    COMMIT;
    PERFORM pg_sleep(0.05);   -- let replication and autovacuum keep up
  END LOOP;
END $$;

CALL backfill_users_plan();
DROP PROCEDURE backfill_users_plan(int);
```

Or from the application / a job (any language), the same loop: `UPDATE ... WHERE id > $1 AND id <= $2`, commit, sleep, advance. Make it idempotent (`AND plan IS NULL`) so it can be resumed. Watch replica lag and bloat on very large tables.

## Add an enum value

```sql
ALTER TYPE order_status ADD VALUE IF NOT EXISTS 'refunded';
```

Instant. Before PostgreSQL 12 it cannot run in a transaction block. In every version the new value cannot be *used* in the same transaction that added it. Removing or renaming enum values is not supported online: prefer a `text` column with a `CHECK` constraint, or a lookup table, for values that change.
