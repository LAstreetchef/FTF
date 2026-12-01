"""Community meal charging: no double charges, agreed amounts, declines, and locks."""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import stripe

from app import app, db
from models import CampaignPage, EmailLog, Event, Pledge


def _drive(slug="charge-check", goal=40, price=20):
    import campaigns
    page, error = campaigns.upsert_campaign_row({
        "company": "Charge Check",
        "slug": slug,
        "campaign_type": "community",
        "neighborhood": "Skid Row, Los Angeles",
        "goal_amount": str(goal),
        "meal_price": str(price),
        "deadline": "2026-12-25",
        "contact_name": "Alex Example",
        "contact_email": f"alex@{slug}.example",
    })
    assert error is None
    db.session.commit()
    return page


def _pledge(page, n, quantity=1, amount=None, fee=None, status="pending"):
    amount = 20.0 * quantity if amount is None else amount
    fee = round(amount * 0.045, 2) if fee is None else fee
    pledge = Pledge(
        email=f"donor{n}@charge-check.example",
        amount=amount,
        processing_fee=fee,
        stripe_token=f"pm_test_{n}",
        event_id=page.event_id,
        status=status,
    )
    pledge.set_selected_menu_items([{
        "name": "Meal",
        "quantity": quantity,
        "stripe_customer": f"cus_test_{n}",
        "referral_code": f"ref{n:04d}",
        "pay_token": f"paytoken-{n}-xxxxxxxx",
    }])
    db.session.add(pledge)
    db.session.commit()
    Event.query.get(page.event_id).update_pledge_total()
    return pledge


def _intent(intent_id, status="succeeded", amount=2090):
    intent = MagicMock()
    intent.id = intent_id
    intent.status = status
    intent.amount = amount
    intent.client_secret = f"{intent_id}_secret"
    return intent


def test_goal_charges_once_with_idempotency_key_and_agreed_amount():
    import campaigns
    with app.test_request_context():
        page = _drive()
        first = _pledge(page, 1)
        second = _pledge(page, 2)
        # Price changes after people pledged. They still pay what they agreed to.
        page.meal_price = 25
        db.session.commit()
        calls = []

        def _create(**kwargs):
            calls.append(kwargs)
            return _intent(f"pi_{len(calls)}", amount=kwargs["amount"])

        with patch("payments.stripe.PaymentIntent.create", side_effect=_create):
            campaigns.sweep_campaign_deadlines(page)
            campaigns.sweep_campaign_deadlines(page)
            campaigns.sweep_campaign_deadlines()
        assert len(calls) == 2
        assert {c["amount"] for c in calls} == {2090}
        assert {c["idempotency_key"] for c in calls} == {
            f"ftf-pledge-{first.id}-charge",
            f"ftf-pledge-{second.id}-charge",
        }
        assert all(c["metadata"]["kind"] == "community_meal" for c in calls)
        assert Pledge.query.filter_by(event_id=page.event_id, status="charged").count() == 2
        assert Event.query.get(page.event_id).status == "funded"


def test_cut_off_charge_is_retried_with_the_same_key():
    import campaigns
    with app.test_request_context():
        page = _drive()
        pledge = _pledge(page, 1)
        _pledge(page, 2)
        keys = []

        def _timeout(**kwargs):
            keys.append(kwargs["idempotency_key"])
            raise stripe.APIConnectionError("timed out")

        with patch("payments.stripe.PaymentIntent.create", side_effect=_timeout):
            campaigns.sweep_campaign_deadlines(page)
        db.session.refresh(pledge)
        assert pledge.status == "charging"
        assert not (pledge.stripe_payment_intent_id or "")

        # Inside the stale window nobody touches it again.
        with patch("payments.stripe.PaymentIntent.create") as again:
            campaigns.sweep_campaign_deadlines(page)
            assert again.called is False

        pledge.charged_at = datetime.utcnow() - timedelta(minutes=11)
        Pledge.query.filter(Pledge.status == "charging").update(
            {"charged_at": datetime.utcnow() - timedelta(minutes=11)}
        )
        db.session.commit()
        retry_keys = []

        def _ok(**kwargs):
            retry_keys.append(kwargs["idempotency_key"])
            return _intent(f"pi_retry_{len(retry_keys)}")

        with patch("payments.stripe.PaymentIntent.create", side_effect=_ok):
            campaigns.sweep_campaign_deadlines(page)
        assert sorted(retry_keys) == sorted(keys)
        assert Pledge.query.filter_by(event_id=page.event_id, status="charged").count() == 2


def test_claim_is_won_by_one_caller_only():
    import campaigns
    with app.test_request_context():
        page = _drive(goal=400)
        pledge = _pledge(page, 1)
        assert campaigns._claim_for_charge(pledge.id) is True
        assert campaigns._claim_for_charge(pledge.id) is False


