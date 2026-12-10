"""
customer.subscription.deleted must pause the user's alerts by the canonical
status column, since /export-alerts (what the scraper polls) reads status='active'.
Only alerts currently status='active' are touched (fired/expired keep their state).
"""
from unittest.mock import MagicMock, patch

from app.routers import billing


def _db():
    db = MagicMock()
    tables = {}

    def table_side(name):
        if name not in tables:
            t = MagicMock()
            for m in ("select", "update", "eq", "maybe_single"):
                getattr(t, m).return_value = t
            if name == "user_profiles":
                t.execute.return_value = MagicMock(data={"id": "user-1"})
            tables[name] = t
        return tables[name]

    db.table.side_effect = table_side
    return db, tables


def test_subscription_deleted_pauses_active_alerts():
    db, tables = _db()
    with patch.object(billing, "supabase_admin", db):
        billing._handle_subscription_deleted({"id": "sub_123"})

    alerts = tables["alert_profiles"]
    alerts.update.assert_called_once_with({"active": False, "status": "paused"})
    eq_calls = [c.args for c in alerts.eq.call_args_list]
    assert ("user_id", "user-1") in eq_calls
    assert ("status", "active") in eq_calls


def test_unknown_subscription_touches_nothing():
    db, tables = _db()
    tables_up = db.table("user_profiles")
    tables_up.execute.return_value = MagicMock(data=None)
    with patch.object(billing, "supabase_admin", db):
        billing._handle_subscription_deleted({"id": "sub_unknown"})
    assert "alert_profiles" not in tables
