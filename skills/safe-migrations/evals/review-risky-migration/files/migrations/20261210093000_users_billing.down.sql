ALTER TABLE orders DROP CONSTRAINT orders_user_id_fkey;
ALTER TABLE users DROP COLUMN plan;
DROP INDEX idx_users_email_lower;
ALTER TABLE users ALTER COLUMN id TYPE integer;
ALTER TABLE users RENAME COLUMN display_name TO fullname;
