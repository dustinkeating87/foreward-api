"""Fixed-code test phone numbers (app/util/test_phones.py)."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import app.util.fixed_phones as TP


def _db(rows):
    chain = MagicMock()
    for m in ("table", "select", "eq", "limit", "delete", "insert", "update"):
        getattr(chain, m).return_value = chain
    chain.execute.return_value = MagicMock(data=rows)
    return chain


@pytest.mark.real_test_phones
def test_lookup_returns_code_only_when_valid():
    with patch.object(TP, "supabase_admin", _db([{"code": "123456"}])):
        assert TP.fixed_phone_code("+14165550100") == "123456"
    with patch.object(TP, "supabase_admin", _db([{"code": "12ab"}])):
        assert TP.fixed_phone_code("+14165550100") is None
    with patch.object(TP, "supabase_admin", _db([])):
        assert TP.fixed_phone_code("+14165550100") is None


@pytest.mark.real_test_phones
def test_lookup_failure_is_a_normal_number():
    db = MagicMock()
    db.table.side_effect = RuntimeError("no table")
    with patch.object(TP, "supabase_admin", db):
        assert TP.fixed_phone_code("+14165550100") is None


def test_send_code_for_test_number_skips_sms_and_limits(monkeypatch):
    import app.routers.phone_verification as pv
    from app.main import app
    monkeypatch.setattr(pv, "fixed_phone_code", lambda phone: "424242")
    monkeypatch.setattr(pv, "settings", MagicMock(free_tier_enabled=True))
    db = _db([])
    app.state.ip_rate_limit = {}
    app.state.phone_rate_limit = {}
    with patch.object(pv, "supabase_admin", db), \
         patch.object(pv, "_send_sms") as sms, \
         patch.object(pv, "check_phone") as lookup:
        client = TestClient(app)
        for _ in range(5):  # past the 3-a-day limits
            r = client.post("/auth/send-verification-code", json={"phone": "+14165550100"})
            assert r.status_code == 200
    sms.assert_not_called()
    lookup.assert_not_called()
    inserted = [c.args[0] for c in db.insert.call_args_list]
    assert inserted and all(row["code"] == "424242" for row in inserted)
