"""Holiday gift: codes, access window, checkout, webhook, claim, sweeps, card."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import gift as G

TOR = ZoneInfo("America/Toronto")


def _tor(y, m, d, hh=12, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TOR)


# ── Fake Supabase: per-table queue of results, records every call ────────────

class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table, self.ops = db, table, []

    def __getattr__(self, name):
        def method(*args, **kwargs):
            self.ops.append((name, args, kwargs))
            return self
        return method

    def execute(self):
        self.db.calls.append((self.table, self.ops))
        queue = self.db.results.get(self.table, [])
        data = queue.pop(0) if queue else []
        return MagicMock(data=data)


class FakeDB:
    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []

    def table(self, name):
        return FakeQuery(self, name)



# ── Pure helpers ─────────────────────────────────────────────────────────────

def test_generate_code_format_and_alphabet():
    for _ in range(200):
        code = G.generate_code()
        assert len(code) == 12 and code.startswith("GL-") and code[7] == "-"
        assert all(ch in G.CODE_ALPHABET for ch in code[3:7] + code[8:])


@pytest.mark.parametrize("raw", ["gl-abcd-efgh", "GLABCDEFGH", " abcd efgh ", "ABCD-EFGH"])
def test_normalize_code(raw):
    assert G.normalize_code(raw) == "GL-ABCD-EFGH"


@pytest.mark.parametrize("raw", ["", "GL-ABC", "hello", "GL-ABCD-EFGH-1"])
def test_normalize_code_rejects(raw):
    assert G.normalize_code(raw) == ""


def test_claimed_before_christmas_ends_dec_25_2027():
    until = G.access_until_for_claim(_tor(2026, 12, 20))
    assert until == datetime(2027, 12, 25, 0, 0, tzinfo=TOR)
    assert G.last_access_day(until).isoformat() == "2027-12-24"


def test_claimed_christmas_day_ends_dec_25_2027():
    assert G.access_until_for_claim(_tor(2026, 12, 25, 23, 59)) == datetime(2027, 12, 25, tzinfo=TOR)


def test_late_claim_gets_full_year():
    assert G.access_until_for_claim(_tor(2027, 3, 3)) == datetime(2028, 3, 3, tzinfo=TOR)


def test_late_claim_fixed_end_when_disabled(monkeypatch):
    monkeypatch.setattr(G, "LATE_CLAIM_FULL_YEAR", False)
    assert G.access_until_for_claim(_tor(2027, 3, 3)) == datetime(2027, 12, 25, tzinfo=TOR)


def test_second_gift_stacks_a_year():
    current = datetime(2027, 12, 25, tzinfo=TOR)
    assert G.access_until_for_claim(_tor(2027, 1, 10), current) == datetime(2028, 12, 25, tzinfo=TOR)


def test_utc_late_evening_claim_uses_toronto_day():
    # 2026-12-26 03:00 UTC is still Dec 25 in Toronto
    claimed = datetime(2026, 12, 26, 3, 0, tzinfo=timezone.utc)
    assert G.access_until_for_claim(claimed) == datetime(2027, 12, 25, tzinfo=TOR)


def test_send_at_is_7am_toronto():
    assert G.send_at_for(G.DEFAULT_SEND_DATE).astimezone(timezone.utc) == \
        datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def test_clean_line_strips_newlines_for_subjects():
    assert G.clean_line("Mom\r\nBcc: x@y.z", 60) == "Mom Bcc: x@y.z"


# ── Webhook: mark paid ───────────────────────────────────────────────────────

PAID_ROW = {
    "id": "g1", "code": "GL-ABCD-EFGH", "status": "paid", "delivery": "self",
    "buyer_email": "b@x.com", "buyer_name": "Sam", "recipient_name": "Dad",
    "recipient_email": None, "message": "Merry Christmas", "send_at": None,
    "amount_total": 4999, "currency": "cad",
}


def test_mark_paid_sends_confirmation_once():
    db = FakeDB({"gift_codes": [[PAID_ROW], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "send_buyer_confirmation", return_value=True) as conf, \
         patch.object(G, "notify_owner_of_sale") as owner:
        G.mark_gift_paid({"id": "cs_1", "payment_status": "paid", "metadata": {"kind": "gift", "gift_id": "g1"},
                          "amount_total": 4999, "currency": "cad", "payment_intent": "pi_1"})
    conf.assert_called_once()
    owner.assert_called_once()
    first_ops = db.calls[0][1]
    assert ("eq", ("status", "pending"), {}) in first_ops, "must be conditional on pending"


def test_mark_paid_retry_does_not_resend():
    db = FakeDB({"gift_codes": [[]]})  # conditional update matched nothing
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "send_buyer_confirmation") as conf:
        G.mark_gift_paid({"id": "cs_1", "payment_status": "paid", "metadata": {"gift_id": "g1"}})
    conf.assert_not_called()


def test_mark_paid_ignores_unpaid_session():
    db = FakeDB()
    with patch.object(G, "supabase_admin", db):
        G.mark_gift_paid({"id": "cs_1", "payment_status": "unpaid", "metadata": {"gift_id": "g1"}})
    assert db.calls == []


# ── Claim ────────────────────────────────────────────────────────────────────

def _claim(db, code="gl-abcd-efgh", user="u1", now=None):
    with patch.object(G, "supabase_admin", db):
        return G.claim_gift(code, user, now or _tor(2026, 12, 25, 9))


def test_claim_happy_path_sets_active_and_until():
    db = FakeDB({
        "gift_codes": [PAID_ROW, [dict(PAID_ROW, status="claimed")]],
        "user_profiles": [{"id": "u1", "is_active": False, "is_beta": False,
                           "stripe_subscription_id": None, "gift_access_until": None}, []],
    })
    out = _claim(db)
    assert out["ok"] and out["last_day"] == "2027-12-24"
    profile_updates = [ops for t, ops in db.calls if t == "user_profiles" and any(n == "update" for n, a, k in ops)]
    upd = next(a[0] for n, a, k in profile_updates[0] if n == "update")
    assert upd["is_active"] is True
    assert upd["gift_access_until"].startswith("2027-12-25T00:00:00-05:00")


def test_claim_refuses_subscriber():
    db = FakeDB({
        "gift_codes": [PAID_ROW],
        "user_profiles": [{"id": "u1", "is_active": True, "is_beta": False,
                           "stripe_subscription_id": "sub_1", "gift_access_until": None}],
    })
    with pytest.raises(G.GiftClaimError) as e:
        _claim(db)
    assert e.value.status == 409


def test_claim_already_claimed_by_someone_else():
    db = FakeDB({"gift_codes": [dict(PAID_ROW, status="claimed", claimed_by="u2")]})
    with pytest.raises(G.GiftClaimError) as e:
        _claim(db)
    assert e.value.status == 409


def test_claim_same_user_twice_is_ok():
    db = FakeDB({"gift_codes": [dict(PAID_ROW, status="claimed", claimed_by="u1", access_until="x")]})
    assert _claim(db)["already_claimed"] is True


def test_claim_unpaid_code_not_found():
    db = FakeDB({"gift_codes": [dict(PAID_ROW, status="pending")]})
    with pytest.raises(G.GiftClaimError) as e:
        _claim(db)
    assert e.value.status == 404


def test_claim_race_lost():
    db = FakeDB({
        "gift_codes": [PAID_ROW, []],  # conditional claim update matched nothing
        "user_profiles": [{"id": "u1", "stripe_subscription_id": None, "is_beta": False}],
    })
    with pytest.raises(G.GiftClaimError) as e:
        _claim(db)
    assert e.value.status == 409


# ── Sweeps ───────────────────────────────────────────────────────────────────

def test_due_recipient_email_marks_sent():
    row = dict(PAID_ROW, delivery="email", recipient_email="dad@x.com",
               send_at="2026-12-25T12:00:00+00:00")
    db = FakeDB({"gift_codes": [[row], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "send_recipient_gift", return_value=True) as send:
        assert G.send_due_recipient_emails(datetime(2026, 12, 25, 12, 1, tzinfo=timezone.utc)) == 1
    send.assert_called_once()


def test_failed_recipient_email_is_retried_next_tick():
    row = dict(PAID_ROW, delivery="email", recipient_email="dad@x.com", send_at="2026-12-25T12:00:00+00:00")
    db = FakeDB({"gift_codes": [[row]]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "send_recipient_gift", return_value=False):
        assert G.send_due_recipient_emails() == 0
    assert len(db.calls) == 1  # no "sent" stamp written


def test_expired_gift_pauses_alerts():
    db = FakeDB({"user_profiles": [[{"id": "u1-aaaaaaaa"}], []], "alert_profiles": [[]]})
    with patch.object(G, "supabase_admin", db):
        assert G.end_expired_gift_access() == 1
    alert_ops = next(ops for t, ops in db.calls if t == "alert_profiles")
    upd = next(a[0] for n, a, k in alert_ops if n == "update")
    assert upd == {"active": False, "status": "paused"}


def test_renewal_email_only_without_subscription():
    db = FakeDB({"user_profiles": [[{"id": "u1", "email": "g@x.com",
                                     "gift_access_until": "2027-12-25T05:00:00+00:00"}], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "send_renewal_email", return_value=True) as send:
        assert G.send_due_renewal_emails(datetime(2027, 12, 1, tzinfo=timezone.utc)) == 1
    send.assert_called_once()
    select_ops = db.calls[0][1]
    assert ("is_", ("stripe_subscription_id", "null"), {}) in select_ops


# ── HTTP: checkout ───────────────────────────────────────────────────────────

def _client():
    from app.main import app
    app.state.gift_rate_limit = {}
    return TestClient(app)


def test_checkout_email_delivery_creates_payment_session():
    import app.routers.gifts as R
    db = FakeDB({"gift_codes": [[{"id": "g1"}], []]})
    fake_session = MagicMock(id="cs_1", url="https://checkout.stripe.com/x")
    with patch.object(R, "supabase_admin", db), \
         patch.object(R.stripe.checkout.Session, "create", return_value=fake_session) as create:
        r = _client().post("/gift/checkout", json={
            "buyer_email": "b@x.com", "buyer_name": "Sam", "recipient_name": "Dad",
            "recipient_email": "dad@x.com", "delivery": "email", "message": "Merry Christmas",
        })
    assert r.status_code == 200, r.text
    assert r.json()["checkout_url"] == "https://checkout.stripe.com/x"
    kwargs = create.call_args.kwargs
    assert kwargs["mode"] == "payment"
    assert kwargs["metadata"] == {"kind": "gift", "gift_id": "g1"}
    li = kwargs["line_items"][0]
    assert li["price_data"]["unit_amount"] == 3900 and li["price_data"]["currency"] == "cad"
    inserted = next(a[0] for n, a, k in db.calls[0][1] if n == "insert")
    assert inserted["send_at"] == "2026-12-25T07:00:00-05:00"
    assert inserted["status"] == "pending"


def test_checkout_email_delivery_requires_recipient_email():
    r = _client().post("/gift/checkout", json={
        "buyer_email": "b@x.com", "buyer_name": "Sam", "recipient_name": "Dad", "delivery": "email"})
    assert r.status_code == 422


def test_checkout_self_delivery_no_send_at():
    import app.routers.gifts as R
    db = FakeDB({"gift_codes": [[{"id": "g1"}], []]})
    with patch.object(R, "supabase_admin", db), \
         patch.object(R.stripe.checkout.Session, "create", return_value=MagicMock(id="cs", url="u")):
        r = _client().post("/gift/checkout", json={
            "buyer_email": "b@x.com", "buyer_name": "Sam", "recipient_name": "Dad", "delivery": "self"})
    assert r.status_code == 200
    inserted = next(a[0] for n, a, k in db.calls[0][1] if n == "insert")
    assert inserted["send_at"] is None


def test_preview_hides_buyer_email_and_pending():
    import app.routers.gifts as R
    db = FakeDB({"gift_codes": [PAID_ROW]})
    with patch.object(R, "supabase_admin", db):
        r = _client().get("/gift/code/abcd-efgh")
    assert r.status_code == 200
    body = r.json()
    assert body["recipient_name"] == "Dad" and "buyer_email" not in body
    db = FakeDB({"gift_codes": [dict(PAID_ROW, status="pending")]})
    with patch.object(R, "supabase_admin", db):
        assert _client().get("/gift/code/abcd-efgh").status_code == 404


# ── Billing hooks ────────────────────────────────────────────────────────────

def test_webhook_routes_gift_sessions():
    import app.routers.billing as B
    event = {"type": "checkout.session.completed",
             "data": {"object": {"metadata": {"kind": "gift", "gift_id": "g1"}}}}
    with patch.object(B.stripe.Webhook, "construct_event", return_value=event), \
         patch.object(B, "mark_gift_paid") as mgp, \
         patch.object(B, "_handle_checkout_completed") as sub:
        r = _client().post("/webhooks/stripe", content=b"{}", headers={"stripe-signature": "x"})
    assert r.status_code == 200
    mgp.assert_called_once()
    sub.assert_not_called()


def test_subscription_deleted_during_gift_keeps_access():
    import app.routers.billing as B
    future = (datetime.now(timezone.utc) + timedelta(days=100)).isoformat()
    db = FakeDB({"user_profiles": [{"id": "u1", "gift_access_until": future}, []]})
    with patch.object(B, "supabase_admin", db):
        B._handle_subscription_deleted({"id": "sub_1"})
    upd = next(a[0] for t, ops in db.calls if t == "user_profiles"
               for n, a, k in ops if n == "update")
    assert "is_active" not in upd
    assert not any(t == "alert_profiles" for t, ops in db.calls)


def test_subscribe_during_gift_defers_first_charge():
    import app.routers.billing as B
    until = datetime.now(timezone.utc) + timedelta(days=30)
    db = FakeDB({"user_profiles": [{"stripe_customer_id": "cus_1", "gift_access_until": until.isoformat()}]})
    user = MagicMock(id="u1", email="g@x.com")
    with patch.object(B, "supabase_admin", db), \
         patch.object(B, "settings") as s, \
         patch.object(B.stripe.checkout.Session, "create", return_value=MagicMock(url="u", id="cs")) as create:
        s.founder_coupon_id = ""
        s.stripe_price_id = "price_x"
        s.success_url = s.cancel_url = "https://goodlie.golf"
        B.create_checkout_session(B.CheckoutSessionRequest(), current_user=user)
    assert create.call_args.kwargs["subscription_data"] == {"trial_end": int(until.timestamp())}


# ── Card ─────────────────────────────────────────────────────────────────────

def test_card_pdf_renders():
    from app.gift_card import render_gift_card_pdf
    pdf = render_gift_card_pdf({"code": "GL-ABCD-EFGH", "recipient_name": "A very long recipient name indeed",
                                "buyer_name": "Sam", "message": "x " * 300})
    assert pdf[:5] == b"%PDF-" and len(pdf) > 5000


# ── Email bodies ─────────────────────────────────────────────────────────────

def test_emails_render_and_escape():
    sent = []
    with patch.object(G, "_send_html", side_effect=lambda *a, **k: sent.append(a) or True), \
         patch.object(G, "_pdf_attachment", return_value=[]):
        G.send_buyer_confirmation(dict(PAID_ROW, delivery="email", recipient_email="dad@x.com",
                                       send_at="2026-12-25T12:00:00+00:00"))
        G.send_recipient_gift(dict(PAID_ROW, recipient_email="dad@x.com", message="<b>hi</b>"))
        G.send_renewal_email("g@x.com", datetime(2027, 12, 25, tzinfo=TOR))
    buyer, recip, renew = sent
    assert "Fri 25 Dec 2026 at 7:00am" in buyer[3]
    assert "GL-ABCD-EFGH" in recip[2] and "&lt;b&gt;hi&lt;/b&gt;" in recip[2]
    assert recip[1] == "Sam got you a year of Good Lie"
    assert "Fri 24 Dec 2027" in renew[3]


def test_year_line_weekdays_are_real():
    assert G.year_line("your") == "Your year starts Fri 25 Dec 2026, or the day you claim it if that's later."


def test_new_emails_explain_the_service_and_follow_copy_rules():
    self_gift = dict(PAID_ROW, delivery="self", recipient_email=None, send_at=None)
    email_gift = dict(PAID_ROW, delivery="email", recipient_email="dad@x.com",
                      send_at="2026-12-25T12:00:00+00:00")
    subj_s, html_s, text_s = G.build_buyer_confirmation(self_gift)
    subj_e, html_e, text_e = G.build_buyer_confirmation(email_gift)
    subj_r, html_r, text_r = G.build_recipient_gift(dict(email_gift, message="Love you"))
    # The golfer always gets the explainer; the forward box only appears for self delivery.
    assert G.EXPLAINER in text_r and G.EXPLAINER in text_s
    assert "Forwarding?" in html_s and "Forwarding?" not in html_e
    assert "GL-ABCD-EFGH" in text_s and "GL-ABCD-EFGH" in text_e and "GL-ABCD-EFGH" in text_r
    for body in (subj_s, html_s, text_s, subj_e, html_e, text_e, subj_r, html_r, text_r):
        assert "!" not in body.replace("<!DOCTYPE", "").replace("<!--", "")
        assert "—" not in body
        assert "snipe" not in body.lower()


def test_gift_codes_never_read_with_single():
    # postgrest-py treats a single object with a truthy "message" as an API
    # error, and gift_codes has a message column (500 in prod, 2026-12-11).
    import pathlib, re
    for f in ("app/gift.py", "app/routers/gifts.py"):
        src = pathlib.Path(f).read_text()
        bad = re.findall(r'table\("gift_codes"\)[^;]{0,200}?\.(?:maybe_)?single\(\)', src)
        assert not bad, (f, bad)


def test_fetch_one_takes_first_row():
    q = MagicMock()
    q.limit.return_value.execute.return_value = MagicMock(data=[{"code": "A", "message": "Love you"}])
    assert G.fetch_one(q) == {"code": "A", "message": "Love you"}
    q.limit.assert_called_once_with(1)
    q.limit.return_value.execute.return_value = MagicMock(data=[])
    assert G.fetch_one(q) is None


def test_checkout_skips_founder_coupon_while_offer_closed():
    from app.routers import billing as B
    created = []
    profile = MagicMock(data={"stripe_customer_id": "cus_1", "gift_access_until": None})
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = profile
    with patch.object(B, "supabase_admin", db), \
         patch.object(B.stripe.checkout.Session, "create", side_effect=lambda **k: created.append(k) or MagicMock(url="u")), \
         patch.object(B, "settings") as s:
        s.founder_coupon_id, s.founder_offer_open, s.stripe_price_id = "coupon_x", False, "price_x"
        B.create_checkout_session(B.CheckoutSessionRequest(), current_user=MagicMock(id="u1", email="a@b.c"))
        s.founder_offer_open = True
        B.create_checkout_session(B.CheckoutSessionRequest(), current_user=MagicMock(id="u1", email="a@b.c"))
    assert "discounts" not in created[0]
    assert created[1]["discounts"] == [{"coupon": "coupon_x"}]


# ── Checkout reminder ────────────────────────────────────────────────────────

PENDING_ROW = {"id": "p1", "code": "GL-AAAA-BBBB", "status": "pending", "buyer_email": "Mom@x.com",
               "recipient_name": "Dad", "stripe_checkout_session_id": "cs_1",
               "created_at": "2026-12-13T16:43:00+00:00"}
NOW = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)


def test_reminder_sent_once_and_stamped():
    db = FakeDB({"gift_codes": [[PENDING_ROW], [], [{"id": "p1"}]]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=None), \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 1
    assert send.call_args[0][0] == "mom@x.com"
    assert "Dad" in send.call_args[0][2]
    stamp_ops = db.calls[2][1]
    assert ("update", ({"checkout_reminder_sent_at": NOW.isoformat()},), {}) in stamp_ops


def test_reminder_skipped_when_stamp_lost_race():
    db = FakeDB({"gift_codes": [[PENDING_ROW], [], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=None), \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 0
    send.assert_not_called()


def test_reminder_not_sent_if_bought_later():
    db = FakeDB({"gift_codes": [[PENDING_ROW], [{"id": "g9"}], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=None), \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 0
    send.assert_not_called()


def test_reminder_marks_paid_when_webhook_missed():
    paid = {"id": "cs_1", "payment_status": "paid", "metadata": {"gift_id": "p1"}}
    db = FakeDB({"gift_codes": [[PENDING_ROW]]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=paid), \
         patch.object(G, "mark_gift_paid") as mark, \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 0
    mark.assert_called_once_with(paid)
    send.assert_not_called()


def test_reminder_skipped_on_stripe_error():
    db = FakeDB({"gift_codes": [[PENDING_ROW]]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", side_effect=RuntimeError("down")), \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 0
    send.assert_not_called()


def test_reminder_failed_send_clears_stamp():
    db = FakeDB({"gift_codes": [[PENDING_ROW], [], [{"id": "p1"}], []]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=None), \
         patch.object(G, "_send_html", return_value=False):
        assert G.send_due_checkout_reminders(NOW) == 0
    assert ("update", ({"checkout_reminder_sent_at": None},), {}) in db.calls[3][1]


def test_one_reminder_per_buyer():
    other = dict(PENDING_ROW, id="p2", code="GL-CCCC-DDDD", buyer_email="mom@x.com")
    db = FakeDB({"gift_codes": [[PENDING_ROW, other], [], [{"id": "p1"}, {"id": "p2"}]]})
    with patch.object(G, "supabase_admin", db), \
         patch.object(G, "_stripe_session_paid", return_value=None), \
         patch.object(G, "_send_html", return_value=True) as send:
        assert G.send_due_checkout_reminders(NOW) == 1
    assert send.call_count == 1


def test_reminder_copy_rules():
    subject, html_body, text = G.build_checkout_reminder(PENDING_ROW)
    for s in (subject, text):
        assert "!" not in s and "—" not in s and "snipe" not in s.lower()
    assert "never to email you about this again" in text
    assert PENDING_ROW["recipient_name"] in text


def test_gift_page_event_whitelist_and_upsert():
    from fastapi.testclient import TestClient
    from app.main import app
    db = FakeDB({"gift_page_events": [[]]})
    with patch("app.routers.gifts.supabase_admin", db):
        c = TestClient(app)
        assert c.post("/gift/event", json={"sid": "abcdefgh12", "event": "form_start", "utm_content": "v19_main"}).status_code == 204
        assert c.post("/gift/event", json={"sid": "abcdefgh12", "event": "drop table"}).status_code == 204
    assert len(db.calls) == 1
