"""
Holiday gift: a one-time payment buys one year of Good Lie membership for
someone else.

Flow
  1. Buyer: POST /gift/checkout  -> gift_codes row (status 'pending') + Stripe
     Checkout in payment mode.
  2. Stripe webhook checkout.session.completed (metadata.kind == 'gift')
     -> mark_gift_paid(): status 'paid', buyer gets the confirmation email with
     the code and the printable card. delivery='self' stops there; for
     delivery='email' the recipient email goes out at send_at.
  3. gift_loop() (started in app.main lifespan) every few minutes:
       - sends due recipient emails,
       - sends the renewal email before gift-funded access ends,
       - ends gift-funded access once it has passed (no subscription).
  4. Golfer: POST /gift/redeem (signed in) -> claim_gift(): is_active=true,
     gift_access_until set.

is_active stays the one "paid" flag that every gate reads. gift_access_until
only says when gift-funded access ends.
"""

import asyncio
import base64
import html
import logging
import os
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from app.database import supabase_admin
from app.util.dates import _parse_iso

log = logging.getLogger(__name__)

TORONTO = ZoneInfo("America/Toronto")

# ── Product constants ─────────────────────────────────────────────────────────

GIFT_AMOUNT_CENTS = 4999          # $49.99 CAD, one-time
GIFT_CURRENCY = "cad"
GIFT_PRODUCT_NAME = "Good Lie: a year of tee time texts (gift)"

# The gift year starts on Christmas Day (Dustin, 2026-12-10).
GIFT_YEAR_START = date(2026, 12, 25)

# Claimed after GIFT_YEAR_START: True gives a full 12 months from the claim
# day; False ends every gift on the same fixed day (GIFT_YEAR_START + 1 year).
LATE_CLAIM_FULL_YEAR = True

DEFAULT_SEND_DATE = date(2026, 12, 25)
SEND_TIME_LOCAL = time(7, 0)      # recipient emails go out at 7am Toronto
LATEST_SEND_DATE = date(2027, 3, 31)

RENEWAL_NOTICE_DAYS = 30          # renewal email this long before access ends
LOOP_INTERVAL_SECONDS = 5 * 60

SITE_URL = os.environ.get("GIFT_SITE_URL", "https://goodlie.golf").rstrip("/")
API_PUBLIC_URL = os.environ.get("API_PUBLIC_URL", "https://web-production-b24db.up.railway.app").rstrip("/")

# Codes avoid 0/O, 1/I/L so they survive being read off a printed card.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


# ── Pure helpers ──────────────────────────────────────────────────────────────

def generate_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"GL-{raw[:4]}-{raw[4:]}"


def normalize_code(code: str) -> str:
    """Accept 'gl-abcd-efgh', 'GLABCDEFGH', ' abcd efgh ' and return GL-ABCD-EFGH."""
    s = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    if s.startswith("GL") and len(s) == 10:
        s = s[2:]
    if len(s) != 8:
        return ""
    return f"GL-{s[:4]}-{s[4:]}"


def _local_midnight(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=TORONTO)


def _add_one_year(d: date) -> date:
    try:
        return d.replace(year=d.year + 1)
    except ValueError:  # 29 Feb
        return d.replace(year=d.year + 1, day=28)


def access_until_for_claim(claimed_at: datetime, current_until: Optional[datetime] = None) -> datetime:
    """When gift-funded access ends (exclusive), as an aware datetime.

    - Claimed on or before Christmas Day 2026: ends at the start of
      2027-12-25 Toronto (the year is Dec 25, 2026 to Dec 24, 2027; early
      claimers get the days before Christmas on top).
    - Claimed later: a full year from the claim day (LATE_CLAIM_FULL_YEAR),
      else the same fixed end.
    - A second gift on an account whose gift access is still running adds a
      year to the current end.
    """
    if current_until and current_until > claimed_at:
        return _local_midnight(_add_one_year(current_until.astimezone(TORONTO).date()))
    claim_day = claimed_at.astimezone(TORONTO).date()
    start_day = max(claim_day, GIFT_YEAR_START) if LATE_CLAIM_FULL_YEAR else GIFT_YEAR_START
    return _local_midnight(_add_one_year(start_day))


def send_at_for(send_date: date) -> datetime:
    return datetime.combine(send_date, SEND_TIME_LOCAL, tzinfo=TORONTO)


