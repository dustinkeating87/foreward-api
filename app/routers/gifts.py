import logging
from datetime import date, datetime, timezone
from typing import Literal, Optional

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, model_validator

from app import gift as G
from app.config import settings
from app.database import supabase_admin
from app.dependencies import get_current_user

stripe.api_key = settings.stripe_secret_key

router = APIRouter(tags=["gifts"])
log = logging.getLogger(__name__)

CHECKOUTS_PER_IP_PER_DAY = 20
LOOKUPS_PER_IP_PER_DAY = 60


class GiftCheckoutRequest(BaseModel):
    buyer_email: EmailStr
    buyer_name: str
    recipient_name: str
    recipient_email: Optional[EmailStr] = None
    message: Optional[str] = None
    delivery: Literal["email", "self"]
    send_date: Optional[date] = None   # Toronto date; email goes out at 7am

    @model_validator(mode="after")
    def _check(self):
        if not G.clean_line(self.buyer_name, 60):
            raise ValueError("buyer_name is required")
        if not G.clean_line(self.recipient_name, 60):
            raise ValueError("recipient_name is required")
        if self.delivery == "email" and not self.recipient_email:
            raise ValueError("recipient_email is required when delivery is email")
        return self


class GiftRedeemRequest(BaseModel):
    code: str


def _rate_limit(request: Request, bucket: str, limit: int) -> None:
    store = request.app.state.__dict__.setdefault("gift_rate_limit", {})
    ip = request.client.host if request.client else "unknown"
    today = datetime.now(timezone.utc).date()
    key = (bucket, ip)
    entry = store.get(key)
    if entry and entry["day"] == today:
        if entry["count"] >= limit:
            raise HTTPException(status_code=429, detail="Too many requests. Try again tomorrow.")
        entry["count"] += 1
    else:
        store[key] = {"day": today, "count": 1}


def _today_toronto() -> date:
    return datetime.now(G.TORONTO).date()


@router.post("/gift/checkout")
def create_gift_checkout(body: GiftCheckoutRequest, request: Request):
    _rate_limit(request, "checkout", CHECKOUTS_PER_IP_PER_DAY)

    send_at = None
    if body.delivery == "email":
        send_date = body.send_date or G.DEFAULT_SEND_DATE
        today = _today_toronto()
        if send_date < today:
            send_date = today  # "today" means as soon as it's paid
        if send_date > G.LATEST_SEND_DATE:
            raise HTTPException(status_code=422, detail="Pick a send date before April 2027.")
        send_at = G.send_at_for(send_date)

    code = G.generate_code()
    row = {
        "code": code,
        "status": "pending",
        "buyer_email": str(body.buyer_email).lower(),
        "buyer_name": G.clean_line(body.buyer_name, 60),
        "recipient_name": G.clean_line(body.recipient_name, 60),
        "recipient_email": str(body.recipient_email).lower() if body.recipient_email else None,
        "message": G.clean_message(body.message) or None,
        "delivery": body.delivery,
        "send_at": send_at.isoformat() if send_at else None,
    }
    inserted = supabase_admin.table("gift_codes").insert(row).execute()
    gift = (inserted.data or [None])[0]
    if not gift:
        raise HTTPException(status_code=500, detail="Could not start the gift. Try again.")

    gift_price_id = getattr(settings, "stripe_gift_price_id", "") or ""
    line_item = (
        {"price": gift_price_id, "quantity": 1} if gift_price_id else
        {
            "price_data": {
                "currency": G.GIFT_CURRENCY,
                "unit_amount": G.GIFT_AMOUNT_CENTS,
                "product_data": {
                    "name": G.GIFT_PRODUCT_NAME,
                    "description": f"One year of Good Lie for {row['recipient_name']}.",
                },
            },
            "quantity": 1,
        }
    )
    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=[line_item],
            customer_email=row["buyer_email"],
            success_url=f"{G.SITE_URL}/gift/thanks?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{G.SITE_URL}/gift",
            metadata={"kind": "gift", "gift_id": gift["id"]},
            payment_intent_data={"metadata": {"kind": "gift", "gift_id": gift["id"]}},
        )
    except stripe.StripeError as e:
        log.error("gift checkout: stripe error %s", e)
        raise HTTPException(status_code=400, detail="Payment could not be started. Try again.")

    supabase_admin.table("gift_codes").update(
        {"stripe_checkout_session_id": session.id}
    ).eq("id", gift["id"]).execute()

    return {"checkout_url": session.url, "session_id": session.id}


