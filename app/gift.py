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

def fetch_one(query) -> Optional[dict]:
    """First row of a gift_codes query, or None.

    Never use .single()/.maybe_single() on gift_codes: postgrest-py rejects any
    single-object response with a truthy "message" key as an API error, and
    gift_codes has a message column, so every gift with a note would 500.
    """
    data = query.limit(1).execute().data
    if isinstance(data, list):
        return data[0] if data else None
    return data or None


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


# What Good Lie is, in one breath. Shared by both gift emails and the card.
EXPLAINER = ("Good Lie watches the tee sheets at 100+ Toronto-area courses. Tell us the course, "
             "the day and the window you want, and we text you the second a spot opens. "
             "You book it yourself.")
HOW_IT_WORKS = [
    ("Claim your year", "Sign up with your mobile number. That's where the texts go."),
    ("Set an alert", "Pick courses, a day, a window and how many players."),
    ("Get the text", "When a matching time opens, your phone goes off. Book it before someone else does."),
]

BOARD_ROWS = [
    ("Glen Abbey", "07:10", False),
    ("Eagles Nest", "07:20", False),
    ("Angus Glen", "07:30", False),
    ("Royal Woodbine", "07:30", False),
    ("Wooden Sticks", "07:40", False),
    ("Lakeview", "07:40", True),
]
_F = "font-family:Archivo,Helvetica,Arial,sans-serif"


def _board_html() -> str:
    """The SOLD OUT board as a table, so it renders in Gmail and Outlook without images."""
    head = (f'<tr><td colspan="3" style="padding:0 0 8px;border-bottom:2px solid {INK};{_F};font-size:11px;'
            f'letter-spacing:.08em;text-transform:uppercase;color:{MUTED}">Tee sheet'
            f'<span style="float:right">Sat 15 May</span></td></tr>')
    rows = []
    for course, tee, opened in BOARD_ROWS:
        status = (f'<td width="96" style="padding:3px 0 3px 4px"><div style="background:{ACCENT};color:{INK};'
                  f'border-radius:3px;padding:7px 0;text-align:center;font-weight:800;font-size:13px;'
                  f'letter-spacing:.05em;{_F}">OPENED</div></td>') if opened else (
                  f'<td width="96" style="padding:3px 0 3px 4px"><div style="border:2px solid #CCCCCC;color:{MUTED};'
                  f'border-radius:3px;padding:5px 0;text-align:center;font-weight:700;font-size:13px;'
                  f'letter-spacing:.05em;{_F}">SOLD OUT</div></td>')
        rows.append(
            f'<tr><td style="padding:3px 4px 3px 0"><div style="background:{INK};color:#ffffff;border-radius:3px;'
            f'padding:7px 10px;font-weight:700;font-size:14px;{_F}">{course}</div></td>'
            f'<td width="58" style="padding:3px 4px"><div style="background:{INK};color:#ffffff;border-radius:3px;'
            f'padding:7px 0;text-align:center;font-weight:700;font-size:14px;{_F}">{tee}</div></td>'
            f'{status}</tr>')
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;margin:6px 0 4px">{head}{"".join(rows)}</table>'
            f'<p style="margin:0 0 24px;{_F};font-size:11px;letter-spacing:.08em;text-transform:uppercase;'
            f'color:{MUTED}">Example</p>')


def _section(title: str) -> str:
    return (f'<p style="margin:26px 0 10px;padding-top:10px;border-top:3px solid {INK};{_F};font-size:12px;'
            f'font-weight:700;letter-spacing:.08em;text-transform:uppercase">{html.escape(title)}</p>')


def _steps_html() -> str:
    out = []
    for i, (t, d) in enumerate(HOW_IT_WORKS, 1):
        out.append(
            f'<tr><td width="34" valign="top" style="padding:8px 0;border-bottom:1px solid #CCCCCC">'
            f'<div style="width:24px;height:24px;line-height:24px;background:{INK};color:#fff;text-align:center;'
            f'border-radius:3px;font-weight:800;font-size:13px;{_F}">{i}</div></td>'
            f'<td style="padding:8px 0;border-bottom:1px solid #CCCCCC;{_F};font-size:15px;line-height:1.45">'
            f'<b>{html.escape(t)}.</b> {html.escape(d)}</td></tr>')
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{"".join(out)}</table>'