def last_access_day(access_until: datetime) -> date:
    """The last full day of access (access_until is exclusive)."""
    return (access_until.astimezone(TORONTO) - timedelta(seconds=1)).date()


def fmt_day(d: date) -> str:
    # Site format: "Fri 24 Dec 2027"
    return d.strftime("%a %-d %b %Y")


def claim_url(code: str) -> str:
    return f"{SITE_URL}/gift/claim?code={code}"


def card_url(code: str) -> str:
    base = API_PUBLIC_URL or SITE_URL
    return f"{base}/gift/card/{code}.pdf"


def clean_line(s: Optional[str], limit: int) -> str:
    """Single-line, trimmed, length-capped user text (names, subjects)."""
    return " ".join((s or "").split())[:limit]


def clean_message(s: Optional[str], limit: int = 280) -> str:
    lines = [" ".join(line.split()) for line in (s or "").strip().splitlines()]
    return "\n".join(lines).strip()[:limit]


# ── Email ─────────────────────────────────────────────────────────────────────

INK = "#151515"
ACCENT = "#FF6700"
MUTED = "#606060"


def _send_html(to: str, subject: str, html_body: str, text_body: str,
               attachments: Optional[list[dict]] = None) -> bool:
    """SendGrid send with optional attachments. Returns True on 2xx, never raises."""
    sg_key = os.environ.get("SENDGRID_API_KEY", "")
    if not sg_key:
        log.warning("gift email: SENDGRID_API_KEY not set, skipping to=%s", to)
        return False
    payload = {
        "personalizations": [{"to": [{"email": to}]}],
        "from": {"email": "hello@goodlie.golf", "name": "Good Lie"},
        "reply_to": {"email": "hello@goodlie.golf"},
        "subject": subject,
        "content": [
            {"type": "text/plain", "value": text_body},
            {"type": "text/html", "value": html_body},
        ],
    }
    if attachments:
        payload["attachments"] = attachments
    try:
        r = httpx.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {sg_key}", "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        r.raise_for_status()
        return True
    except Exception as exc:
        log.error("gift email: send failed to=%s subject=%r: %s", to, subject, exc)
        return False


def _pdf_attachment(gift: dict) -> list[dict]:
    try:
        from app.gift_card import render_gift_card_pdf
        pdf = render_gift_card_pdf(gift)
    except Exception:
        log.exception("gift email: card render failed for %s", gift.get("code"))
        return []
    return [{
        "content": base64.b64encode(pdf).decode(),
        "type": "application/pdf",
        "filename": f"good-lie-gift-{gift['code']}.pdf",
        "disposition": "attachment",
    }]


def _wrap(inner: str) -> str:
    return (
        f'<div style="background:#ffffff;padding:24px 12px;font-family:Archivo,Helvetica,Arial,sans-serif;color:{INK}">'
        f'<div style="max-width:520px;margin:0 auto;border-top:8px solid {INK};'
        f'box-shadow:0 0 0 1px rgba(0,0,0,.08);border-radius:4px;padding:28px 28px 24px">'
        f'{inner}'
        f'<p style="margin:28px 0 0;font-size:12px;color:{MUTED}">Good Lie. We watch the tee sheet. You get the text.</p>'
        f'</div></div>'
    )


def _label(text: str) -> str:
    return (f'<p style="margin:0 0 6px;font-size:11px;letter-spacing:.08em;'
            f'text-transform:uppercase;color:{MUTED}">{html.escape(text)}</p>')


def _code_block(code: str) -> str:
    return (f'<p style="margin:0 0 20px;font-size:26px;font-weight:800;letter-spacing:.06em;'
            f'font-family:Menlo,Consolas,monospace">{html.escape(code)}</p>')


def _button(href: str, text: str) -> str:
    return (f'<a href="{html.escape(href)}" style="display:inline-block;background:{INK};color:#ffffff;'
            f'text-decoration:none;font-weight:700;padding:12px 18px;border-radius:2px">'
            f'<span style="display:inline-block;width:8px;height:8px;background:{ACCENT};'
            f'margin-right:10px"></span>{html.escape(text)}</a>')


