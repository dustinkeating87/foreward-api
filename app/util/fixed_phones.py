"""Test phone numbers for signup without a real handset.

Rows live in public.test_phone_numbers (service role only; RLS on, no
policies). A listed number gets its stored fixed code instead of an SMS, skips
the Twilio lookup and the rate limits, and is never written to
user_profiles.phone_hash, so it can sign up any number of test accounts.
Use fictional numbers only (NANP 555-0100 to 555-0199). The code is the secret.
"""
import logging
from typing import Optional

from app.database import supabase_admin

log = logging.getLogger(__name__)


def fixed_phone_code(phone_e164: str) -> Optional[str]:
    try:
        rows = (
            supabase_admin.table("test_phone_numbers")
            .select("code")
            .eq("phone_e164", phone_e164)
            .limit(1)
            .execute()
        ).data or []
    except Exception as exc:  # table missing or DB hiccup: behave as a normal number
        log.warning("fixed_phone_code: lookup failed (%s)", exc)
        return None
    code = (rows[0].get("code") or "") if rows else ""
    return code if len(code) == 6 and code.isdigit() else None
