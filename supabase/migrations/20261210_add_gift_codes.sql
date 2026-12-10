-- Holiday gift: one-time payment buys one year of membership for someone else.
-- Rows are written only by the API (service role). RLS on, no policies: the
-- anon/authenticated roles cannot read or write gift codes directly.

CREATE TABLE IF NOT EXISTS public.gift_codes (
    id                          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code                        text NOT NULL UNIQUE,
    status                      text NOT NULL DEFAULT 'pending'
                                CHECK (status IN ('pending', 'paid', 'claimed', 'void')),
    buyer_email                 text NOT NULL,
    buyer_name                  text NOT NULL,
    recipient_name              text NOT NULL,
    recipient_email             text,
    message                     text,
    delivery                    text NOT NULL CHECK (delivery IN ('email', 'self')),
    send_at                     timestamptz,
    stripe_checkout_session_id  text UNIQUE,
    stripe_payment_intent_id    text,
    amount_total                integer,
    currency                    text,
    paid_at                     timestamptz,
    buyer_email_sent_at         timestamptz,
    recipient_email_sent_at     timestamptz,
    claimed_by                  uuid REFERENCES auth.users(id),
    claimed_at                  timestamptz,
    access_until                timestamptz,
    created_at                  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT gift_email_delivery_needs_recipient
        CHECK (delivery <> 'email' OR (recipient_email IS NOT NULL AND send_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS gift_codes_due_idx
    ON public.gift_codes (send_at)
    WHERE status = 'paid' AND delivery = 'email' AND recipient_email_sent_at IS NULL;

ALTER TABLE public.gift_codes ENABLE ROW LEVEL SECURITY;

-- Membership from a claimed gift. is_active stays the single "paid" flag that
-- every gate reads; gift_access_until says when gift-funded access ends.
ALTER TABLE public.user_profiles
    ADD COLUMN IF NOT EXISTS gift_access_until timestamptz,
    ADD COLUMN IF NOT EXISTS gift_renewal_email_sent_at timestamptz;