def year_line(who: str = "their") -> str:
    """'their' for the buyer, 'your' for the golfer."""
    start = fmt_day(GIFT_YEAR_START)
    if LATE_CLAIM_FULL_YEAR:
        they = "they claim" if who == "their" else "you claim"
        return f"{who.capitalize()} year starts {start}, or the day {they} it if that's later."
    end = fmt_day(_add_one_year(GIFT_YEAR_START) - timedelta(days=1))
    return f"{who.capitalize()} year runs {start} to {end}."


def _year_line(gift: dict) -> str:
    return year_line("their")


def send_buyer_confirmation(gift: dict) -> bool:
    code = gift["code"]
    recipient = gift["recipient_name"]
    if gift["delivery"] == "email":
        when = _parse_iso(gift["send_at"]).astimezone(TORONTO)
        delivery_line = (f"We'll email {recipient} at {gift['recipient_email']} on "
                         f"{fmt_day(when.date())} at {when.strftime('%-I:%M%p').lower()}. "
                         f"The card is attached too, if you'd like something to hand over.")
    else:
        delivery_line = (f"Print the attached card or forward this email to {recipient}. "
                         f"The code is all they need.")
    subject = f"Your gift for {clean_line(recipient, 60)} is set"
    text = (
        f"Your gift is set.\n\n"
        f"A year of Good Lie for {recipient}.\n\n"
        f"{delivery_line}\n\n"
        f"Gift code: {code}\n"
        f"Claim at: {claim_url(code)}\n\n"
        f"{_year_line(gift)}\n\n"
        f"Questions: reply to this email.\n\nGood Lie"
    )
    inner = (
        f'<h1 style="margin:0 0 6px;font-size:26px;line-height:1.15">Your gift is set.</h1>'
        f'<p style="margin:0 0 22px;font-size:16px">A year of Good Lie for {html.escape(recipient)}.</p>'
        f'<p style="margin:0 0 22px;font-size:15px;line-height:1.5">{html.escape(delivery_line)}</p>'
        f'{_label("Gift code")}{_code_block(code)}'
        f'<p style="margin:0 0 22px;font-size:14px;line-height:1.5;color:{MUTED}">{html.escape(_year_line(gift))}</p>'
        f'<p style="margin:0;font-size:14px">Questions: just reply.</p>'
    )
    return _send_html(gift["buyer_email"], subject, _wrap(inner), text, _pdf_attachment(gift))


def send_recipient_gift(gift: dict) -> bool:
    code = gift["code"]
    buyer = clean_line(gift["buyer_name"], 60)
    note = gift.get("message") or ""
    subject = f"{buyer} got you a year of Good Lie"
    text = (
        f"{gift['recipient_name']},\n\n"
        f"{buyer} got you a year of Good Lie.\n\n"
        + (f"\"{note}\"\n\n" if note else "")
        + "Tell us the course, the day and the window. We watch the tee sheet "
          "and text you the second a spot opens.\n\n"
        f"Claim your year: {claim_url(code)}\n"
        f"Gift code: {code}\n\n"
        f"{year_line('your')}\n\nGood Lie"
    )
    note_html = (f'<p style="margin:0 0 22px;font-size:16px;line-height:1.5;border-left:3px solid {ACCENT};'
                 f'padding-left:12px">{html.escape(note).replace(chr(10), "<br>")}'
                 f'<br><span style="color:{MUTED};font-size:13px">{html.escape(buyer)}</span></p>') if note else ""
    inner = (
        f'<p style="margin:0 0 6px;font-size:15px">{html.escape(gift["recipient_name"])},</p>'
        f'<h1 style="margin:0 0 18px;font-size:26px;line-height:1.15">{html.escape(buyer)} got you a year of Good Lie.</h1>'
        f'{note_html}'
        f'<p style="margin:0 0 22px;font-size:15px;line-height:1.5">Tell us the course, the day and the window. '
        f'We watch the tee sheet and text you the second a spot opens.</p>'
        f'<p style="margin:0 0 24px">{_button(claim_url(code), "Claim your year")}</p>'
        f'{_label("Gift code")}{_code_block(code)}'
        f'<p style="margin:0;font-size:14px;line-height:1.5;color:{MUTED}">'
        f'{html.escape(year_line("your"))}</p>'
    )
    return _send_html(gift["recipient_email"], subject, _wrap(inner), text, _pdf_attachment(gift))


