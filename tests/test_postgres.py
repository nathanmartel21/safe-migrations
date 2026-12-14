"""Integration tests on a real PostgreSQL (Docker).

1. "Claims": every lock / rewrite / failure the linter and the references assert
   is checked against a real server with lock_probe.
2. "Recipes": the safe recipes from references/recipes.md run end to end, step
   by step (each step = one migration), and pass the linter.

Skipped when Docker is unavailable. Versions: SAFE_MIGRATIONS_PG_VERSIONS="12 16 17" (default "16").
"""
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "skills", "safe-migrations", "scripts")
sys.path.insert(0, SCRIPTS)

import lock_probe  # noqa: E402
from lint_migration import lint_sql, split_statements  # noqa: E402

VERSIONS = os.environ.get("SAFE_MIGRATIONS_PG_VERSIONS", "16").split()
ROWS = int(os.environ.get("SAFE_MIGRATIONS_ROWS", "50000"))

SETUP = f"""
DROP SCHEMA public CASCADE; CREATE SCHEMA public;
CREATE EXTENSION IF NOT EXISTS pgcrypto;  -- gen_random_uuid() before PostgreSQL 13
CREATE TABLE users (id serial PRIMARY KEY, fullname text, email text, plan text);
INSERT INTO users (fullname, email) SELECT 'user ' || g, 'u' || g || '@x.io' FROM generate_series(1, {ROWS}) g;
CREATE TABLE orders (id serial PRIMARY KEY, user_id int, amount int NOT NULL DEFAULT 1);
INSERT INTO orders (user_id) SELECT (g % {ROWS}) + 1 FROM generate_series(1, {ROWS}) g;
CREATE TABLE customers (id serial PRIMARY KEY, name text);
INSERT INTO customers (name) SELECT 'c' || g FROM generate_series(1, 100) g;
"""


def docker_ok():
    return shutil.which("docker") and subprocess.run(
        ["docker", "version"], capture_output=True).returncode == 0


class PG:
    def __init__(self, version):
        self.version = version
        self.name = lock_probe.start_container(version)

    def close(self):
        lock_probe.stop_container(self.name)

    def reset(self):
        r = lock_probe.psql(self.name, SETUP)
        assert r.returncode == 0, r.stderr

    def probe(self, sql):
        stmts = split_statements(sql)
        r = lock_probe.psql(self.name, lock_probe.build_script(stmts))
        return lock_probe.parse(r.stdout, r.stderr, stmts)

    def query(self, sql):
        r = lock_probe.psql(self.name, sql)
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()


