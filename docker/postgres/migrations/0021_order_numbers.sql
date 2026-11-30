-- 0021 -- a human order number, the way a storefront shows it: EC-7K3P9Q2M.
--
-- Customers, the chat and the approvals inbox showed the order's UUID (or its first 8 hex characters). A store shows
-- a short code a customer can read out to support instead. The UUID stays the primary key and every join; the number
-- is for people.
--
-- Random, not sequential: a sequence leaks order volume to anyone who places two orders, and invites probing of
-- routes keyed on it. The code is 8 characters from Crockford's base32 alphabet (no I, L, O or U, so it reads aloud
-- without ambiguity), about 1.1e12 values.
--
-- Derived from the order's own UUID, 8 bytes each taken mod 32 (256 is a multiple of 32, so there is no bias). Seeded
-- orders have fixed uuid5 ids, so they get the same number on every fresh database, which the recorded demo answers
-- depend on; new orders have random ids, so their numbers are random. On the rare collision the trigger draws from a
-- fresh random UUID until the number is free; the unique index is the guarantee either way.
-- Idempotent.

CREATE OR REPLACE FUNCTION order_number_from_uuid(source UUID) RETURNS TEXT
LANGUAGE plpgsql IMMUTABLE AS $$
DECLARE
    alphabet CONSTANT TEXT := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    raw BYTEA := uuid_send(source);
    code TEXT := '';
    i INT;
BEGIN
    FOR i IN 0..7 LOOP
        code := code || substr(alphabet, (get_byte(raw, i) % 32) + 1, 1);
    END LOOP;
    RETURN 'EC-' || code;
END;
$$;

ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_number TEXT;

UPDATE orders SET order_number = order_number_from_uuid(id) WHERE order_number IS NULL;

CREATE OR REPLACE FUNCTION orders_assign_number() RETURNS TRIGGER
LANGUAGE plpgsql AS $$
DECLARE
    candidate TEXT;
BEGIN
    IF NEW.order_number IS NOT NULL THEN
        RETURN NEW;
    END IF;
    candidate := order_number_from_uuid(COALESCE(NEW.id, gen_random_uuid()));
    WHILE EXISTS (SELECT 1 FROM orders WHERE order_number = candidate) LOOP
        candidate := order_number_from_uuid(gen_random_uuid());
    END LOOP;
    NEW.order_number := candidate;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS orders_assign_number ON orders;
CREATE TRIGGER orders_assign_number BEFORE INSERT ON orders
    FOR EACH ROW EXECUTE FUNCTION orders_assign_number();

ALTER TABLE orders ALTER COLUMN order_number SET NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS orders_order_number_key ON orders (order_number);
