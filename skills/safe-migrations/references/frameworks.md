# Migration tools: see the SQL, control the transaction, avoid the footguns

For each tool: how to **print the SQL** it will run (lint that, not the DSL), how to **run a migration outside a transaction** (needed for `CONCURRENTLY`), the safe idioms, and what the tool does behind your back. APIs move between versions: check the project's installed version before relying on an option.

General rule: most tools wrap each migration in a transaction, so the linter's default `--transaction wrapped` is right. Tools that send a whole `.sql` file as one multi-statement string (Prisma, golang-migrate, Drizzle, ...) also end up in a single **implicit** transaction on PostgreSQL. Either way, a `CONCURRENTLY` statement must sit **alone** in a migration whose transaction is disabled.

## Contents
Rails · Django · Alembic / SQLAlchemy · Prisma · Drizzle · Knex · TypeORM · Sequelize · Laravel · Ecto · EF Core · Flyway · Liquibase · golang-migrate · dbmate · sqitch · Atlas · Related tools

## Rails (ActiveRecord)

- **SQL**: no dry-run; run the migration against a local database and read `log/development.log`, or use the `strong_migrations` gem, which checks migrations at dev time.
- **No transaction**: `disable_ddl_transaction!` in the migration class.
- Safe idioms:
  ```ruby
  class AddIndexToOrdersCustomerId < ActiveRecord::Migration[7.2]
    disable_ddl_transaction!
    def change
      add_index :orders, :customer_id, algorithm: :concurrently, if_not_exists: true
    end
  end
  ```
  - FK: `add_foreign_key :orders, :users, validate: false`, then in another migration `validate_foreign_key :orders, :users`.
  - Check: `add_check_constraint :orders, "amount > 0", name: "orders_amount_positive", validate: false`, then `validate_check_constraint :orders, name: "orders_amount_positive"`.
  - Reference: `add_reference :orders, :coupon, index: { algorithm: :concurrently }, foreign_key: { validate: false }` (with `disable_ddl_transaction!`).
  - Lock timeout: `execute "SET lock_timeout = '5s'"`, or `StrongMigrations.lock_timeout = 10.seconds` with lock-timeout retries.
- Footguns: `change_column` rewrites; `change_column_null false` scans under ACCESS EXCLUSIVE; `rename_column` breaks running code; dropping a column without `self.ignored_columns` first makes running servers fail (ActiveRecord caches the column list).

## Django

- **SQL**: `python manage.py sqlmigrate <app> <migration_number>`.
- **No transaction**: `atomic = False` on the `Migration` class.
- Safe idioms:
  ```python
  from django.contrib.postgres.operations import AddIndexConcurrently

  class Migration(migrations.Migration):
      atomic = False
      dependencies = [("shop", "0012_previous")]
      operations = [
          AddIndexConcurrently(
              "order", models.Index(fields=["customer", "created_at"], name="order_customer_created_idx")),
      ]
  ```
  - `RemoveIndexConcurrently` to drop.
  - Check constraints: `AddConstraintNotValid` + `ValidateConstraint` (`django.contrib.postgres.operations`, Django 4.0+), in separate migrations.
  - Anything else: `migrations.SeparateDatabaseAndState(database_operations=[RunSQL(...)], state_operations=[AddField(...)])`, so Django's model state stays correct while you control the SQL.
  - Lock timeout: `migrations.RunSQL("SET LOCAL lock_timeout = '5s'", migrations.RunSQL.noop)` as the first operation of an atomic migration (`SET LOCAL` ends with the transaction; a plain `SET` would stick to the connection).
- Footguns:
  - **A new `ForeignKey` creates an index (non-concurrently) and a validated FK constraint** in the same transaction: on a big table, that blocks writes during both. Safe pattern: `SeparateDatabaseAndState` with `ADD COLUMN` (nullable) and `ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID DEFERRABLE INITIALLY DEFERRED`, then a non-atomic migration with `CREATE INDEX CONCURRENTLY`, then `VALIDATE CONSTRAINT`. Or `db_index=False` and add the index with `AddIndexConcurrently`.
  - `AlterField(null=False)` runs `SET NOT NULL` (scan under ACCESS EXCLUSIVE).
  - Renaming a field in the model generates `RENAME COLUMN`; use `db_column="old_name"` to rename only in Python.
  - Removing a field: old processes still `SELECT` it. Remove it from the model state first (`SeparateDatabaseAndState`), drop the column in a later release.
- Helpers: `django-pg-zero-downtime-migrations` (a database backend that applies the safe patterns automatically) and `django-migration-linter`.

## Alembic / SQLAlchemy

- **SQL**: offline mode, `alembic upgrade <from>:<to> --sql`.
- **No transaction**: inside the migration,
  ```python
  def upgrade():
      with op.get_context().autocommit_block():
          op.create_index("orders_customer_id_idx", "orders", ["customer_id"],
                          postgresql_concurrently=True, if_not_exists=True)
  ```
  (`transaction_per_migration = True` in `env.py` keeps other migrations isolated.)
- FK / CHECK `NOT VALID` and `VALIDATE`: `op.execute("ALTER TABLE ... NOT VALID")`.
- Lock timeout: `op.execute("SET LOCAL lock_timeout = '5s'")`.
- Footguns: autogenerate turns a rename into drop + add (data loss); `alter_column(nullable=False)` is `SET NOT NULL`; `alter_column(type_=...)` rewrites.

## Prisma

