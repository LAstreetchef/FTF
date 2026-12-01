import io
import json

from app import app, db
from models import CampaignPage, CampaignView, QuoteRequest


def _login_admin(client):
    response = client.post("/admin/login", data={
        "username": "admin@example.com",
        "password": "admin-password-123",
    })
    assert response.status_code == 200
    with client.session_transaction() as sess:
        sess["campaign_csrf"] = CSRF


CSRF = "test-csrf-token"


def _import_sample(client):
    csv_body = (
        "company,contact_name,contact_email,personal_note,logo_url,suggested_dates,give_back_cause,slug\n"
        "Northwind Labs,Avery Chen,avery@northwind.example,A note for the Culver City floor.,,"
        "2026-12-04|2026-12-09|2026-12-11,a local school garden,northwind-labs\n"
        "Harbor & Pine,Jordan Hale,jordan@harborandpine.example,A Playa Vista note.,,2026-12-08|2026-12-15,,harbor-and-pine\n"
    )
    return client.post(
        "/admin/campaigns/import",
        data={"csv_file": (io.BytesIO(csv_body.encode()), "prospects.csv"), "csrf_token": CSRF},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def test_csv_import_and_green_truck_page(client):
    blocked = client.get("/admin/campaigns")
    assert blocked.status_code in (302, 303)

    _login_admin(client)
    imported = _import_sample(client)
    assert imported.status_code == 200
    assert b"Northwind Labs" in imported.data
    assert b"Copy link" in imported.data

    page = client.get("/c/northwind-labs")
    assert page.status_code == 200
    body = page.data
    assert b"Green Truck <span class=\"gt-x\">X</span> Northwind Labs" in body
    assert b"Holiday Truck Day" not in body
    assert b"GTLA" in body
    assert b"A note from Green Truck" in body
    assert b"Kam" not in body
    assert b"Miceli" not in body
    assert b"MotherTrucker Vegan Burger" in body
    assert b"Golden Rounds" in body
    assert b"Super-Food Salad Bowl" in body
    assert b"$1,750" in body
    assert b"Combo $18" in body
    assert b"Book now" in body
    assert b"See the menu" in body
    assert b"only be charged if this event reaches its funding goal" not in body
    assert b"Coachella" in body
    assert b"Malibu" in body
    assert b"fetchpriority=\"high\"" in body
    assert b"loading=\"lazy\"" in body
    assert b"truck-desert-vintage-01" in body
    assert b"gt-vintage" in body
    assert b"Food Truck Login" not in body
    assert b"Choose a food truck" not in body
    footer = [
        b"brand-classic-menu-board-01.jpg",
        b"food-avocado-toast-herbs-01.jpg",
        b"brand-inspiration-card-01.jpg",
        b"brand-breakfast-popup-card-01.jpg",
        b"event-string-lights-crowd-01.jpg",
        b"cabin-wine-toast-01.jpg",
        b"food-mother-trucker-graphic-01.jpg",
        b"press-peta-award-01.jpg",
        b"truck-field-solar-01.jpg",
        b"food-burger-magenta-studio-01.jpg",
        b"food-veggie-burger-chips-01.jpg",
        b"food-paleo-bowl-egg-02.jpg",
    ]
    for name in footer:
        assert name in body
    # The rest of the library stays in the manifest but is not dumped into the strip.
    assert b"food-sliders-01.jpg" not in body

    with app.app_context():
        record = CampaignPage.query.filter_by(slug="northwind-labs").one()
        assert CampaignView.query.filter_by(campaign_id=record.id).count() == 1


def test_office_reaches_the_goal_and_books_a_day(client):
    from datetime import datetime
    from unittest.mock import MagicMock, patch

    from models import Event, Pledge

    _login_admin(client)
    _import_sample(client)
    started = client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "organizer_email": "avery.chen@example.com",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    }, follow_redirects=True)
    assert started.status_code == 200
    assert b"Share" in started.data
    assert b"gt-menu-card" in started.data
    assert b">Menu</span>" in started.data
    assert b"0 of 98 combos" in started.data
    assert b"0%" in started.data
    assert b"0.0%" not in started.data
    assert b"left" in started.data

    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        event = Event.query.get(page.event_id)
        assert event.pledge_goal == 1750
        assert event.organizer_fee_charged is True
        assert event.organizer_fee_payment_intent is None
        assert event.status == "pending"
        assert page.preferred_weekday == "fri"
        assert page.contact_email == "avery.chen@example.com"
        assert event.organizer.email == "avery.chen@example.com"
        campaign_id = page.id

    intent = MagicMock()
    intent.id = "pi_test_combo"
    intent.status = "requires_capture"
    intent.amount = 1881

    def _intent_for(amount_cents):
        created = MagicMock()
        created.id = f"pi_{amount_cents}"
        created.status = "requires_capture"
        created.amount = amount_cents
        return created

    catalog_price = MagicMock(unit_amount=1800, currency="usd", product="prod_VbR57kEpMXLiP4")
    with patch("green_truck_menu.stripe.Price.retrieve", return_value=catalog_price) as read_price, \
         patch("utils.stripe.PaymentIntent.create", side_effect=lambda **kwargs: _intent_for(kwargs["amount"])) as create_intent, \
         patch("payments.stripe.PaymentIntent.confirm", side_effect=lambda intent_id, **kwargs: _intent_for(intent.amount)) as confirm_intent, \
         patch("utils.stripe.PaymentIntent.retrieve", side_effect=lambda intent_id: _intent_for(1881)), \
         patch("utils.stripe.PaymentIntent.capture", side_effect=lambda intent_id: _intent_for(1881)):
        from green_truck_menu import refresh_combo_price
        loaded = refresh_combo_price()
        assert loaded["source"] == "stripe"
        assert read_price.called
        first = client.post("/c/northwind-labs/pledge", data={
            "supporter_name": "Sam Coworker",
            "supporter_email": "sam.coworker@example.com",
            "quantity": "1",
            "entree": "MotherTrucker Vegan Burger",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True)
        assert first.status_code == 200, first.data[:400]
        assert create_intent.called
        assert confirm_intent.called
        created = create_intent.call_args.kwargs
        assert created["capture_method"] == "manual"
        assert created["amount"] == 1881
        assert created["metadata"]["subtotal"] == "18.00"
        assert created["metadata"]["fee"] == "0.81"
        assert created["metadata"]["fee_rate"] == "0.045"
        assert created["payment_method_types"] == ["card"]
        assert created["metadata"]["price_id"] == "price_1UaEDhBgt3ltA59nFLiZXZ2E"
        assert created["metadata"]["product_id"] == "prod_VbR57kEpMXLiP4"
        assert created["metadata"]["quantity"] == "1"
        assert created["metadata"]["campaign_slug"] == "northwind-labs"
        assert created["metadata"]["event_id"]
        assert created["description"] == "Green Truck Office Combo x1 - Northwind Labs"
        with app.app_context():
            pledge = Pledge.query.filter_by(email="sam.coworker@example.com").one()
            assert pledge.status == "pending"
            assert pledge.amount == 18
            assert abs(pledge.processing_fee - 0.81) < 0.001
        second = client.post("/c/northwind-labs/pledge", data={
            "supporter_name": "Sam Coworker",
            "supporter_email": "sam.coworker@example.com",
            "quantity": "97",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True)
        assert second.status_code == 200

    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        event = Event.query.get(page.event_id)
        assert event.is_goal_met()
        assert event.status == "funded"
        assert Pledge.query.filter_by(event_id=event.id, status="pending").count() == 0
        assert Pledge.query.filter_by(event_id=event.id, status="charged").count() == 2

    booked = client.post("/c/northwind-labs/book", data={"event_date": "2026-12-04"}, follow_redirects=True)
    assert booked.status_code == 200
    assert b"Your meal is on us" in booked.data

    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        event = Event.query.get(page.event_id)
        assert page.booked_date == "2026-12-04"
        assert event.organizer_entree_claimed is True
        assert event.status == "approved"
        assert event.date == datetime(2026, 12, 4, 11, 0)

    detail = client.get(f"/admin/campaigns/{campaign_id}")
    assert detail.status_code == 200
    assert b"100 Example Ave, Culver City" in detail.data
    assert b"avery.chen@example.com" in detail.data
    assert b"booked" in detail.data
    assert b"Your meal is on us" in detail.data
    assert b"logged" in detail.data
    listing = client.get("/admin/campaigns")
    assert b"Friday" in listing.data
    assert b"booked" in listing.data


def test_community_meal_drive(client):
    from unittest.mock import MagicMock, patch

    from models import EmailLog, Event

    _login_admin(client)
    csv_body = (
        "company,campaign_type,title,neighborhood,partner_name,match_line,goal_amount,slug,contact_name,contact_email,personal_note\n"
        'Feed LA,community,Feed LA,South Los Angeles,Example Shelter,"Every meal you buy, Example Shelter matches.",1750,feed-test,Alex Example,alex@feed-test.example,Example meal drive. Not a real one.\n'
    )
    imported = client.post(
        "/admin/campaigns/import",
        data={"csv_file": (io.BytesIO(csv_body.encode()), "meals.csv"), "csrf_token": CSRF},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert imported.status_code == 200
    page = client.get("/c/feed-test")
    assert page.status_code == 200
    body = page.data
    assert "Gift a meal —".encode() in body
    assert b"Gift 1 meal" in body
    assert "Buy meals —".encode() not in body
    assert b"Buy 1 meal" not in body
    assert b"0 of 98 meals funded" in body
    assert b"Family of 4" in body
    assert b"Date set once funded" in body
    assert b"not tax-deductible" in body
    assert b"Example Shelter" in body
    assert b"Book now" not in body
    assert b"Kam" not in body
    with app.app_context():
        record = CampaignPage.query.filter_by(slug="feed-test").one()
        event = Event.query.get(record.event_id)
        assert record.campaign_type == "community"
        assert event.pledge_goal == 1750
        assert event.status == "pending"

    customer = MagicMock(id="cus_meals")
    setup = MagicMock(id="seti_meals", status="succeeded")
    catalog_price = MagicMock(unit_amount=1800, currency="usd", product="prod_VbR57kEpMXLiP4")
    with patch("green_truck_menu.stripe.Price.retrieve", return_value=catalog_price), \
         patch("payments.stripe.Customer.create", return_value=customer) as create_customer, \
         patch("payments.stripe.SetupIntent.create", return_value=setup) as create_setup, \
         patch("payments.stripe.PaymentIntent.create") as create_charge:
        from green_truck_menu import refresh_combo_price
        refresh_combo_price()
        pledged = client.post("/c/feed-test/pledge", data={
            "supporter_name": "Sam Example",
            "supporter_email": "sam@feed-test.example",
            "quantity": "4",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True)
        assert pledged.status_code == 200, pledged.data[:500]
        assert create_customer.called
        assert create_setup.called
        assert create_setup.call_args.kwargs["usage"] == "off_session"
        assert create_charge.called is False
        assert b"I just bought 4 meals" in pledged.data
    with app.app_context():
        from models import Pledge
        pledge = Pledge.query.filter_by(email="sam@feed-test.example").one()
        assert pledge.amount == 72
        assert pledge.status == "pending"
        assert not (pledge.stripe_payment_intent_id or "").startswith("pi_")
        note = EmailLog.query.filter_by(recipient="sam@feed-test.example").one()
        assert "4 meals" in note.body
        assert "not tax-deductible" in note.body
        assert "E-TICKET" not in note.body


def test_long_community_charges_when_the_goal_is_met_and_not_before(client):
    from unittest.mock import MagicMock, patch

    from models import Event, Pledge

    _login_admin(client)
    csv_body = (
        "company,campaign_type,neighborhood,goal_amount,meal_price,deadline,slug,contact_name,contact_email,personal_note\n"
        "Long Check,community,Los Angeles,40,20,2026-12-31,long-check,Alex Example,alex@long-check.example,Example only.\n"
        "Long Miss,community,Los Angeles,400,20,2026-12-31,long-miss,Alex Example,alex@long-miss.example,Example only.\n"
    )
    assert client.post(
        "/admin/campaigns/import",
        data={"csv_file": (io.BytesIO(csv_body.encode()), "long.csv"), "csrf_token": CSRF},
        content_type="multipart/form-data",
        follow_redirects=True,
    ).status_code == 200
    page = client.get("/c/long-check")
    assert b"only charged if we reach 2 meals by Dec 31" in page.data
    assert b"$20" in page.data

    customer = MagicMock(id="cus_long")
    setup = MagicMock(id="seti_long", status="succeeded")

    def _charge(**kwargs):
        created = MagicMock()
        created.id = f"pi_{kwargs['amount']}"
        created.status = "succeeded"
        created.amount = kwargs["amount"]
        return created

    with patch("payments.stripe.Customer.create", return_value=customer), \
         patch("payments.stripe.SetupIntent.create", return_value=setup), \
         patch("payments.stripe.PaymentIntent.create", side_effect=_charge) as create_charge:
        first = client.post("/c/long-check/pledge", data={
            "supporter_name": "Sam Example",
            "supporter_email": "sam@long-check.example",
            "quantity": "1",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True)
        assert first.status_code == 200
        assert create_charge.called is False
        second = client.post("/c/long-check/pledge", data={
            "supporter_name": "Riley Example",
            "supporter_email": "riley@long-check.example",
            "quantity": "1",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True)
        assert second.status_code == 200
        assert create_charge.call_count == 2
        assert create_charge.call_args.kwargs["amount"] == 2090
        assert create_charge.call_args.kwargs["off_session"] is True
    with app.app_context():
        event = Event.query.get(CampaignPage.query.filter_by(slug="long-check").one().event_id)
        assert event.status == "funded"
        assert Pledge.query.filter_by(event_id=event.id, status="charged").count() == 2

    with patch("payments.stripe.Customer.create", return_value=customer), \
         patch("payments.stripe.SetupIntent.create", return_value=setup), \
         patch("payments.stripe.PaymentIntent.create") as missed_charge, \
         patch("payments.stripe.PaymentMethod.detach") as detach, \
         patch("payments.stripe.Customer.delete"):
        assert client.post("/c/long-miss/pledge", data={
            "supporter_name": "Sam Example",
            "supporter_email": "sam@long-miss.example",
            "quantity": "1",
            "stripe_payment_method": "pm_card_visa",
        }, follow_redirects=True).status_code == 200
        with app.app_context():
            record = CampaignPage.query.filter_by(slug="long-miss").one()
            record.deadline_on = "2020-01-01"
            db.session.commit()
        missed = client.get("/c/long-miss")
        assert b"No one was charged" in missed.data or b"not reach" in missed.data or missed.status_code == 200
        assert missed_charge.called is False
        assert detach.called
    with app.app_context():
        record = CampaignPage.query.filter_by(slug="long-miss").one()
        event = Event.query.get(record.event_id)
        assert event.status == "cancelled"
        pledge = Pledge.query.filter_by(event_id=event.id).one()
        assert pledge.status == "cancelled"
        assert not (pledge.stripe_payment_intent_id or "").startswith("pi_")


def test_sponsor_email_is_required_and_stored(client):
    from models import EmailLog

    _login_admin(client)
    _import_sample(client)
    missing = client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    })
    assert missing.status_code == 400
    assert b"Add your email." in missing.data
    assert b'type="email"' in missing.data
    bad = client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "organizer_email": "not-an-email",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    })
    assert bad.status_code == 400
    assert b"look right." in bad.data
    with app.app_context():
        assert CampaignPage.query.filter_by(slug="northwind-labs").one().event_id is None

    started = client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "organizer_email": "avery.chen@example.com",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    }, follow_redirects=True)
    assert started.status_code == 200
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        assert page.contact_email == "avery.chen@example.com"
        note = EmailLog.query.filter_by(recipient="avery.chen@example.com").one()
        assert "How it works for you" in note.body
        page_id = page.id
    detail = client.get(f"/admin/campaigns/{page_id}")
    assert b"avery.chen@example.com" in detail.data
    listing = client.get("/admin/campaigns")
    assert b"avery.chen@example.com" in listing.data


