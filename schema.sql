-- DropZone database schema (PostgreSQL 16)
-- Two tables: drops (each limited-edition release) and orders (each successful purchase).
-- WARNING: running this file wipes existing data. That is intentional, so it can
-- also be used to reset the database between oversell tests.

DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS drops;

CREATE TABLE drops (
    id              INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name            TEXT        NOT NULL,
    description     TEXT        NOT NULL DEFAULT '',
    price_cents     INTEGER     NOT NULL CHECK (price_cents >= 0),   -- cents avoid rounding errors
    total_units     INTEGER     NOT NULL CHECK (total_units > 0),
    units_remaining INTEGER     NOT NULL,
    opens_at        TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- Database-level guarantee against overselling, even if the app has a bug:
    CONSTRAINT units_not_negative CHECK (units_remaining >= 0),
    CONSTRAINT units_within_total CHECK (units_remaining <= total_units)
);

CREATE TABLE orders (
    id          INTEGER GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    drop_id     INTEGER     NOT NULL REFERENCES drops(id),
    email       TEXT        NOT NULL CHECK (email = lower(email)),  -- app stores emails lowercased
    served_by   TEXT        NOT NULL DEFAULT '',  -- hostname of the app server that took the order
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- One purchase per email address per drop:
    CONSTRAINT one_per_email UNIQUE (drop_id, email)
);

-- Seed data: one drop open now with 50 units (used for the oversell test)
-- and one upcoming drop (shows on the "upcoming drops" page).
INSERT INTO drops (name, description, price_cents, total_units, units_remaining, opens_at) VALUES
    ('Midnight Runner Sneaker', 'Limited run of 50 pairs.', 18000, 50, 50, now()),
    ('Orange Hoodie',           'Opens in one week.',        6500, 100, 100, now() + interval '7 days');

-- ---------------------------------------------------------------------------
-- Purchase logic (run by the Flask app inside ONE transaction):
--
--   BEGIN;
--   UPDATE drops
--      SET units_remaining = units_remaining - 1
--    WHERE id = %(drop_id)s AND opens_at <= now() AND units_remaining > 0
--   RETURNING id;
--     -> no row returned: sold out or not open yet -> ROLLBACK
--   INSERT INTO orders (drop_id, email) VALUES (%(drop_id)s, lower(%(email)s));
--     -> unique violation: this email already bought -> ROLLBACK (unit goes back)
--   COMMIT;
--
-- The UPDATE locks the drop's row, so concurrent purchases wait in line and
-- each one sees the true remaining count. 200 attempts for 50 units = 50 orders.
-- ---------------------------------------------------------------------------
