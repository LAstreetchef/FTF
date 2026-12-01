from unittest.mock import patch

from app import app, configure_payments
from green_truck_menu import DEFAULT_TEST_PRICE_ID, combo_price_id, refresh_combo_price


def _restore_test_mode():
    import os
    os.environ["STRIPE_TEST_MODE"] = "true"
    os.environ["STRIPE_SECRET_KEY"] = "sk_test_smoke"
    os.environ["STRIPE_PUBLISHABLE_KEY"] = "pk_test_smoke"
    os.environ.pop("STRIPE_SECRET_KEY_LIVE", None)
    os.environ.pop("STRIPE_PUBLISHABLE_KEY_LIVE", None)
    os.environ.pop("STRIPE_COMBO_PRICE_ID", None)
    with patch("app._probe_stripe_permissions"):
        configure_payments()


def test_live_mode_accepts_restricted_key(monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_MODE", "false")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_live_example")
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", "pk_live_example")
    monkeypatch.delenv("STRIPE_SECRET_KEY_LIVE", raising=False)
    monkeypatch.delenv("STRIPE_PUBLISHABLE_KEY_LIVE", raising=False)
    try:
        with patch("app._probe_stripe_permissions") as probe:
            configure_payments()
        assert app.config["PAYMENTS_MODE"] == "stripe"
        assert app.config["STRIPE_MODE"] == "live"
        assert app.config["STRIPE_PUBLISHABLE_KEY"] == "pk_live_example"
        probe.assert_called_once()
    finally:
        _restore_test_mode()


def test_live_secret_alias_is_accepted(monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_MODE", "false")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "")
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", "pk_live_example")
    monkeypatch.setenv("STRIPE_SECRET_KEY_LIVE", "rk_live_example")
    monkeypatch.delenv("STRIPE_PUBLISHABLE_KEY_LIVE", raising=False)
    try:
        with patch("app._probe_stripe_permissions"):
            configure_payments()
        assert app.config["STRIPE_MODE"] == "live"
    finally:
        _restore_test_mode()


def test_test_mode_refuses_a_live_restricted_key(monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_MODE", "true")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_live_example")
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", "pk_live_example")
    try:
        configure_payments()
        assert app.config["PAYMENTS_MODE"] != "stripe"
        assert app.config["STRIPE_MODE"] != "live"
    finally:
        _restore_test_mode()


def test_live_mode_does_not_use_the_test_combo_price(monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_MODE", "false")
    monkeypatch.setenv("STRIPE_COMBO_PRICE_ID", DEFAULT_TEST_PRICE_ID)
    assert combo_price_id() == ""
    monkeypatch.delenv("STRIPE_COMBO_PRICE_ID", raising=False)
    assert combo_price_id() == ""


def test_missing_customer_is_not_a_permission_failure():
    from app import _permission_denied
    assert _permission_denied(Exception("No such customer: 'cus_doesnotexist'")) is False
    assert _permission_denied(Exception("The provided key does not have the required permissions")) is True


def test_price_read_failure_falls_back(monkeypatch):
    monkeypatch.setenv("STRIPE_TEST_MODE", "false")
    monkeypatch.setenv("STRIPE_COMBO_PRICE_ID", "price_live_example")
    import stripe
    stripe.api_key = "rk_live_example"
    with patch("green_truck_menu.stripe.Price.retrieve", side_effect=PermissionError("no prices")):
        loaded = refresh_combo_price()
    assert loaded["source"] == "fallback"
    assert loaded["unit_cents"] == 1800