def _steps_text() -> str:
    return "\n".join(f"{i}. {t}. {d}" for i, (t, d) in enumerate(HOW_IT_WORKS, 1))


def _note_html(note: str, buyer: str) -> str:
    if not note:
        return ""
    return (f'<p style="margin:0 0 22px;font-size:17px;line-height:1.5;border-left:3px solid {ACCENT};'
            f'padding-left:14px">{html.escape(note).replace(chr(10), "<br>")}'
            f'<br><span style="color:{MUTED};font-size:13px">{html.escape(buyer)}</span></p>')


def _claim_block(code: str, who: str) -> str:
    return (f'<p style="margin:22px 0 22px">{_button(claim_url(code), "Claim your year")}</p>'
            f'{_label("Gift code")}{_code_block(code)}'
            f'<p style="margin:-8px 0 0;font-size:14px;line-height:1.5;color:{MUTED}">'
            f'Or enter the code at goodlie.golf/gift/claim. {html.escape(year_line(who))}</p>')


def _send_when(gift: dict) -> str:
    when = _parse_iso(gift["send_at"]).astimezone(TORONTO)
    return f"{fmt_day(when.date())} at {when.strftime('%-I:%M%p').lower()}"


def build_buyer_confirmation(gift: dict) -> tuple[str, str, str]:
    code = gift["code"]
    recipient = clean_line(gift["recipient_name"], 60)
    buyer = clean_line(gift["buyer_name"], 60)
    note = gift.get("message") or ""
    subject = f"Your gift for {recipient} is set"
    gave = (f"A year of tee time texts. Good Lie watches the tee sheets at 100+ Toronto-area courses. "
            f"{recipient} tells us the course, the day and the window they want, and we text them the "
            f"second a spot opens. They book it themselves.")
    if gift["delivery"] == "email":
        when = _send_when(gift)
        next_html = (
            f'<p style="margin:0 0 12px;font-size:15px;line-height:1.5"><b>{html.escape(when)}.</b> '
            f'{html.escape(recipient)} gets an email from us at {html.escape(gift["recipient_email"])} with '
            f'{"your note, " if note else ""}this board and a Claim your year button.</p>'
            f'<p style="margin:0 0 12px;font-size:15px;line-height:1.5">Want something to hand over too? '
            f'The card is attached, ready to print.</p>'
            f'<p style="margin:18px 0 0">{_button(card_url(code), "Print the card")}</p>')
        next_text = (f"{when}: {recipient} gets an email from us at {gift['recipient_email']} with "
                     f"{'your note and ' if note else ''}a Claim your year button.\n"
                     f"The card is attached if you'd like something to hand over: {card_url(code)}")
        forward_html = ""
        forward_text = ""
    else:
        next_html = (
            f'<p style="margin:0 0 12px;font-size:15px;line-height:1.5">Print the card and put it in an '
            f'envelope, or forward this email. Everything {html.escape(recipient)} needs is in the box below.</p>'
            f'<p style="margin:18px 0 0">{_button(card_url(code), "Print the card")}</p>')
        next_text = (f"Print the card ({card_url(code)}) or forward this email. "
                     f"Everything {recipient} needs is below.")
        forward_html = (
            f'<div style="margin:30px 0 0;border:2px dashed #CCCCCC;border-radius:4px;padding:22px">'
            f'<p style="margin:0 0 6px;{_F};font-size:11px;letter-spacing:.08em;text-transform:uppercase;'
            f'color:{MUTED}">Forwarding? This part is for {html.escape(recipient)}</p>'
            f'<h2 style="margin:0 0 14px;font-size:22px;line-height:1.2">{html.escape(buyer)} got you a year of Good Lie.</h2>'
            f'{_note_html(note, buyer)}'
            f'<p style="margin:0 0 14px;font-size:15px;line-height:1.5">{html.escape(EXPLAINER)}</p>'
            f'{_steps_html()}{_claim_block(code, "your")}</div>')
        forward_text = (f"\n\n---- For {recipient} ----\n{buyer} got you a year of Good Lie.\n"
                        + (f'"{note}"\n' if note else "")
                        + f"{EXPLAINER}\n{_steps_text()}\nClaim your year: {claim_url(code)}\n"
                        f"Gift code: {code}\n{year_line('your')}")
    inner = (
        f'{_label("Good Lie  ·  Gift")}'
        f'<h1 style="margin:0 0 6px;font-size:30px;line-height:1.1;letter-spacing:-.02em">Your gift is set.</h1>'
        f'<p style="margin:0 0 22px;font-size:17px">A year of Good Lie for {html.escape(recipient)}.</p>'
        f'{_board_html()}'
        f'{_section("What you gave")}'
        f'<p style="margin:0;font-size:15px;line-height:1.5">{html.escape(gave)}</p>'
        f'{_section("What happens next")}{next_html}'
        f'{_section("Their code")}{_code_block(code)}'
        f'<p style="margin:-8px 0 0;font-size:14px;line-height:1.5;color:{MUTED}">{html.escape(year_line("their"))} '
        f'Paid once, nothing renews.</p>'
        f'{forward_html}'
        f'<p style="margin:26px 0 0;font-size:14px">Questions: just reply.</p>'
    )
    text = (f"Your gift is set.\nA year of Good Lie for {recipient}.\n\nWhat you gave\n{gave}\n\n"
            f"What happens next\n{next_text}\n\nTheir code: {code}\n{year_line('their')} Paid once, nothing renews."
            f"{forward_text}\n\nQuestions: reply to this email.\n\nGood Lie")
    return subject, _wrap(inner), text


