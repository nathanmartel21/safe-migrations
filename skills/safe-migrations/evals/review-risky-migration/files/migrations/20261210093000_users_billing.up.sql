ALTER TABLE users RENAME COLUMN fullname TO display_name;
ALTER TABLE users ALTER COLUMN id TYPE bigint;
CREATE INDEX idx_users_email_lower ON users (lower(email));
ALTER TABLE users ADD COLUMN plan text;
UPDATE users SET plan = 'free';
ALTER TABLE users ALTER COLUMN plan SET NOT NULL;
ALTER TABLE orders ADD CONSTRAINT orders_user_id_fkey FOREIGN KEY (user_id) REFERENCES users(id);