def send_renewal_email(to: str, access_until: datetime) -> bool:
    last_day = fmt_day(last_access_day(access_until))
    subject = "Your Good Lie year is almost up"
    link = f"{SITE_URL}/subscribe"
    text = (
        f"Your gifted year of Good Lie runs until {last_day}.\n\n"
        f"Keep your alerts watching after that for $9.99 a month. Start it now and "
        f"nothing is charged until your gift runs out. Cancel anytime.\n\n"
        f"Keep going: {link}\n\nGood Lie"
    )
    inner = (
        f'<h1 style="margin:0 0 14px;font-size:24px;line-height:1.2">Your Good Lie year is almost up.</h1>'
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.5">Your gifted year runs until {html.escape(last_day)}.</p>'
        f'<p style="margin:0 0 24px;font-size:15px;line-height:1.5">Keep your alerts watching after that for '
        f'$9.99 a month. Start it now and nothing is charged until your gift runs out. Cancel anytime.</p>'
        f'<p style="margin:0">{_button(link, "Keep going")}</p>'
    )
    return _send_html(to, subject, _wrap(inner), text)


def notify_owner_of_sale(gift: dict) -> None:
    to = os.environ.get("SIGNUP_NOTIFY_TO") or os.environ.get("ALARM_EMAIL_TO")
    if not to:
        return
    amount = (gift.get("amount_total") or GIFT_AMOUNT_CENTS) / 100
    text = (f"Gift sold: ${amount:.2f} {str(gift.get('currency') or 'cad').upper()}\n"
            f"Code: {gift['code']}\nDelivery: {gift['delivery']}\n"
            f"Send at: {gift.get('send_at') or 'n/a'}")
    _send_html(to, f"New gift sold: {gift['code']}", f"<pre>{html.escape(text)}</pre>", text)


# ── State changes ─────────────────────────────────────────────────────────────