@unittest.skipUnless(docker_ok(), "docker not available")
class TestOnPostgres(unittest.TestCase):
    pgs = {}

    @classmethod
    def setUpClass(cls):
        for v in VERSIONS:
            cls.pgs[v] = PG(v)

    @classmethod
    def tearDownClass(cls):
        for pg in cls.pgs.values():
            pg.close()

    def each(self):
        for v, pg in self.pgs.items():
            pg.reset()
            yield v, pg

    # ---- claims ---------------------------------------------------------
    def assertClaim(self, pg, sql, table, lock=None, rewrite=None, fails=False):
        res = pg.probe(sql)[-1]
        if fails:
            self.assertIsNotNone(res["error"], sql)
            return
        self.assertIsNone(res["error"], f"{sql}: {res['error']}")
        if lock:
            self.assertEqual(res["strongest"].get(table), lock, sql)
        if rewrite is not None:
            self.assertEqual(table in res["rewritten"], rewrite, sql)

    def test_claims(self):
        cases = [
            ("CREATE INDEX i ON users (email)", "users", "ShareLock", False, False),
            ("ALTER TABLE users ADD COLUMN c text", "users", "AccessExclusiveLock", False, False),
            ("ALTER TABLE users ADD COLUMN c text NOT NULL DEFAULT 'x'", "users", "AccessExclusiveLock", False, False),
            ("ALTER TABLE users ADD COLUMN c timestamptz DEFAULT now()", "users", "AccessExclusiveLock", False, False),
            ("ALTER TABLE users ADD COLUMN c uuid DEFAULT gen_random_uuid()", "users", "AccessExclusiveLock", True, False),
            ("ALTER TABLE users ADD COLUMN c bigserial", "users", "AccessExclusiveLock", True, False),
            ("ALTER TABLE users ADD COLUMN c int GENERATED ALWAYS AS (id * 2) STORED", "users", "AccessExclusiveLock", True, False),
            ("ALTER TABLE users ADD COLUMN c int NOT NULL", "users", None, None, True),
            ("ALTER TABLE users ALTER COLUMN id TYPE bigint", "users", "AccessExclusiveLock", True, False),
            ("ALTER TABLE users ALTER COLUMN fullname TYPE varchar(300)", "users", "AccessExclusiveLock", True, False),
            ("ALTER TABLE users ALTER COLUMN email SET NOT NULL", "users", "AccessExclusiveLock", False, False),
            ("ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users (id)", "orders", "ShareRowExclusiveLock", False, False),
            ("ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users (id)", "users", "ShareRowExclusiveLock", False, False),
            ("ALTER TABLE orders ADD CONSTRAINT pos CHECK (amount > 0)", "orders", "AccessExclusiveLock", False, False),
            ("ALTER TABLE users ADD CONSTRAINT email_key UNIQUE (email)", "users", "AccessExclusiveLock", False, False),
            ("ALTER TABLE users RENAME COLUMN fullname TO display_name", "users", "AccessExclusiveLock", False, False),
            ("VACUUM FULL users", "users", None, True, False),
            ("CLUSTER users USING users_pkey", "users", "AccessExclusiveLock", True, False),
        ]
        for v, pg in self.each():
            for sql, table, lock, rewrite, fails in cases:
                with self.subTest(pg=v, sql=sql, table=table):
                    pg.reset()
                    self.assertClaim(pg, sql, table, lock, rewrite, fails)

    def test_validate_takes_weak_lock(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                pg.probe("ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users (id) NOT VALID")
                res = pg.probe("ALTER TABLE orders VALIDATE CONSTRAINT fk")[-1]
                self.assertIsNone(res["error"])
                self.assertEqual(res["strongest"]["orders"], "ShareUpdateExclusiveLock")

    def test_concurrently_fails_in_transaction(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                r = lock_probe.psql(pg.name, "BEGIN; CREATE INDEX CONCURRENTLY i ON users (email); COMMIT;")
                self.assertIn("cannot run inside a transaction block", r.stderr)
                # a multi-statement string is an implicit transaction (golang-migrate, Prisma)
                r = subprocess.run(["docker", "exec", pg.name, "psql", "-U", "postgres", "-h", "127.0.0.1", "-c",
                                    "SET lock_timeout = '5s'; CREATE INDEX CONCURRENTLY i ON users (email);"],
                                   capture_output=True, text=True)
                self.assertNotEqual(r.returncode, 0)

    # ---- recipes --------------------------------------------------------
    def run_steps(self, pg, steps, lint_ok=True):
        for i, step in enumerate(steps, 1):
            if lint_ok:
                errors = [f for f in lint_sql(step, f"step{i}.sql", pg_version=int(pg.version))
                          if f.severity == "error"]
                self.assertEqual(errors, [], f"step {i} fails the linter:\n{step}")
            r = lock_probe.psql(pg.name, step)
            self.assertEqual(r.returncode, 0, f"step {i} failed:\n{step}\n{r.stderr}")

    def test_recipe_create_index(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                self.run_steps(pg, ["-- safe-migrations: no-transaction\n"
                                    "CREATE INDEX CONCURRENTLY IF NOT EXISTS users_email_idx ON users (email);"])
                self.assertEqual(pg.query("SELECT count(*) FROM pg_index WHERE NOT indisvalid"), "0")

    def test_recipe_volatile_default_and_backfill(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                self.run_steps(pg, [
                    "SET lock_timeout = '5s'; ALTER TABLE users ADD COLUMN public_id uuid;"
                    " ALTER TABLE users ALTER COLUMN public_id SET DEFAULT gen_random_uuid();",
                    """-- safe-migrations: no-transaction
                    CREATE OR REPLACE PROCEDURE backfill_public_id(batch_size int DEFAULT 5000)
                    LANGUAGE plpgsql AS $$
                    DECLARE last_id bigint := 0; max_id bigint;
                    BEGIN
                      SELECT coalesce(max(id), 0) INTO max_id FROM users;
                      WHILE last_id < max_id LOOP
                        UPDATE users SET public_id = gen_random_uuid()
                        WHERE id > last_id AND id <= last_id + batch_size AND public_id IS NULL;
                        last_id := last_id + batch_size;
                        COMMIT;
                      END LOOP;
                    END $$;
                    CALL backfill_public_id();
                    DROP PROCEDURE backfill_public_id(int);""",
                ])
                self.assertEqual(pg.query("SELECT count(*) FROM users WHERE public_id IS NULL"), "0")

    def test_recipe_not_null(self):
        for v, pg in self.each():
            if int(v) < 12:
                continue
            with self.subTest(pg=v):
                pg.query("UPDATE users SET plan = 'free'")
                self.run_steps(pg, [
                    "SET lock_timeout = '5s'; ALTER TABLE users ADD CONSTRAINT users_plan_not_null "
                    "CHECK (plan IS NOT NULL) NOT VALID;",
                    "ALTER TABLE users VALIDATE CONSTRAINT users_plan_not_null;",
                ])
                # step 3 is linted as part of the whole sequence (it relies on step 2)
                self.run_steps(pg, ["SET lock_timeout = '5s'; ALTER TABLE users ALTER COLUMN plan SET NOT NULL;"
                                    " ALTER TABLE users DROP CONSTRAINT users_plan_not_null;"], lint_ok=False)
                self.assertEqual(pg.query("SELECT attnotnull FROM pg_attribute WHERE attrelid = 'users'::regclass "
                                          "AND attname = 'plan'"), "t")

    def test_recipe_foreign_key_and_check(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                self.run_steps(pg, [
                    "SET lock_timeout = '5s'; ALTER TABLE orders ADD CONSTRAINT orders_user_id_fkey "
                    "FOREIGN KEY (user_id) REFERENCES users (id) NOT VALID;",
                    "ALTER TABLE orders VALIDATE CONSTRAINT orders_user_id_fkey;",
                    "SET lock_timeout = '5s'; ALTER TABLE orders ADD CONSTRAINT orders_amount_positive "
                    "CHECK (amount > 0) NOT VALID;",
                    "ALTER TABLE orders VALIDATE CONSTRAINT orders_amount_positive;",
                ])
                self.assertEqual(pg.query("SELECT bool_and(convalidated) FROM pg_constraint "
                                          "WHERE conrelid = 'orders'::regclass AND contype IN ('f', 'c')"), "t")

    def test_recipe_unique_using_index(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                self.run_steps(pg, [
                    "-- safe-migrations: no-transaction\n"
                    "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS users_email_key ON users (email);",
                    "SET lock_timeout = '5s'; ALTER TABLE users ADD CONSTRAINT users_email_key "
                    "UNIQUE USING INDEX users_email_key;",
                ])

    def test_recipe_int_to_bigint_primary_key(self):
        steps = [
            """SET lock_timeout = '5s';
            ALTER TABLE orders ADD COLUMN id_new bigint;
            CREATE FUNCTION orders_sync_id_new() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN NEW.id_new := NEW.id; RETURN NEW; END $$;
            CREATE TRIGGER orders_sync_id_new BEFORE INSERT OR UPDATE ON orders
              FOR EACH ROW EXECUTE FUNCTION orders_sync_id_new();""",
            f"UPDATE orders SET id_new = id WHERE id > 0 AND id <= {ROWS} AND id_new IS NULL;",
            "-- safe-migrations: no-transaction\n"
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS orders_id_new_key ON orders (id_new);",
            "SET lock_timeout = '5s'; ALTER TABLE orders ADD CONSTRAINT orders_id_new_not_null "
            "CHECK (id_new IS NOT NULL) NOT VALID;",
            "ALTER TABLE orders VALIDATE CONSTRAINT orders_id_new_not_null;",
        ]
        swap = """BEGIN;
            SET LOCAL lock_timeout = '5s';
            ALTER TABLE orders ALTER COLUMN id_new SET NOT NULL;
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
            COMMIT;"""
        for v, pg in self.each():
            if int(v) < 12:
                continue
            with self.subTest(pg=v):
                self.run_steps(pg, steps)
                res = pg.probe(swap)
                self.assertTrue(all(r["error"] is None for r in res), res)
                self.assertFalse(any(r["rewritten"] for r in res), "the swap must not rewrite the table")
                pg.query("ALTER TABLE orders ALTER COLUMN id_old DROP NOT NULL;"
                         "INSERT INTO orders (user_id) VALUES (1);")
                self.assertEqual(pg.query("SELECT format_type(atttypid, atttypmod) FROM pg_attribute "
                                          "WHERE attrelid = 'orders'::regclass AND attname = 'id'"), "bigint")
                self.assertEqual(pg.query(f"SELECT max(id) FROM orders"), str(ROWS + 1))

    def test_recipe_rename_table_with_view(self):
        for v, pg in self.each():
            with self.subTest(pg=v):
                r = lock_probe.psql(pg.name, """BEGIN; SET LOCAL lock_timeout = '5s';
                    ALTER TABLE customers RENAME TO clients;
                    CREATE VIEW customers AS SELECT * FROM clients; COMMIT;
                    INSERT INTO customers (name) VALUES ('via old name');
                    UPDATE customers SET name = 'renamed' WHERE name = 'via old name';""")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(pg.query("SELECT count(*) FROM clients WHERE name = 'renamed'"), "1")


if __name__ == "__main__":
    unittest.main()
