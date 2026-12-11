import pytest


@pytest.fixture(autouse=True)
def _no_test_phone_lookup(monkeypatch, request):
    """Keep unit tests off the network: test-phone lookups return None
    unless a test opts in with @pytest.mark.real_test_phones."""
    if request.node.get_closest_marker("real_test_phones"):
        return
    import app.routers.auth as auth
    import app.routers.phone_verification as pv
    monkeypatch.setattr(auth, "fixed_phone_code", lambda phone: None)
    monkeypatch.setattr(pv, "fixed_phone_code", lambda phone: None)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_test_phones: use the real fixed_phone_code lookup")
