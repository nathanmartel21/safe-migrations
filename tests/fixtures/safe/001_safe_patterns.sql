-- safe-migrations: no-transaction
SET lock_timeout = '5s';
CREATE TABLE webhook_deliveries (id bigserial PRIMARY KEY, endpoint_id bigint NOT NULL REFERENCES webhook_endpoints(id), payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX ON webhook_deliveries (endpoint_id);
ALTER TABLE webhook_deliveries ADD COLUMN status text NOT NULL;
ALTER TABLE users ADD COLUMN plan text NOT NULL DEFAULT 'free';
ALTER TABLE users ADD CONSTRAINT users_x_nn CHECK (x IS NOT NULL) NOT VALID;
ALTER TABLE users VALIDATE CONSTRAINT users_x_nn;
ALTER TABLE users ALTER COLUMN x SET NOT NULL;
CREATE INDEX CONCURRENTLY IF NOT EXISTS users_email_idx ON users (email);
ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (user_id) REFERENCES users(id) NOT VALID;
ALTER TABLE orders VALIDATE CONSTRAINT fk;