- **SQL**: the `migration.sql` file in `prisma/migrations/<timestamp>_<name>/`. Create it **without applying** with `prisma migrate dev --create-only`, edit it, then apply. `prisma migrate diff ... --script` prints the SQL between two states (see `prisma migrate diff --help` for your version's flags).
- **Transactions**: a `migration.sql` is sent as one multi-statement batch, which PostgreSQL runs as one implicit transaction. Put `CREATE INDEX CONCURRENTLY` in its own migration directory, as the only statement.
- Footguns:
  - **Renaming a field or model makes Prisma generate `DROP COLUMN` + `ADD COLUMN`: data loss.** To rename only in code: `primaryEmail String @map("email")` (column) or `@@map("old_table")` (table), and no migration at all. For a real rename, edit the SQL to expand / contract.
  - `@unique` generates `CREATE UNIQUE INDEX` (non-concurrent): edit it to `CONCURRENTLY` in its own migration.
  - Making a field required on existing data generates `SET NOT NULL` (scan) or fails.
  - Changing `Int` to `BigInt` generates `ALTER COLUMN ... TYPE BIGINT` (rewrite).

## Drizzle

- **SQL**: `drizzle-kit generate` writes plain `.sql` files (statements separated by `--> statement-breakpoint`): edit them before applying. Avoid `drizzle-kit push` on production (no reviewable SQL).
- Check how your migrator runs files: the built-in migrator applies pending migrations inside a transaction, so run `CONCURRENTLY` statements separately (e.g. with `psql`) and keep them idempotent (`IF NOT EXISTS`).
- Footguns: renames are interactive in `generate`: answer "rename", not "create + drop", or you lose data.

## Knex

- **SQL**: `.toSQL()` / `.toString()` on schema builders, or `DEBUG=knex:query`.
- **No transaction**: `exports.config = { transaction: false };` in the migration file.
- Concurrent index: `knex.raw('CREATE INDEX CONCURRENTLY IF NOT EXISTS ...')`.

## TypeORM

- **SQL**: migrations contain the SQL (`queryRunner.query(...)`); `typeorm migration:generate --dryrun` prints what would be generated (check your version's flags).
- **No transaction**: `public transaction = false;` on the migration class (or CLI `--transaction each|none`).
- Footguns: `synchronize: true` in production applies schema diffs without review, never use it there. Renaming an entity property drops and re-adds the column unless you set `@Column({ name: "old_name" })`.

## Sequelize

- **SQL**: `logging: console.log` on the connection prints every statement.
- Transactions: migrations are not wrapped unless you wrap them. Concurrent index: `queryInterface.addIndex("orders", ["customer_id"], { concurrently: true })`.

## Laravel

- **SQL**: `php artisan migrate --pretend`.
- **No transaction**: `public $withinTransaction = false;` on the migration class (PostgreSQL migrations are transactional by default).
- Concurrent index: `DB::statement('CREATE INDEX CONCURRENTLY IF NOT EXISTS ...')`.
- Footguns: `->change()` on a column type rewrites; `->renameColumn()` breaks running code.

## Ecto (Elixir)

- **SQL**: `mix ecto.migrate --log-migrations-sql` (run against a dev database).
- **No transaction**: `@disable_ddl_transaction true` and `@disable_migration_lock true`.
- Safe idioms: `create index(:orders, [:customer_id], concurrently: true)`; `references(:users, validate: false)` then `execute "ALTER TABLE orders VALIDATE CONSTRAINT orders_user_id_fkey"`; `create constraint(:orders, :amount_positive, check: "amount > 0", validate: false)`.
- The "Safe Ecto Migrations" guide (fly.io / David Bernheisel) covers these in depth.

## Entity Framework Core (Npgsql)

- **SQL**: `dotnet ef migrations script <from> <to>` (add `--idempotent` for deploy scripts).
- Concurrent index: `HasIndex(...).IsCreatedConcurrently()` (Npgsql), or `migrationBuilder.Sql("CREATE INDEX CONCURRENTLY ...", suppressTransaction: true)`.
- Footguns: changing a property type generates `ALTER COLUMN TYPE` (rewrite); review the generated script, not only the C# migration.

## Flyway

- Plain SQL files, each versioned migration in a transaction on PostgreSQL.
- Keep a `CREATE INDEX CONCURRENTLY` alone in its own versioned file and run it outside a transaction (script config file `V12__add_index.sql.conf` with `executeInTransaction=false`). Do not mix transactional and non-transactional statements in one file.

## Liquibase

- **SQL**: `liquibase update-sql`.
- **No transaction**: `runInTransaction="false"` on the changeSet (YAML: `runInTransaction: false`).

## golang-migrate

- Plain `.up.sql` / `.down.sql` files. A file is executed as one multi-statement string, so PostgreSQL runs it as one implicit transaction: `CONCURRENTLY` must be the only statement in its file.

## dbmate

- Each migration runs in a transaction; opt out per file with `-- migrate:up transaction:false`.

## sqitch

- You write `BEGIN;` / `COMMIT;` yourself in deploy scripts (the default template adds them). Remove them for a `CONCURRENTLY` change and keep it alone in its change.

## Atlas

- `atlas migrate lint` has its own destructive-change and locking checks: run it alongside this linter if the project already uses Atlas.

## Related tools

- `strong_migrations` (Rails), `django-pg-zero-downtime-migrations` (Django), `squawk` (PostgreSQL linter, Rust): established linters; if the project already uses one, keep it and use this skill for the rewriting and rollout plan.
- `pgroll` and `reshape`: tools that automate expand / contract with views and triggers.
- `pg_repack` / `pg_squeeze`: online table rewrites (bloat, `VACUUM FULL` replacement).
- MySQL: `gh-ost`, `pt-online-schema-change` (see `mysql.md`).