def build_recipient_gift(gift: dict) -> tuple[str, str, str]:
    code = gift["code"]
    recipient = clean_line(gift["recipient_name"], 60)
    buyer = clean_line(gift["buyer_name"], 60)
    note = gift.get("message") or ""
    subject = f"{buyer} got you a year of Good Lie"
    inner = (
        f'{_label("Good Lie  ·  A gift for " + recipient)}'
        f'<h1 style="margin:0 0 18px;font-size:30px;line-height:1.1;letter-spacing:-.02em">'
        f'{html.escape(buyer)} got you a year of Good Lie.</h1>'
        f'{_note_html(note, buyer)}'
        f'{_board_html()}'
        f'{_section("What this is")}'
        f'<p style="margin:0;font-size:15px;line-height:1.5">{html.escape(EXPLAINER)}</p>'
        f'{_section("How it works")}{_steps_html()}'
        f'{_claim_block(code, "your")}'
    )
    text = (f"{recipient},\n\n{buyer} got you a year of Good Lie.\n\n"
            + (f'"{note}"\n\n' if note else "")
            + f"What this is\n{EXPLAINER}\n\nHow it works\n{_steps_text()}\n\n"
            f"Claim your year: {claim_url(code)}\nGift code: {code}\n{year_line('your')}\n\nGood Lie")
    return subject, _wrap(inner), text


def send_buyer_confirmation(gift: dict) -> bool:
    subject, html_body, text = build_buyer_confirmation(gift)
    return _send_html(gift["buyer_email"], subject, html_body, text, _pdf_attachment(gift))


def send_recipient_gift(gift: dict) -> bool:
    subject, html_body, text = build_recipient_gift(gift)
    return _send_html(gift["recipient_email"], subject, html_body, text, _pdf_attachment(gift))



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

    gift = fetch_one(supabase_admin.table("gift_codes").select("*").eq("code", code))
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


# ── Checkout reminder ─────────────────────────────────────────────────────────
# One email to a buyer who reached Stripe and did not pay. Sent once, about an
# hour later, never again. CASL: a one-off reply to a purchase the person
# started (an inquiry), not marketing; no list, no follow-ups.

REMINDER_AFTER = timedelta(hours=1)
REMINDER_MAX_AGE = timedelta(hours=72)
REMINDER_LINK = (f"{SITE_URL}/gift?utm_source=email&utm_medium=reminder"
                 f"&utm_campaign=gift_xmas_2026")