def test_decline_saves_the_intent_and_sends_one_private_pay_link():
    import campaigns
    with app.test_request_context():
        page = _drive()
        pledge = _pledge(page, 1)
        _pledge(page, 2)
        declined = stripe.CardError(
            "Your card was declined.", None, "card_declined",
            json_body={"error": {"type": "card_error", "code": "card_declined",
                                 "payment_intent": {"id": "pi_declined", "object": "payment_intent"}}},
        )

        def _create(**kwargs):
            if kwargs["idempotency_key"].endswith(f"-{pledge.id}-charge"):
                raise declined
            return _intent("pi_ok")

        with patch("payments.stripe.PaymentIntent.create", side_effect=_create):
            campaigns.sweep_campaign_deadlines(page)
        db.session.refresh(pledge)
        assert pledge.status == "payment_due"
        assert pledge.stripe_payment_intent_id == "pi_declined"
        links = EmailLog.query.filter_by(recipient=pledge.email, subject="Finish paying for your meal").all()
        assert len(links) == 1
        assert "paytoken-1-xxxxxxxx" in links[0].body
        assert "ref0001" not in links[0].body

        # More pledges after the goal do not re-email the declined donor.
        _pledge(page, 3)
        with patch("payments.stripe.PaymentIntent.create", side_effect=lambda **k: _intent("pi_3")):
            campaigns.sweep_campaign_deadlines(page)
        assert EmailLog.query.filter_by(recipient=pledge.email, subject="Finish paying for your meal").count() == 1
        # Declined pledges still count toward the goal, so the drive stays funded.
        assert Event.query.get(page.event_id).is_goal_met()


def test_pay_page_uses_the_private_token_not_the_referral_code(client):
    import campaigns
    with app.test_request_context():
        page = _drive()
        pledge = _pledge(page, 1, status="payment_due")
        pledge.stripe_payment_intent_id = "pi_due"
        db.session.commit()
        slug = page.slug
        pledge_id = pledge.id
    with patch("stripe.PaymentIntent.retrieve", return_value=_intent("pi_due", status="requires_payment_method")):
        assert client.get(f"/c/{slug}/pay/ref0001").status_code == 404
        shown = client.get(f"/c/{slug}/pay/paytoken-1-xxxxxxxx")
        assert shown.status_code == 200
        assert b"Enter a card" in shown.data
        assert b'id="card"' in shown.data
    with patch("stripe.PaymentIntent.retrieve", return_value=_intent("pi_due", status="succeeded")):
        done = client.post(f"/c/{slug}/pay/paytoken-1-xxxxxxxx")
        assert done.get_json()["status"] == "succeeded"
    with app.app_context():
        record = Pledge.query.get(pledge_id)
        assert record.status == "charged"
        assert EmailLog.query.filter(EmailLog.recipient == record.email, EmailLog.subject.like("Receipt:%")).count() == 1
    # Thank-you view needs the private token too.
    assert b"You\xe2\x80\x99re in." not in client.get(f"/c/{slug}?thanks=ref0001").data


def test_missed_goal_removes_saved_cards():
    import campaigns
    with app.test_request_context():
        page = _drive(goal=400)
        pledge = _pledge(page, 1)
        page.deadline_on = "2020-01-01"
        db.session.commit()
        with patch("payments.stripe.PaymentMethod.detach") as detach, \
             patch("payments.stripe.Customer.delete") as delete, \
             patch("payments.stripe.PaymentIntent.create") as charge:
            campaigns.sweep_campaign_deadlines(page)
        assert charge.called is False
        detach.assert_called_once_with("pm_test_1")
        delete.assert_called_once_with("cus_test_1")
        db.session.refresh(pledge)
        assert pledge.status == "cancelled"
        note = EmailLog.query.filter_by(recipient=pledge.email).one()
        assert "not charged" in note.body
        assert "hold" not in note.body


def test_example_pages_do_not_take_cards_with_a_live_key(client):
    with app.test_request_context():
        _drive(slug="feed-la-demo")
    with patch("payments.stripe.api_key", "sk_live_example"), \
         patch("payments.stripe.SetupIntent.create") as setup:
        page = client.get("/c/feed-la-demo")
        assert b"does not take payments" in page.data
        refused = client.post("/c/feed-la-demo/pledge", data={
            "supporter_name": "Sam Example",
            "supporter_email": "sam@feed-la-demo.example",
            "quantity": "1",
            "stripe_payment_method": "pm_card_visa",
        })
        assert refused.status_code == 400
        assert setup.called is False
        assert client.get("/c/feed-long-check/test-payments").status_code == 404


def test_meal_quantity_is_capped(client):
    with app.test_request_context():
        _drive(slug="cap-check", goal=4000)
    refused = client.post("/c/cap-check/pledge", data={
        "supporter_name": "Sam Example",
        "supporter_email": "sam@cap-check.example",
        "quantity": "200",
        "stripe_payment_method": "pm_card_visa",
    })
    assert refused.status_code == 400
    assert b"Choose 1 to 20 meals" in refused.data


