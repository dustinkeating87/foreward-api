-- Fixed-code test phone numbers for signup testing without a handset.
-- Read only by the API (service role). See app/util/fixed_phones.py.
-- Codes are secrets: insert rows by hand, never commit a code.
CREATE TABLE IF NOT EXISTS public.test_phone_numbers (
    phone_e164  text PRIMARY KEY CHECK (phone_e164 ~ '^\+[1-9][0-9]{7,14}$'),
    code        text NOT NULL CHECK (code ~ '^[0-9]{6}$'),
    note        text,
    created_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE public.test_phone_numbers ENABLE ROW LEVEL SECURITY;