def build_checkout_reminder(gift: dict) -> tuple[str, str, str]:
    recipient = clean_line(gift.get("recipient_name"), 60) or "your golfer"
    subject = "Yes, this is one of those emails"
    head = "Yes, this is one of those emails."
    lines = [
        f"Annoying, we know. Less annoying than {recipient} never getting the tee time they wanted, though.",
        "We can fix both. We solemnly swear never to email you about this again. "
        f"The other one is on you: finish the gift and {recipient} gets a text the second "
        "a spot opens, all year.",
        "That is how you become the best gift giver a golfer ever had. Nothing was charged, "
        "it takes a minute, and bought as late as Christmas Eve it still lands in their inbox "
        "Christmas morning. Not for them? We refund it in full.",
    ]
    inner = (
        f'{_label("Good Lie  ·  Gift")}'
        f'<h1 style="margin:0 0 14px;font-size:26px;line-height:1.15;letter-spacing:-.02em">'
        f'{html.escape(head)}</h1>'
        + "".join(f'<p style="margin:0 0 12px;font-size:15px;line-height:1.5">{html.escape(t)}</p>'
                  for t in lines)
        + f'<p style="margin:18px 0 0">{_button(REMINDER_LINK, "Finish the gift, $49.99")}</p>'
        f'<p style="margin:22px 0 0;font-size:13px;line-height:1.5;color:{MUTED}">'
        f'Questions: just reply.</p>'
    )
    text = ("\n\n".join([head] + lines)
            + f"\n\nFinish the gift, $49.99: {REMINDER_LINK}\n\n"
            "Questions: just reply.\n\nGood Lie")
    return subject, _wrap(inner), text


def _stripe_session_paid(session_id: Optional[str]) -> Optional[dict]:
    """The Stripe session if it turned out to be paid; None if unpaid. Raises on Stripe errors."""
    if not session_id:
        return None
    import stripe
    from app.config import settings
    stripe.api_key = settings.stripe_secret_key
    s = stripe.checkout.Session.retrieve(session_id)
    return s if s.get("payment_status") == "paid" else None


def send_due_checkout_reminders(now: Optional[datetime] = None) -> int:
    now = now or datetime.now(timezone.utc)
    rows = (
        supabase_admin.table("gift_codes").select("*")
        .eq("status", "pending")
        .is_("checkout_reminder_sent_at", "null")
        .lte("created_at", (now - REMINDER_AFTER).isoformat())
        .gte("created_at", (now - REMINDER_MAX_AGE).isoformat())
        .order("created_at", desc=True)
        .execute()
    ).data or []
    sent = 0
    seen: set[str] = set()
    for gift in rows:
        email = (gift.get("buyer_email") or "").lower()
        if not email or email in seen:
            continue
        seen.add(email)
        try:
            paid = _stripe_session_paid(gift.get("stripe_checkout_session_id"))
        except Exception:
            log.exception("gift reminder: stripe check failed for %s, skipping", gift.get("code"))
            continue
        if paid:
            mark_gift_paid(paid)  # webhook was missed; this sends the receipt instead
            continue
        # Bought on another attempt? Then say nothing.
        bought = (
            supabase_admin.table("gift_codes").select("id")
            .eq("buyer_email", email).in_("status", ["paid", "claimed"])
            .gte("created_at", gift["created_at"]).limit(1).execute()
        ).data or []
        stamp = now.isoformat()
        if bought:
            supabase_admin.table("gift_codes").update({"checkout_reminder_sent_at": stamp}) \
                .eq("buyer_email", email).eq("status", "pending") \
                .is_("checkout_reminder_sent_at", "null").execute()
            continue
        # Stamp every pending row for this buyer first, so two loop ticks or
        # two instances can never both send.
        claimed = (
            supabase_admin.table("gift_codes").update({"checkout_reminder_sent_at": stamp})
            .eq("buyer_email", email).eq("status", "pending")
            .is_("checkout_reminder_sent_at", "null").execute()
        ).data or []
        if not claimed:
            continue
        subject, html_body, text = build_checkout_reminder(gift)
        if _send_html(email, subject, html_body, text):
            sent += 1
            log.info("gift reminder: sent for %s", gift.get("code"))
        else:
            supabase_admin.table("gift_codes").update({"checkout_reminder_sent_at": None}) \
                .in_("id", [r["id"] for r in claimed]).execute()
    return sent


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
    for job in (send_due_recipient_emails, send_due_renewal_emails, end_expired_gift_access,
                send_due_checkout_reminders):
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