def test_share_text_uses_the_meal_price():
    import campaigns
    with app.test_request_context():
        page = _drive(slug="share-check", goal=4000, price=20)
        text = campaigns._meal_share(page, "https://example.test/c/share-check")
        assert "$20 a meal" in text
        assert "$18" not in text
        assert "famil" not in text


def test_webhook_requires_a_signature(client, monkeypatch):
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    assert client.post("/stripe/webhook", data="{}").status_code == 503
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    assert client.post("/stripe/webhook", data="{}", headers={"Stripe-Signature": "bad"}).status_code == 400


def test_webhook_marks_a_processing_charge_paid(client, monkeypatch):
    with app.test_request_context():
        page = _drive(goal=400)
        pledge = _pledge(page, 1, status="charging")
        pledge_id = pledge.id
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    event = {
        "type": "payment_intent.succeeded",
        "data": {"object": {
            "id": "pi_hook",
            "amount": 2090,
            "metadata": {"kind": "community_meal", "pledge_id": str(pledge_id)},
        }},
    }
    with patch("stripe.Webhook.construct_event", return_value=event):
        assert client.post("/stripe/webhook", data="{}", headers={"Stripe-Signature": "ok"}).status_code == 200
        assert client.post("/stripe/webhook", data="{}", headers={"Stripe-Signature": "ok"}).status_code == 200
    with app.app_context():
        record = Pledge.query.get(pledge_id)
        assert record.status == "charged"
        assert record.stripe_payment_intent_id == "pi_hook"
        assert EmailLog.query.filter(EmailLog.recipient == record.email, EmailLog.subject.like("Receipt:%")).count() == 1


def test_admin_campaign_forms_need_the_csrf_token(client):
    client.post("/admin/login", data={"username": "admin@example.com", "password": "admin-password-123"})
    assert client.post("/admin/campaigns/import", data={}).status_code == 400


def test_about_section_explains_the_drive(client):
    import campaigns
    with app.test_request_context():
        page, _ = campaigns.upsert_campaign_row({
            "company": "Skid Row",
            "slug": "about-check",
            "campaign_type": "community",
            "neighborhood": "Skid Row, Los Angeles",
            "goal_amount": "4000",
            "meal_price": "20",
            "bonus_meals": "25",
            "deadline": "2026-12-25",
            "serve_date": "2027-01-01",
        })
        db.session.commit()
        page_id = page.id
    body = client.get("/c/about-check").data.decode()
    assert "About this drive" in body
    assert "Hot meals on January 1." in body
    assert "200 meals at $20 each, plus 25 from Green Truck if funded" in body
    assert "Dec 25, 11:59 pm Pacific" in body
    assert "$20 a meal + 4.5% service fee = $20.90" in body
    assert "saved, not charged" in body
    assert "nobody is charged and saved cards are removed" in body
    assert "not tax-deductible" in body
    assert "Each person picks their meal from the Green Truck menu" in body
    assert "picks what they want from the menu" in body

    client.post("/admin/login", data={"username": "admin@example.com", "password": "admin-password-123"})
    with client.session_transaction() as sess:
        sess["campaign_csrf"] = "tok"
    saved = client.post(f"/admin/campaigns/{page_id}/story", data={
        "csrf_token": "tok",
        "story_title": "New Year's Day on Skid Row.",
        "story": "First paragraph.\n\nSecond paragraph.",
    })
    assert saved.status_code == 302
    body = client.get("/c/about-check").data.decode()
    assert "New Year&#39;s Day on Skid Row." in body
    assert "<p>First paragraph.</p><p>Second paragraph.</p>" in body


def test_autofilled_trap_field_does_not_drop_a_real_card(client):
    with app.test_request_context():
        _drive(slug="autofill-check", goal=4000)
    customer = MagicMock(id="cus_autofill")
    setup = MagicMock(id="seti_autofill", status="succeeded")
    with patch("payments.stripe.Customer.create", return_value=customer), \
         patch("payments.stripe.SetupIntent.create", return_value=setup) as saved:
        # Chrome autofill put a website in the hidden field; Stripe.js still made a card.
        ok = client.post("/c/autofill-check/pledge", data={
            "supporter_name": "Mel Example",
            "supporter_email": "mel@autofill-check.example",
            "quantity": "1",
            "stripe_payment_method": "pm_card_visa",
            "company_website": "https://example.com",
        })
        assert ok.status_code == 302
        assert "thanks=" in ok.headers["Location"]
        assert saved.called
        # A bot with no Stripe card is still dropped.
        bot = client.post("/c/autofill-check/pledge", data={
            "supporter_name": "Bot",
            "supporter_email": "bot@autofill-check.example",
            "quantity": "1",
            "gt_hp": "spam",
        })
        assert bot.status_code == 302
        assert "thanks=" not in bot.headers["Location"]
    with app.app_context():
        assert Pledge.query.filter_by(email="mel@autofill-check.example").count() == 1
        assert Pledge.query.filter_by(email="bot@autofill-check.example").count() == 0
    assert b'name="company_website"' not in client.get("/c/autofill-check").data