def mark_gift_paid(session: dict) -> None:
    """Webhook handler for a completed gift Checkout. Idempotent: Stripe retries."""
    gift_id = (session.get("metadata") or {}).get("gift_id")
    if not gift_id:
        log.error("gift webhook: session %s has kind=gift but no gift_id", session.get("id"))
        return
    if session.get("payment_status") != "paid":
        log.warning("gift webhook: session %s payment_status=%s, not marking paid",
                    session.get("id"), session.get("payment_status"))
        return

    now_iso = datetime.now(timezone.utc).isoformat()
    # Conditional on status='pending' so a retried webhook does not resend email.
    result = (
        supabase_admin.table("gift_codes")
        .update({
            "status": "paid",
            "paid_at": now_iso,
            "stripe_payment_intent_id": session.get("payment_intent"),
            "amount_total": session.get("amount_total"),
            "currency": session.get("currency"),
        })
        .eq("id", gift_id)
        .eq("status", "pending")
        .execute()
    )
    rows = result.data or []
    if not rows:
        log.info("gift webhook: gift %s already processed", gift_id)
        return
    gift = rows[0]

    if send_buyer_confirmation(gift):
        supabase_admin.table("gift_codes").update(
            {"buyer_email_sent_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", gift_id).execute()
    notify_owner_of_sale(gift)

    # A gift bought for "now" (send_at already passed) goes out on the next
    # loop tick, within LOOP_INTERVAL_SECONDS.


class GiftClaimError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def claim_gift(code: str, user_id: str, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    code = normalize_code(code)
    if not code:
        raise GiftClaimError(404, "That code doesn't look right. It's on the card: GL-XXXX-XXXX.")

    gift = (supabase_admin.table("gift_codes").select("*").eq("code", code)
            .maybe_single().execute())
    gift = gift.data if gift else None
    if not gift or gift["status"] in ("pending", "void"):
        raise GiftClaimError(404, "We can't find that gift code.")
    if gift["status"] == "claimed":
        if gift.get("claimed_by") == user_id:
            return {"ok": True, "already_claimed": True, "access_until": gift.get("access_until")}
        raise GiftClaimError(409, "This gift has already been claimed.")

    prof = (supabase_admin.table("user_profiles")
            .select("id, is_active, is_beta, stripe_subscription_id, gift_access_until")
            .eq("id", user_id).maybe_single().execute())
    profile = prof.data if prof else None
    if not profile:
        raise GiftClaimError(404, "Finish signing up first, then claim your gift.")
    if profile.get("stripe_subscription_id") or profile.get("is_beta"):
        raise GiftClaimError(409, "You're already a member. Pass this one on to another golfer.")

    current = profile.get("gift_access_until")
    current_dt = _parse_iso(current) if current else None
    until = access_until_for_claim(now, current_dt)

    # Claim the code first, conditionally, so two accounts can't both claim it.
    claimed = (
        supabase_admin.table("gift_codes")
        .update({"status": "claimed", "claimed_by": user_id,
                 "claimed_at": now.isoformat(), "access_until": until.isoformat()})
        .eq("id", gift["id"]).eq("status", "paid")
        .execute()
    )
    if not (claimed.data or []):
        raise GiftClaimError(409, "This gift has already been claimed.")

    supabase_admin.table("user_profiles").update({
        "is_active": True,
        "gift_access_until": until.isoformat(),
        "gift_renewal_email_sent_at": None,
    }).eq("id", user_id).execute()

    return {"ok": True, "already_claimed": False, "access_until": until.isoformat(),
            "last_day": last_access_day(until).isoformat()}


def gift_still_running(profile: dict, now: Optional[datetime] = None) -> bool:
    until = profile.get("gift_access_until")
    if not until:
        return False
    return _parse_iso(until) > (now or datetime.now(timezone.utc))


# ── Background loop ───────────────────────────────────────────────────────────

def _user_email(user: dict) -> Optional[str]:
    to = user.get("notify_email") or user.get("email")
    if to:
        return to
    try:
        resp = supabase_admin.auth.admin.get_user_by_id(user["id"])
        return resp.user.email if resp and resp.user else None
    except Exception:
        return None


def send_due_recipient_emails(now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    due = (
        supabase_admin.table("gift_codes").select("*")
        .eq("status", "paid").eq("delivery", "email")
        .is_("recipient_email_sent_at", "null")
        .lte("send_at", now.isoformat())
        .execute()
    ).data or []
    sent = 0
    for gift in due:
        if send_recipient_gift(gift):
            supabase_admin.table("gift_codes").update(
                {"recipient_email_sent_at": datetime.now(timezone.utc).isoformat()}
            ).eq("id", gift["id"]).is_("recipient_email_sent_at", "null").execute()
            sent += 1
            log.info("gift: delivered %s", gift["code"])
    return sent


def send_due_renewal_emails(now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    window_end = now + timedelta(days=RENEWAL_NOTICE_DAYS)
    users = (
        supabase_admin.table("user_profiles")
        .select("id, email, notify_email, gift_access_until, stripe_subscription_id")
        .gt("gift_access_until", now.isoformat())
        .lte("gift_access_until", window_end.isoformat())
        .is_("gift_renewal_email_sent_at", "null")
        .is_("stripe_subscription_id", "null")
        .execute()
    ).data or []
    sent = 0
    for u in users:
        to = _user_email(u)
        if not to:
            continue
        if send_renewal_email(to, _parse_iso(u["gift_access_until"])):
            supabase_admin.table("user_profiles").update(
                {"gift_renewal_email_sent_at": datetime.now(timezone.utc).isoformat()}
            ).eq("id", u["id"]).execute()
            sent += 1
    return sent


def end_expired_gift_access(now: Optional[datetime] = None) -> int:
    """Gift ran out and no subscription took over: same effect as a cancelled subscription."""
    now = now or datetime.now(timezone.utc)
    users = (
        supabase_admin.table("user_profiles")
        .select("id")
        .lte("gift_access_until", now.isoformat())
        .eq("is_active", True)
        .is_("stripe_subscription_id", "null")
        .execute()
    ).data or []
    for u in users:
        supabase_admin.table("user_profiles").update({"is_active": False}).eq("id", u["id"]).execute()
        # Pause by the canonical status column (the scraper's export reads
        # status='active'), and the legacy flag for the dashboard toggle.
        supabase_admin.table("alert_profiles").update({"active": False, "status": "paused"}) \
            .eq("user_id", u["id"]).eq("status", "active").execute()
        log.info("gift: access ended for user %s", u["id"][:8])
    return len(users)


def run_gift_jobs() -> None:
    for job in (send_due_recipient_emails, send_due_renewal_emails, end_expired_gift_access):
        try:
            job()
        except Exception:
            log.exception("gift job %s failed", job.__name__)


async def gift_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(run_gift_jobs)
            await asyncio.sleep(LOOP_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("gift_loop iteration failed")
            await asyncio.sleep(LOOP_INTERVAL_SECONDS)