def test_progress_percent_is_a_whole_number(client):
    from models import Event

    _login_admin(client)
    _import_sample(client)
    assert client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "organizer_email": "avery.chen@example.com",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    }, follow_redirects=True).status_code == 200

    def show(amount):
        with app.app_context():
            page = CampaignPage.query.filter_by(slug="northwind-labs").one()
            event = Event.query.get(page.event_id)
            event.current_pledges = amount
            event.status = "pending"
            db.session.commit()
        body = client.get("/c/northwind-labs").data
        assert b"0.0%" not in body
        return body

    def meter(body, label):
        shown = label.replace("<", "&lt;")
        return f"to go · {shown}".encode() in body

    assert meter(show(0), "0%")
    tiny = show(1)
    assert meter(tiny, "<1%")
    assert meter(show(220), "12%")
    assert not meter(show(220), "13%")
    almost = show(1749)
    assert meter(almost, "99%")
    assert not meter(almost, "100%")
    assert meter(show(1750), "100%")


def test_anonymous_sponsor_is_unnamed_on_the_page(client):
    _login_admin(client)
    _import_sample(client)
    response = client.post("/c/harbor-and-pine/start", data={
        "organizer_name": "Jordan Hale",
        "organizer_email": "jordan.hale@example.com",
        "office_address": "50 Example St, Playa Vista",
        "guest_count": "20",
        "weekday": "tue",
        "sponsor_anonymous": "1",
    }, follow_redirects=True)
    assert response.status_code == 200
    assert b"A coworker is bringing Green Truck to Harbor" in response.data
    assert b"How it works for you" in response.data
    assert b"Copy message" in response.data
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="harbor-and-pine").one()
        assert page.sponsor_anonymous is True
        assert page.contact_name == "Jordan Hale"
    detail = client.get(f"/admin/campaigns/{page.id}")
    assert b"Jordan Hale" in detail.data
    assert b"Name off the page" in detail.data


