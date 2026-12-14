# MySQL / MariaDB (InnoDB)

The scripts in this skill are PostgreSQL-only. For MySQL, apply these rules by reading the migration. The principles from SKILL.md (lock queue, expand/contract, batched backfills, code compatibility) are the same; the mechanics differ.

## Online DDL: always state the algorithm and lock

MySQL picks the cheapest algorithm it can, and silently falls back to copying the table if the cheap one is impossible. Ask for the cheap one explicitly so the statement **fails** instead of copying:

```sql
ALTER TABLE orders ADD COLUMN note VARCHAR(255) NULL, ALGORITHM=INSTANT;
ALTER TABLE orders ADD INDEX orders_customer_id_idx (customer_id), ALGORITHM=INPLACE, LOCK=NONE;
```

| Operation (MySQL 8.0) | Best algorithm | Concurrent DML |
|---|---|---|
| Add column (any position since 8.0.29, last position since 8.0.12) | INSTANT | yes |
| Drop column | INSTANT (8.0.29+), else INPLACE with rebuild | yes |
| Rename column | INSTANT / INPLACE | yes (but breaks running code) |
| Set / drop column default | INSTANT | yes |
| Add secondary index | INPLACE, LOCK=NONE | yes |
| Drop index, rename index | INPLACE (metadata) | yes |
| Add FULLTEXT / SPATIAL index | INPLACE, but LOCK=SHARED | **no writes** |
| Change column type (e.g. INT to BIGINT) | **COPY** | **no writes** |
| Extend VARCHAR within the same length-byte range (< 256 bytes or >= 256 bytes) | INPLACE | yes |
| Make column NOT NULL / NULL | INPLACE with rebuild | yes, but long |
| Add primary key | INPLACE with rebuild | yes, but long |
| Drop primary key | **COPY** | **no writes** |
| Add foreign key | INPLACE only with `foreign_key_checks=0`, else COPY | |
| Change character set | **COPY** | **no writes** |

An INPLACE "rebuild" still rewrites the table and can take hours on big tables, and on a replica the ALTER is replayed **serially**: replication lag for the same duration.

## Metadata locks: the MySQL lock queue

Every DDL needs an exclusive metadata lock (MDL) at its start and end, even INSTANT ones. A long-running transaction or query holding a shared MDL makes the ALTER wait, and every new query on the table queues behind it, exactly like PostgreSQL's lock queue. Set a short wait before DDL and retry:

```sql
SET SESSION lock_wait_timeout = 5;
```

Check for long transactions first: `SELECT * FROM information_schema.innodb_trx ORDER BY trx_started LIMIT 10;`

## Big tables: online schema change tools

For COPY operations or long rebuilds on large tables, use a tool that builds a shadow table and swaps it in:

- `gh-ost` (GitHub): triggerless, uses the binlog; throttles on replica lag; pausable.
- `pt-online-schema-change` (Percona Toolkit): trigger-based.
- PlanetScale / Vitess: non-blocking schema changes built in.

## Backfills

Same as PostgreSQL: batches of 1k-10k rows by primary key range, committed one by one, with a pause, watching replica lag (`SHOW REPLICA STATUS`, `Seconds_Behind_Source`).

## MariaDB differences

MariaDB has its own INSTANT support (10.3+ add column, 10.4+ more operations) and `ALTER ONLINE TABLE`. Check the version's online DDL docs before assuming MySQL 8.0 behaviour.