def _public_gift(gift: dict, include_code: bool) -> dict:
    out = {
        "status": gift["status"],                 # pending | paid | claimed | void
        "recipient_name": gift["recipient_name"],
        "buyer_name": gift["buyer_name"],
        "message": gift.get("message"),
        "delivery": gift["delivery"],
        "send_at": gift.get("send_at"),
        "year_starts": G.GIFT_YEAR_START.isoformat(),
        "late_claim_full_year": G.LATE_CLAIM_FULL_YEAR,
    }
    if include_code:
        out["code"] = gift["code"]
        out["recipient_email"] = gift.get("recipient_email")
        out["claim_url"] = G.claim_url(gift["code"])
        out["card_url"] = G.card_url(gift["code"])
    return out


@router.get("/gift/session/{session_id}")
def gift_by_session(session_id: str, request: Request):
    """Thanks page: the buyer comes back from Stripe with the session id."""
    _rate_limit(request, "lookup", LOOKUPS_PER_IP_PER_DAY)
    gift = G.fetch_one(supabase_admin.table("gift_codes").select("*")
                       .eq("stripe_checkout_session_id", session_id))
    if not gift:
        raise HTTPException(status_code=404, detail="Gift not found")
    if gift["status"] == "pending":
        # The webhook may land a second after the redirect. Ask Stripe directly.
        try:
            s = stripe.checkout.Session.retrieve(session_id)
            if s.get("payment_status") == "paid":
                G.mark_gift_paid(s)
                gift = G.fetch_one(supabase_admin.table("gift_codes").select("*")
                                   .eq("id", gift["id"])) or gift
        except stripe.StripeError:
            pass
    paid = gift["status"] in ("paid", "claimed")
    return _public_gift(gift, include_code=paid)


@router.get("/gift/code/{code}")
def gift_preview(code: str, request: Request):
    """Claim page preview. Shows who it's from; never the buyer's email."""
    _rate_limit(request, "lookup", LOOKUPS_PER_IP_PER_DAY)
    norm = G.normalize_code(code)
    if not norm:
        raise HTTPException(status_code=404, detail="We can't find that gift code.")
    gift = G.fetch_one(supabase_admin.table("gift_codes").select("*").eq("code", norm))
    if not gift or gift["status"] in ("pending", "void"):
        raise HTTPException(status_code=404, detail="We can't find that gift code.")
    out = _public_gift(gift, include_code=False)
    out["code"] = norm
    return out


@router.get("/gift/card/{code}.pdf")
def gift_card_pdf(code: str, request: Request):
    _rate_limit(request, "lookup", LOOKUPS_PER_IP_PER_DAY)
    norm = G.normalize_code(code)
    gift = G.fetch_one(supabase_admin.table("gift_codes").select("*").eq("code", norm)) if norm else None
    if not gift or gift["status"] not in ("paid", "claimed"):
        raise HTTPException(status_code=404, detail="Gift not found")
    from app.gift_card import render_gift_card_pdf
    pdf = render_gift_card_pdf(gift)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="good-lie-gift-{norm}.pdf"'},
    )


@router.post("/gift/redeem")
def redeem_gift(body: GiftRedeemRequest, request: Request, current_user=Depends(get_current_user)):
    _rate_limit(request, "redeem", 15)
    try:
        return G.claim_gift(body.code, str(current_user.id))
    except G.GiftClaimError as e:
        raise HTTPException(status_code=e.status, detail=e.detail)


# Anonymous gift page funnel events (Dustin 12-17: find where visitors stop).
# No personal data: a random per-tab id, the step name and the ad's utm_content.
GIFT_PAGE_EVENTS = {"view", "form_seen", "form_start", "extras_open", "pay_click", "form_error", "checkout_ok"}


class GiftPageEvent(BaseModel):
    sid: str
    event: str
    utm_content: Optional[str] = None


@router.post("/gift/event", status_code=204)
def gift_page_event(body: GiftPageEvent):
    if body.event not in GIFT_PAGE_EVENTS or not (8 <= len(body.sid) <= 64):
        return Response(status_code=204)
    try:
        supabase_admin.table("gift_page_events").upsert(
            {"session_id": body.sid, "event": body.event, "utm_content": (body.utm_content or "")[:64] or None},
            on_conflict="session_id,event", ignore_duplicates=True,
        ).execute()
    except Exception:
        log.exception("gift page event insert failed")
    return Response(status_code=204)