def test_e2e_fund_goal_is_two_combos(client):
    from models import Event

    with app.app_context():
        db.session.add(CampaignPage(
            slug="e2e-fund",
            company_name="E2E Fund",
            contact_name="Pat Example",
            contact_email="pat@e2e-fund.example",
            personal_note="Not a customer.",
        ))
        db.session.commit()
    started = client.post("/c/e2e-fund/start", data={
        "organizer_name": "Pat Example",
        "organizer_email": "pat@e2e-fund.example",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "4",
        "weekday": "fri",
    }, follow_redirects=True)
    assert started.status_code == 200
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="e2e-fund").one()
        event = Event.query.get(page.event_id)
        assert event.pledge_goal == 36
    assert client.get("/c/northwind-labs/test-payments").status_code == 404
    assert client.post("/c/northwind-labs/test-release").status_code == 404


def test_deadline_releases_uncaptured_holds(client):
    from datetime import datetime, timedelta

    from models import Event, Pledge

    _login_admin(client)
    _import_sample(client)
    assert client.post("/c/northwind-labs/start", data={
        "organizer_name": "Avery Chen",
        "organizer_email": "avery.chen@example.com",
        "office_address": "100 Example Ave, Culver City",
        "guest_count": "40",
        "weekday": "fri",
    }, follow_redirects=True).status_code == 200
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        event = Event.query.get(page.event_id)
        event.created_at = datetime.utcnow() - timedelta(days=8)
        event.current_pledges = 18
        db.session.add(Pledge(
            email="late@example.com",
            amount=18,
            processing_fee=0.81,
            stripe_token="simulated",
            stripe_payment_intent_id="sim_deadline",
            event_id=event.id,
            status="pending",
        ))
        db.session.commit()

    missed = client.get("/c/northwind-labs")
    assert missed.status_code == 200
    assert b"Cards were not charged" in missed.data
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="northwind-labs").one()
        event = Event.query.get(page.event_id)
        pledge = Pledge.query.filter_by(stripe_payment_intent_id="sim_deadline").one()
        assert event.status == "cancelled"
        assert pledge.status == "cancelled"


def test_admin_preview_does_not_count_as_a_view(client):
    _login_admin(client)
    _import_sample(client)
    assert client.get("/c/harbor-and-pine?preview=1").status_code == 200
    with app.app_context():
        page = CampaignPage.query.filter_by(slug="harbor-and-pine").one()
        assert CampaignView.query.filter_by(campaign_id=page.id).count() == 0


def test_unknown_campaign_is_404(client):
    assert client.get("/c/not-a-real-company").status_code == 404
