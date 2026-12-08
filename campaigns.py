"""Green Truck holiday pages. One shareable URL per prospect company.

These pages are Green Truck only: no other trucks, no marketplace.
Photographs come from static/images/green-truck/manifest.json, with
optional server-side overrides in instance/campaign_photos/.
"""

import csv
import hashlib
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import date, datetime, timedelta
from urllib.parse import quote

from flask import abort, flash, redirect, render_template, request, send_from_directory, session, url_for
from sqlalchemy import and_, func, inspect, or_, update
from werkzeug.security import generate_password_hash
from app import app, db
from green_truck_menu import (
    CLASSIC_MENU,
    ENTREES,
    campaign_fee_rate,
    combo_charge,
    combo_description,
    combo_label,
    campaign_days,
    combo_price,
    combo_price_id,
    combo_product_id,
    combo_unit_cents,
    combos_needed,
    minimum_amount,
    minimum_label,
)
from models import (
    CampaignPage,
    CampaignView,
    EmailLog,
    Event,
    FoodTruck,
    Organizer,
    Pledge,
    QuoteRequest,
)
from payments import authorize_card, charge_off_session, forget_card, save_card, stripe_is_live
from utils import (
    charge_stripe_payment,
    generate_ticket_code,
    release_and_notify_pledgers,
    send_conditional_pledge_confirmation,
    send_email,
)

HERO_FILE = "truck-exterior-02.jpg"
VINTAGE_FILE = "truck-desert-vintage-01.jpg"

CSV_FIELDS = [
    "company",
    "contact_name",
    "contact_email",
    "personal_note",
    "logo_url",
    "suggested_dates",
    "give_back_cause",
    "slug",
    "sponsor_anonymous",
    "campaign_type",
    "title",
    "neighborhood",
    "partner_name",
    "serve_date",
    "deadline",
    "match_line",
    "goal_amount",
    "meal_price",
    "bonus_meals",
    "story_title",
    "story",
]

DEMO_CAMPAIGNS = [
    {
        "slug": "northwind-labs",
        "company_name": "Northwind Labs",
        "contact_name": "Avery Chen",
        "contact_email": "avery@northwind.example",
        "personal_note": "Avery — for the Culver City floor. The truck can sit in the lot and cook to order, or we can drop a holiday lunch at the desk. December is open.",
        "suggested_dates": ["2026-12-04", "2026-12-09", "2026-12-11", "2026-12-16"],
        "give_back_cause": "a local school garden",
    },
    {
        "slug": "harbor-and-pine",
        "company_name": "Harbor & Pine",
        "contact_name": "Jordan Hale",
        "contact_email": "jordan@harborandpine.example",
        "personal_note": "Jordan — Playa Vista offices are an easy roll for us. Happy to park the truck for the team or pack a staff lunch and leave it with you.",
        "suggested_dates": ["2026-12-08", "2026-12-10", "2026-12-15", "2026-12-17"],
        "give_back_cause": "",
    },
    {
        "slug": "lumen-desk",
        "company_name": "Lumen Desk",
        "contact_name": "Sam Okonkwo",
        "contact_email": "sam@lumendesk.example",
        "personal_note": "Sam — Santa Monica is on the route. If the lot is tight, drop-off is just as good. Tell me the headcount and I’ll price the day.",
        "suggested_dates": ["2026-12-03", "2026-12-07", "2026-12-14", "2026-12-18"],
        "give_back_cause": "",
    },
    {
        "slug": "preview",
        "company_name": "Preview Office",
        "contact_name": "Pat Example",
        "contact_email": "pat@preview.example",
        "personal_note": "Pat — this sample page is for trying the truck day. Share it with the office. Nothing here is a real customer.",
        "suggested_dates": ["2026-12-04", "2026-12-11", "2026-12-18"],
        "give_back_cause": "",
    },
]

WEEKDAYS = (
    ("mon", "Mon"),
    ("tue", "Tue"),
    ("wed", "Wed"),
    ("thu", "Thu"),
    ("fri", "Fri"),
)
_WEEKDAY_NAME = {
    "mon": "Monday",
    "tue": "Tuesday",
    "wed": "Wednesday",
    "thu": "Thursday",
    "fri": "Friday",
}

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def slugify(value):
    slug = _SLUG_RE.sub("-", (value or "").strip().lower()).strip("-")
    return slug[:80]


def possessive(name):
    name = (name or "").strip()
    if name.lower().endswith("s"):
        return f"{name}'"
    return f"{name}'s"


def parse_dates(raw):
    dates = []
    for part in re.split(r"[|;,]", raw or ""):
        part = part.strip()
        if not part:
            continue
        try:
            dates.append(datetime.strptime(part, "%Y-%m-%d").date().isoformat())
        except ValueError:
            continue
    # Keep order, drop duplicates.
    seen = set()
    unique = []
    for item in dates:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def format_date(iso_date):
    try:
        return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%a, %b %-d")
    except ValueError:
        return iso_date


def safe_logo(url):
    url = (url or "").strip()
    if url.startswith("https://") and " " not in url and len(url) <= 500:
        return url
    return ""


def static_photo_dir():
    return os.path.join(app.root_path, "static", "images", "green-truck")


def override_photo_dir():
    return os.path.join(app.instance_path, "campaign_photos")


def _static_url(filename):
    return url_for("static", filename=f"images/green-truck/img/{filename}")


def _upload_url(filename):
    return url_for("campaign_photo_file", filename=filename)


def _manifest_images():
    path = os.path.join(static_photo_dir(), "manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        logging.warning("Could not read Green Truck photo manifest")
        return []
    images = data.get("images") or []
    return [item for item in images if item.get("filename")]


def _overrides():
    path = os.path.join(override_photo_dir(), "overrides.json")
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_photo(item):
    """Build src/srcset for one manifest image. Missing files stay placeholders."""
    filename = os.path.basename(item.get("filename") or "")
    stem = filename.rsplit(".", 1)[0]
    photo = {
        "id": stem,
        "file": filename,
        "category": item.get("category") or "",
        "alt": item.get("description") or "Green Truck",
        "caption": item.get("description") or "",
        "width": int(item.get("width") or 1600),
        "height": int(item.get("height") or 1067),
        "src": None,
        "srcset": None,
        "webp_srcset": None,
        "placeholder": True,
        "vintage": filename == VINTAGE_FILE,
    }
    override = _overrides().get(stem)
    if override and os.path.isfile(os.path.join(override_photo_dir(), override)):
        small = f"{stem}-800.jpg"
        photo.update(src=_upload_url(override), placeholder=False, vintage=filename == VINTAGE_FILE)
        if os.path.isfile(os.path.join(override_photo_dir(), small)):
            photo["srcset"] = f"{_upload_url(small)} 800w, {_upload_url(override)} 1600w"
        return photo
    folder = os.path.join(static_photo_dir(), "img")
    jpg_path = os.path.join(folder, filename)
    if not filename or not os.path.isfile(jpg_path):
        return photo
    photo["src"] = _static_url(filename)
    photo["placeholder"] = False
    if filename == VINTAGE_FILE:
        small_webp = f"{stem}-480.webp"
        if os.path.isfile(os.path.join(folder, small_webp)):
            photo["webp_srcset"] = f"{_static_url(small_webp)} 480w"
        photo["srcset"] = None
        return photo
    webp_800 = f"{stem}-800.webp"
    webp_1600 = f"{stem}-1600.webp"
    parts = []
    if os.path.isfile(os.path.join(folder, webp_800)):
        parts.append(f"{_static_url(webp_800)} 800w")
    if os.path.isfile(os.path.join(folder, webp_1600)):
        parts.append(f"{_static_url(webp_1600)} 1600w")
    if parts:
        photo["webp_srcset"] = ", ".join(parts)
    return photo


def photo_library():
    library = {}
    for item in _manifest_images():
        photo = resolve_photo(item)
        if photo["id"]:
            library[photo["file"]] = photo
    return library


def photo_list():
    return [resolve_photo(item) for item in _manifest_images()]


def _visitor_hash():
    salt = str(app.secret_key or "")
    raw = f"{salt}|{request.remote_addr or ''}|{request.user_agent.string[:160] if request.user_agent else ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _record_view(page):
    if request.args.get("preview") == "1" and session.get("admin_id"):
        return
    referrer = (request.referrer or "")[:300]
    db.session.add(CampaignView(
        campaign_id=page.id,
        visitor_hash=_visitor_hash(),
        referrer=referrer,
    ))
    db.session.commit()


def _notify_email():
    return (os.environ.get("CAMPAIGN_NOTIFY_EMAIL") or os.environ.get("ADMIN_EMAIL") or "").strip()


def _send_quote_email(page, quote):
    recipient = _notify_email()
    if not recipient or app.config.get("MAIL_SUPPRESS_SEND"):
        return False
    format_label = {
        "truck": "Truck in the lot",
        "dropoff": "Drop-off catering",
    }.get(quote.service_format, "Classic menu")
    give = "No"
    if quote.give_back:
        give = f"Yes — {quote.give_back_percent or 10}% for {quote.cause or 'a cause they will name'}"
        if quote.preorder_requested:
            give += ". They want a private pre-order page."
    body = (
        f"New Green Truck holiday request from {page.company_name}\n\n"
        f"Page: {request.url_root.rstrip('/')}/c/{page.slug}\n"
        f"Contact: {quote.organizer_name} <{quote.organizer_email}>\n"
        f"Format: {format_label}\n"
        f"Date: {quote.event_date}\n"
        f"Headcount: {quote.headcount}\n"
        f"Location: {quote.location}\n"
        f"Give-back: {give}\n"
        f"Notes: {quote.notes or '—'}\n"
    )
    return send_email(recipient, f"Holiday truck request — {page.company_name}", body)


def _require_admin():
    if not session.get("admin_id"):
        return redirect(url_for("admin_login"))
    return None


def ensure_desk_check():
    """One fictional office so the event page has a public URL. Not a customer."""
    if os.environ.get("APP_ENV") == "testing":
        return
    if CampaignPage.query.filter_by(slug="desk-check").first():
        return
    page = CampaignPage(
        slug="desk-check",
        company_name="Desk Check",
        contact_name="Pat Example",
        contact_email="pat@desk-check.example",
        personal_note="Pat — this sample page is for the office event layout. It is not a customer.",
    )
    page.set_suggested_dates(["2026-12-04", "2026-12-11", "2026-12-18"])
    db.session.add(page)
    db.session.commit()


def ensure_anon_check():
    """Fictional anonymous-sponsor page. Not a customer."""
    if os.environ.get("APP_ENV") == "testing":
        return
    if CampaignPage.query.filter_by(slug="anon-check").first():
        return
    page = CampaignPage(
        slug="anon-check",
        company_name="Anon Check",
        contact_name="Alex Example",
        contact_email="alex@anon-check.example",
        personal_note="This sample page checks the unnamed host. It is not a customer.",
        sponsor_anonymous=True,
    )
    page.set_suggested_dates(["2026-12-02", "2026-12-09", "2026-12-16"])
    db.session.add(page)
    db.session.commit()


E2E_SLUGS = {"e2e-fund", "e2e-miss", "feed-la-check", "feed-long-check", "feed-long-miss"}
E2E_FUND_GOAL = 36.0

# Fictional pages. With a live Stripe key they show the page but never take a card.
EXAMPLE_SLUGS = E2E_SLUGS | {
    "feed-la-demo",
    "desk-check",
    "anon-check",
    "preview",
    "northwind-labs",
    "harbor-and-pine",
    "lumen-desk",
}


def _honeypot_tripped(card_ok=False):
    """Bot trap. A real Stripe card (pm_...) means a person, so it wins over a
    field that browser autofill may have filled. Every hit is logged."""
    value = (request.form.get("gt_hp") or request.form.get("company_website") or "").strip()
    if not value:
        return False
    card = (request.form.get("stripe_payment_method") or "").strip()
    if card_ok and card.startswith("pm_"):
        logging.warning("Honeypot filled on %s but a card came with it; treating as a person", request.path)
        return False
    logging.warning("Honeypot tripped on %s from %s", request.path, _client_ip())
    return True


def _payments_locked(page):
    """True when a fictional page would otherwise charge a real card."""
    return page.slug in EXAMPLE_SLUGS and stripe_is_live()


def _max_meals():
    raw = (os.environ.get("CAMPAIGN_MAX_MEALS") or "20").strip()
    try:
        value = int(raw)
    except ValueError:
        value = 20
    return max(1, min(value, 200))


def _charge_batch_size():
    raw = (os.environ.get("CAMPAIGN_CHARGE_BATCH") or "15").strip()
    try:
        value = int(raw)
    except ValueError:
        value = 15
    return max(1, min(value, 100))


# A pledge left in "charging" this long was cut off mid-charge. It is retried
# with the same Stripe idempotency key, so the card is never charged twice.
STALE_CHARGING = timedelta(minutes=10)

_SAVE_ATTEMPTS = {}
_SAVE_LOCK = threading.Lock()


def _client_ip():
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return forwarded or request.remote_addr or "unknown"


def _save_card_allowed(email):
    """Slow card testing: 5 card saves per IP and 5 per email per 10 minutes,
    60 site-wide. In memory, so it resets on deploy."""
    if app.config.get("TESTING"):
        return True
    now = time.time()
    window = 600
    keys = ((f"ip:{_client_ip()}", 5), (f"email:{(email or '').lower()}", 5), ("all", 60))
    with _SAVE_LOCK:
        for key, _ in keys:
            bucket = _SAVE_ATTEMPTS.setdefault(key, deque())
            while bucket and now - bucket[0] > window:
                bucket.popleft()
        if any(len(_SAVE_ATTEMPTS[key]) >= limit for key, limit in keys):
            return False
        for key, _ in keys:
            _SAVE_ATTEMPTS[key].append(now)
    return True


def _csrf_token():
    token = session.get("campaign_csrf")
    if not token:
        token = secrets.token_urlsafe(24)
        session["campaign_csrf"] = token
    return token


def _check_csrf():
    expected = session.get("campaign_csrf") or ""
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    if not expected or not hmac.compare_digest(expected, supplied):
        abort(400)


app.jinja_env.globals["campaign_csrf"] = _csrf_token


def ensure_e2e_checks():
    """Two fictional offices for a Stripe test-card walk. Not customers."""
    if os.environ.get("APP_ENV") == "testing":
        return
    samples = (
        ("e2e-fund", "E2E Fund", "pat@e2e-fund.example", "This sample funds on two test combos. It is not a customer."),
        ("e2e-miss", "E2E Miss", "pat@e2e-miss.example", "This sample is released before the goal. It is not a customer."),
    )
    for slug, company, email, note in samples:
        if CampaignPage.query.filter_by(slug=slug).first():
            continue
        page = CampaignPage(
            slug=slug,
            company_name=company,
            contact_name="Pat Example",
            contact_email=email,
            personal_note=note,
        )
        page.set_suggested_dates(["2026-12-04", "2026-12-11", "2026-12-18"])
        db.session.add(page)
    db.session.commit()


def _e2e_page(slug):
    if slug not in E2E_SLUGS:
        return None
    if stripe_is_live() and not session.get("admin_id"):
        return None
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page or not (page.contact_email or "").endswith(".example"):
        return None
    return page


def ensure_feed_la_demo():
    """Example community meal drive. Not a customer, and not /c/preview."""
    if os.environ.get("APP_ENV") == "testing":
        return
    samples = (
        {
            "slug": "feed-la-demo",
            "company_name": "Feed LA",
            "neighborhood": "South Los Angeles",
            "note": "Hot meals for families in Los Angeles. This page is an example. It is not a real drive.",
        },
        {
            "slug": "feed-la-check",
            "company_name": "Feed LA Check",
            "neighborhood": "Los Angeles",
            "note": "Example page for a test-card hold. It is not a real drive.",
        },
    )
    for item in samples:
        if CampaignPage.query.filter_by(slug=item["slug"]).first():
            continue
        page = CampaignPage(
            slug=item["slug"],
            company_name=item["company_name"],
            contact_name="Alex Example",
            contact_email=f"alex@{item['slug']}.example",
            personal_note=item["note"],
            campaign_type="community",
            neighborhood=item["neighborhood"],
            partner_name="Example Shelter",
            match_line="Every meal you buy, Example Shelter matches.",
            goal_amount=1750,
        )
        db.session.add(page)
        db.session.flush()
        _ensure_community_event(page)
    extra = (
        {
            "slug": "feed-long-check",
            "company_name": "Feed Long Check",
            "neighborhood": "Los Angeles",
            "note": "Example page for a saved-card charge. It is not a real drive.",
            "goal_amount": 40,
            "meal_price": 20,
            "deadline_on": "2026-12-31",
            "partner_name": "",
            "match_line": "",
            "bonus_meals": 0,
        },
        {
            "slug": "feed-long-miss",
            "company_name": "Feed Long Miss",
            "neighborhood": "Los Angeles",
            "note": "Example page for a missed meal goal. It is not a real drive.",
            "goal_amount": 400,
            "meal_price": 20,
            "deadline_on": "2026-12-31",
            "partner_name": "",
            "match_line": "",
            "bonus_meals": 0,
        },
        {
            "slug": "skid-row-new-year",
            "company_name": "Skid Row",
            "neighborhood": "Skid Row, Los Angeles",
            "note": "New Year's Day meals, handed out on Skid Row. Anyone can buy a meal.",
            "goal_amount": 4000,
            "meal_price": 20,
            "deadline_on": "2026-12-25",
            "serve_date": "2027-01-01",
            "partner_name": "",
            "match_line": "",
            "bonus_meals": 25,
        },
    )
    for item in extra:
        if CampaignPage.query.filter_by(slug=item["slug"]).first():
            continue
        page = CampaignPage(
            slug=item["slug"],
            company_name=item["company_name"],
            contact_name="Alex Example",
            contact_email=f"alex@{item['slug']}.example",
            personal_note=item["note"],
            campaign_type="community",
            neighborhood=item["neighborhood"],
            partner_name=item.get("partner_name") or "",
            match_line=item.get("match_line") or "",
            goal_amount=item["goal_amount"],
            meal_price=item["meal_price"],
            deadline_on=item["deadline_on"],
            serve_date=item.get("serve_date") or "",
            bonus_meals=item.get("bonus_meals") or 0,
        )
        db.session.add(page)
        db.session.flush()
        _ensure_community_event(page)
    db.session.commit()


def seed_demo_campaigns():
    """Fictional prospects only. Never real customer names or inboxes."""
    if os.environ.get("APP_ENV") == "production":
        return
    flag = (os.environ.get("SEED_DEMO_DATA") or "").strip().lower()
    if flag not in {"1", "true", "yes", "on"}:
        return
    for item in DEMO_CAMPAIGNS:
        page = CampaignPage.query.filter_by(slug=item["slug"]).first()
        if page:
            continue
        page = CampaignPage(
            slug=item["slug"],
            company_name=item["company_name"],
            contact_name=item["contact_name"],
            contact_email=item["contact_email"],
            personal_note=item["personal_note"],
            give_back_cause=item["give_back_cause"],
        )
        page.set_suggested_dates(item["suggested_dates"])
        db.session.add(page)
    db.session.commit()


def upsert_campaign_row(row):
    company = (row.get("company") or "").strip()
    if not company:
        return None, "Each row needs a company name."
    slug = slugify(row.get("slug") or company)
    if not slug:
        return None, f"Could not make a URL slug for {company}."
    logo = (row.get("logo_url") or "").strip()
    if logo and not safe_logo(logo):
        logo = ""
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page:
        page = CampaignPage(slug=slug, company_name=company)
        db.session.add(page)
    page.company_name = company[:160]
    page.contact_name = (row.get("contact_name") or "")[:120]
    page.contact_email = (row.get("contact_email") or "")[:200]
    note = (row.get("personal_note") or "").strip()
    if not note:
        note = (
            f"We would like to bring Green Truck to {company} this December — "
            "the truck in the lot, or a holiday lunch dropped at the office."
        )
    page.personal_note = note[:2000]
    page.logo_url = safe_logo(logo)
    page.give_back_cause = (row.get("give_back_cause") or "")[:200]
    page.set_suggested_dates(parse_dates(row.get("suggested_dates") or ""))
    if "sponsor_anonymous" in row:
        page.sponsor_anonymous = (row.get("sponsor_anonymous") or "").strip().lower() in {"1", "true", "yes", "on"}
    title = (row.get("title") or "").strip()
    if title:
        page.company_name = title[:160]
    kind = (row.get("campaign_type") or "").strip().lower()
    if kind in {"community", "feed-la", "feed la"}:
        page.campaign_type = "community"
        if "neighborhood" in row:
            page.neighborhood = (row.get("neighborhood") or "").strip()[:120]
        if "partner_name" in row:
            page.partner_name = (row.get("partner_name") or "").strip()[:160]
        if "serve_date" in row:
            page.serve_date = (row.get("serve_date") or "").strip()[:10]
        if "deadline" in row:
            page.deadline_on = (row.get("deadline") or "").strip()[:10]
        if "match_line" in row:
            page.match_line = (row.get("match_line") or "").strip()[:240]
        if "goal_amount" in row and (row.get("goal_amount") or "").strip():
            try:
                page.goal_amount = float(row.get("goal_amount"))
            except ValueError:
                return None, f"Goal for {company} should be a number of dollars."
        if "meal_price" in row and (row.get("meal_price") or "").strip():
            try:
                page.meal_price = float(row.get("meal_price"))
            except ValueError:
                return None, f"Meal price for {company} should be a number of dollars."
        if "story_title" in row:
            page.story_title = (row.get("story_title") or "").strip()[:160]
        if "story" in row:
            page.story = (row.get("story") or "").strip()[:6000]
        if "bonus_meals" in row and (row.get("bonus_meals") or "").strip():
            try:
                page.bonus_meals = int(row.get("bonus_meals"))
            except ValueError:
                return None, f"Bonus meals for {company} should be a whole number."
        db.session.flush()
        _ensure_community_event(page)
    return page, None


def _campaign_counts():
    views = dict(db.session.query(CampaignView.campaign_id, func.count(CampaignView.id)).group_by(CampaignView.campaign_id))
    unique = dict(
        db.session.query(CampaignView.campaign_id, func.count(func.distinct(CampaignView.visitor_hash)))
        .group_by(CampaignView.campaign_id)
    )
    requests = dict(db.session.query(QuoteRequest.campaign_id, func.count(QuoteRequest.id)).group_by(QuoteRequest.campaign_id))
    return views, unique, requests


def ensure_campaign_columns():
    """Add sponsor fields on databases created before this flow."""
    try:
        columns = {col["name"] for col in inspect(db.engine).get_columns("campaign_page")}
    except Exception:
        db.session.rollback()
        return
    additions = {
        "event_id": "INTEGER",
        "office_address": "VARCHAR(240)",
        "guest_count": "INTEGER",
        "preferred_weekday": "VARCHAR(3)",
        "booked_date": "VARCHAR(10)",
        "available_dates": "TEXT",
        "host_token": "VARCHAR(64)",
        "goal_notified": "BOOLEAN",
        "sponsor_anonymous": "BOOLEAN NOT NULL DEFAULT false" if db.engine.dialect.name == "postgresql" else "BOOLEAN DEFAULT 0",
        "campaign_type": "VARCHAR(20) DEFAULT 'office'",
        "neighborhood": "VARCHAR(120)",
        "partner_name": "VARCHAR(160)",
        "serve_date": "VARCHAR(10)",
        "deadline_on": "VARCHAR(10)",
        "match_line": "VARCHAR(240)",
        "goal_amount": "FLOAT",
        "meal_price": "FLOAT",
        "bonus_meals": "INTEGER DEFAULT 0",
        "story_title": "VARCHAR(160)",
        "story": "TEXT",
    }
    changed = False
    for name, column_type in additions.items():
        if name in columns:
            continue
        db.session.execute(db.text(f"ALTER TABLE campaign_page ADD COLUMN {name} {column_type}"))
        changed = True
    if changed:
        db.session.commit()


def weekday_dates(weekday):
    """Every matching weekday from Dec 1 through Dec 19, 2026."""
    target = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}.get(weekday)
    if target is None:
        return []
    cursor = date(2026, 12, 1)
    last = date(2026, 12, 19)
    found = []
    while cursor <= last:
        if cursor.weekday() == target:
            found.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return found


def _host_map():
    hosts = session.get("campaign_hosts")
    return hosts if isinstance(hosts, dict) else {}


def _remember_host(page):
    hosts = _host_map()
    hosts[page.slug] = page.host_token
    session["campaign_hosts"] = hosts
    session.modified = True


def _is_host(page):
    token = _host_map().get(page.slug)
    return bool(page.host_token and token and token == page.host_token)


def _green_truck():
    truck = FoodTruck.query.filter_by(name="Green Truck").first()
    if truck:
        return truck
    truck = FoodTruck(
        name="Green Truck",
        description="Classic menu. Combo is an entree, a side, and a drink.",
        sales_goal=float(minimum_amount()),
        status="approved",
        registration_fee_charged=True,
        approved_at=datetime.utcnow(),
    )
    truck.set_menu_items([{
        "name": "Combo",
        "price": combo_price(),
        "description": combo_description(),
    }])
    db.session.add(truck)
    db.session.flush()
    return truck


def _sponsor_organizer(page, name, email=None):
    email = (email or page.contact_email or f"sponsor-{page.slug}@example.com").strip()[:120]
    organizer = Organizer.query.filter_by(email=email).first()
    if organizer:
        if name:
            organizer.name = name[:100]
        return organizer
    organizer = Organizer(
        email=email,
        name=(name or page.company_name)[:100],
        password_hash=generate_password_hash(secrets.token_urlsafe(24)),
    )
    db.session.add(organizer)
    db.session.flush()
    return organizer


def _is_community(page):
    return (page.campaign_type or "") == "community"


def _disclosure(page):
    sentence = (
        "Green Truck is a business. It is paid to cook and serve these meals. "
        "A purchase here is not tax-deductible"
    )
    partner = (page.partner_name or "").strip()
    if partner:
        return sentence + f" unless it is made through {partner}."
    return sentence + "."


def _community_when(page):
    if page.serve_date:
        try:
            return datetime.strptime(page.serve_date, "%Y-%m-%d").strftime("%b %-d, %Y")
        except ValueError:
            pass
    return "Date set once funded"


def _meal_share(page, url, quantity=None):
    place = (page.neighborhood or "Los Angeles").strip()
    if quantity:
        count = int(quantity)
        word = "meal" if count == 1 else "meals"
        return f"I just bought {count} {word} for {place}. {url}"
    goal = page.goal_amount or minimum_amount()
    if goal == int(goal):
        goal = int(goal)
    price = _meal_price(page)
    price_label = f"{int(price)}" if price == int(price) else f"{price:.2f}"
    return (
        f"Buy a meal for someone in {place}. ${price_label} a meal plus a service fee. "
        f"Nobody is charged unless we reach ${goal:,}. {url}"
    )


def _ensure_community_event(page):
    """Open a community drive for pledges. Office campaigns are unchanged."""
    if page.event_id and page.event:
        return page.event
    goal = float(page.goal_amount or minimum_amount())
    organizer = _sponsor_organizer(
        page,
        page.contact_name or "Green Truck",
        page.contact_email or f"meals-{page.slug}@example.com",
    )
    truck = _green_truck()
    when = datetime(2026, 12, 31, 11, 0)
    if page.serve_date:
        try:
            when = datetime.strptime(page.serve_date, "%Y-%m-%d").replace(hour=11)
        except ValueError:
            pass
    place = (page.neighborhood or page.partner_name or "Los Angeles")[:200]
    event = Event(
        name=(page.company_name or "Feed LA")[:200],
        description=combo_label(),
        date=when,
        location=place,
        organizer_id=organizer.id,
        food_truck_id=truck.id,
        markup_percentage=0,
        pledge_goal=goal,
        status="pending",
        organizer_fee_charged=True,
    )
    event.set_selected_menu_items([{
        "name": "Meal",
        "price": combo_price(),
        "original_price": combo_price(),
        "marked_up_price": combo_price(),
        "description": combo_description(),
    }])
    db.session.add(event)
    db.session.flush()
    page.event_id = event.id
    page.campaign_type = "community"
    return event


def _status_label(page):
    event = page.event
    if not event:
        return ""
    if event.status == "cancelled":
        return "cancelled"
    if page.booked_date and event.organizer_entree_claimed:
        return "booked"
    if page.booked_date:
        return "date picked"
    if event.is_goal_met():
        return "goal met"
    return "started"


def _pacific_end(iso_day):
    """23:59:59 America/Los_Angeles on that calendar day, as naive UTC."""
    from zoneinfo import ZoneInfo
    day = datetime.strptime(iso_day, "%Y-%m-%d")
    local = day.replace(hour=23, minute=59, second=59, tzinfo=ZoneInfo("America/Los_Angeles"))
    return local.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def campaign_closes_at(event, deadline_on=None, limit_to_hold=True):
    """When this campaign must be captured or released.

    Office campaigns use a card hold, so they close two hours before the
    hold expires (about seven days). Community campaigns save the card and
    can stay open until the named deadline, end of that day Pacific.
    """
    started = event.created_at or datetime.utcnow()
    configured = started + timedelta(days=campaign_days())
    if deadline_on:
        try:
            configured = _pacific_end(deadline_on)
        except ValueError:
            pass
    if not limit_to_hold:
        return configured
    hold_limit = started + timedelta(days=7) - timedelta(hours=2)
    return min(configured, hold_limit)


def _countdown_label(closes_at):
    remaining = closes_at - datetime.utcnow()
    seconds = remaining.total_seconds()
    if seconds <= 0:
        return "Closed"
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    minutes = int((seconds % 3600) // 60)
    if days:
        return f"{days}d {hours}h {minutes}m left"
    return f"{hours}h {minutes}m left"


def _release_community_pledges(page, event):
    """Missed goal: nobody is charged, and every saved card is removed from Stripe."""
    deadline = _deadline_label(page)
    by = f" by {deadline}" if deadline else ""
    for pledge in Pledge.query.filter_by(event_id=event.id, status="pending").all():
        meta = _pledge_meta(pledge)
        if pledge.stripe_token and pledge.stripe_token != "simulated":
            forget_card(meta.get("stripe_customer") or "", pledge.stripe_token)
        pledge.status = "cancelled"
        db.session.commit()
        subject = f"{page.company_name} did not reach its goal"
        body = (
            f"{page.company_name} did not reach its goal{by}.\n\n"
            "Your card was not charged, and the saved card has been removed.\n"
        )
        sent = False
        if pledge.email and not app.config.get("MAIL_SUPPRESS_SEND"):
            sent = bool(send_email(pledge.email, subject, body))
        _log_campaign_email(pledge.email, subject, body, sent)
        db.session.commit()


def _cancel_for_deadline(page, event):
    if _is_community(page):
        _release_community_pledges(page, event)
    else:
        release_and_notify_pledgers(event)
    event.status = "cancelled"
    recipient = (page.contact_email or (event.organizer.email if event.organizer else ""))[:120]
    if _is_community(page):
        subject = f"{page.company_name} did not reach its goal"
        body = (
            f"{page.company_name} did not reach its goal. "
            "No one was charged. Saved cards were removed."
        )
    else:
        subject = f"{page.company_name} truck day ended"
        body = (
            f"{page.company_name} did not reach ${minimum_amount():,} in {campaign_days()} days. "
            "Card holds were released. No one was charged."
        )
    sent = False
    if recipient and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(recipient, subject, body))
    else:
        logging.info("Deadline email logged, not sent, for %s", page.slug)
    if event.organizer and event.organizer.email and event.organizer.email != recipient:
        send_email(
            event.organizer.email,
            f"Event Cancelled: {event.name}",
            f"Your event '{event.name}' has been cancelled.\n\nPending card holds were released. No one was charged.",
        )
    _log_campaign_email(recipient, subject, body, sent)
    db.session.commit()
    logging.info("Campaign %s cancelled at the deadline", page.slug)


def sweep_campaign_deadlines(only_page=None):
    """Capture a met goal, or cancel and release holds once the window closes.

    Render's free plan sleeps, so this also runs on campaign and admin views.
    A cron hit to /campaigns/sweep is what covers a week when nobody visits.
    """
    query = CampaignPage.query.filter(CampaignPage.event_id.isnot(None))
    if only_page is not None:
        query = query.filter(CampaignPage.id == only_page.id)
    closed = 0
    now = datetime.utcnow()
    for page in query.all():
        event = page.event
        if not event:
            continue
        if event.status == "funded" and _is_community(page):
            # Goal already met. Charge what earlier batches left over.
            _charge_community_batch(page, event)
            continue
        if event.status != "pending":
            continue
        if event.is_goal_met():
            _capture_pending(page, event)
            continue
        community = _is_community(page)
        if now >= campaign_closes_at(
            event,
            page.deadline_on if community else None,
            limit_to_hold=not community,
        ):
            _cancel_for_deadline(page, event)
            closed += 1
    return closed


def _office_dates(page):
    chosen = page.get_available_dates()
    if chosen:
        return chosen
    return weekday_dates(page.preferred_weekday)


def office_city(address):
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    if len(parts) < 2:
        return ""
    city = parts[1]
    if len(city) <= 2 and city.isalpha():
        return ""
    return city


def _pledge_meta(pledge):
    items = pledge.get_selected_menu_items()
    return items[0] if items else {}


def _public_name(full):
    parts = [part for part in (full or "").split() if part]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return f"{parts[0]} {parts[-1][:1].upper()}."


def _event_pledges(event_id):
    if not event_id:
        return []
    return Pledge.query.filter_by(event_id=event_id).order_by(Pledge.created_at.desc()).all()


def _find_by_code(event_id, code):
    if not code:
        return None
    for pledge in _event_pledges(event_id):
        if _pledge_meta(pledge).get("referral_code") == code and pledge.status != "cancelled":
            return pledge
    return None


def _referred_meals(event_id, code):
    total = 0
    price = combo_price() or 1
    for pledge in _event_pledges(event_id):
        meta = _pledge_meta(pledge)
        if meta.get("referred_by") != code or pledge.status == "cancelled":
            continue
        qty = meta.get("quantity")
        total += int(qty) if isinstance(qty, int) else int(round((pledge.amount or 0) / price))
    return total


def _qr_markup(text):
    import segno
    from markupsafe import Markup
    buffer = io.BytesIO()
    segno.make(text, error="m").save(buffer, kind="svg", xmldecl=False, nl=False, scale=3, border=1, dark="#111111")
    return Markup(buffer.getvalue().decode())


def _public_host(page):
    """Name the public page may use. Anonymous sponsors stay unnamed."""
    if page.sponsor_anonymous:
        return "A coworker"
    name = (page.contact_name or "").strip()
    return name or "A coworker"


def _host_line(page):
    office = page.company_name
    if page.sponsor_anonymous or not (page.contact_name or "").strip():
        return f"A coworker is bringing Green Truck to {office}."
    return f"{_public_host(page)} is bringing Green Truck to {office}."


def _sponsor_paste(page, url):
    goal = f"${minimum_amount():,}"
    days = campaign_days()
    price = combo_price()
    if page.sponsor_anonymous:
        return (
            f"We're bringing Green Truck to the office for the holidays. "
            f"${price} combo — entree, side, and drink. "
            f"Nobody is charged unless we hit {goal} in {days} days. {url}"
        )
    return (
        f"I'm bringing Green Truck to the office for the holidays. "
        f"${price} combo — entree, side, and drink. "
        f"Nobody is charged unless we hit {goal} in {days} days. "
        f"Then I pick the date, and my meal is on us. {url}"
    )


def _share_pack(url, company, remaining, when, lead="", percent_label=""):
    progress = f"{percent_label}. " if percent_label else ""
    text = (
        f"{lead} {progress}We're {remaining} combos from a Green Truck day at {company} on {when}. "
        f"${combo_price()} entree+side+drink, only charged if we hit the goal: {url}"
    ).strip()
    return {
        "url": url,
        "text": text,
        "mailto": "mailto:?subject=" + quote(f"Green Truck at {company}") + "&body=" + quote(text),
        "sms": "sms:?&body=" + quote(text),
        "qr": _qr_markup(url),
    }


def _when_label(page, event):
    weekday = _WEEKDAY_NAME.get(page.preferred_weekday or "", "")
    if page.booked_date and event and getattr(event, "date", None):
        return event.date.strftime("%a, %b %-d, %Y · %-I:%M %p")
    if weekday:
        return f"{weekday} · date set when the goal is met"
    return "Date set when the goal is met"


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _valid_email(value):
    text = (value or "").strip()
    return bool(text) and len(text) <= 120 and _EMAIL_RE.match(text)


def _progress_percent(raised, goal, goal_met):
    """Whole-number progress. Floor it, and never say 100% before the goal is met."""
    if goal_met:
        return 100, "100%"
    if not goal or raised <= 0:
        return 0, "0%"
    whole = math.floor((float(raised) / float(goal)) * 100)
    if whole < 1:
        return 0, "<1%"
    return min(whole, 99), f"{min(whole, 99)}%"


def _milestone(percent):
    if percent >= 100:
        return "The office made it."
    if percent >= 75:
        return "Almost there."
    if percent >= 50:
        return "Halfway there."
    if percent >= 25:
        return "A quarter of the way."
    return ""


def _urgent_label(closes_at, gap, unit="combos", stake="nobody eats"):
    seconds = max(0, (closes_at - datetime.utcnow()).total_seconds())
    total_minutes = int(seconds // 60)
    return f"Ends in {total_minutes // 60:02d}:{total_minutes % 60:02d}. {gap} {unit} to go or {stake}."


def _meal_price(page):
    if _is_community(page) and page.meal_price:
        return float(page.meal_price)
    return float(combo_price())


def _meal_unit_cents(page):
    return int(round(_meal_price(page) * 100))


def _meal_charge(page, quantity):
    subtotal = _meal_unit_cents(page) * int(quantity)
    fee = int(round(subtotal * campaign_fee_rate()))
    return subtotal, fee, subtotal + fee


def _deadline_label(page):
    if not page.deadline_on:
        return ""
    try:
        return datetime.strptime(page.deadline_on, "%Y-%m-%d").strftime("%b %-d")
    except ValueError:
        return page.deadline_on


def _story_paragraphs(text):
    return [" ".join(part.split()) for part in re.split(r"\n\s*\n", text or "") if part.strip()]


def _money(value):
    value = float(value)
    return f"${int(value):,}" if value == int(value) else f"${value:,.2f}"


def _community_about(page, needed):
    """What the drive is, when and where, and exactly how the money works."""
    place = (page.neighborhood or "Los Angeles").strip()
    price = _meal_price(page)
    rate = campaign_fee_rate()
    rate_label = f"{rate * 100:.1f}".rstrip("0").rstrip(".")
    per_meal = (_meal_unit_cents(page) + int(round(_meal_unit_cents(page) * rate))) / 100.0
    bonus = int(page.bonus_meals or 0)
    deadline = _deadline_label(page)
    served = page.serve_date and _community_when(page) != "Date set once funded"
    when = _community_when(page)
    title = (page.story_title or "").strip()
    if not title:
        if served:
            title = f"Hot meals on {datetime.strptime(page.serve_date, '%Y-%m-%d').strftime('%B %-d')}."
        else:
            title = "Hot meals, cooked on the truck."
    paragraphs = _story_paragraphs(page.story)
    if not paragraphs:
        on = f", on {when}" if served else ""
        paragraphs = [
            f"Green Truck is cooking {needed} meals and handing them out in {place}{on}. "
            "Anyone can buy a meal for someone who needs one. "
            "At the truck, each person picks their own meal from the Green Truck menu."
        ]
        if bonus:
            paragraphs.append(
                f"If the drive reaches its goal, Green Truck adds {bonus} more meals on us, "
                f"for {needed + bonus} in all."
            )
    meals_fact = f"{needed} meals at {_money(price)} each"
    if bonus:
        meals_fact += f", plus {bonus} from Green Truck if funded"
    facts = [("Meals", meals_fact)]
    facts.append(("Menu", "Each person picks their meal from the Green Truck menu"))
    facts.append(("Served", f"{when} · {place}" if served else f"{place} · date set once funded"))
    if deadline:
        facts.append(("Goal deadline", f"{deadline}, 11:59 pm Pacific"))
    facts.append(("Cost", f"{_money(price)} a meal + {rate_label}% service fee = ${per_meal:.2f}"))
    by = f" by {deadline}" if deadline else ""
    serve_step = (
        f"On {when}, Green Truck serves the meals in {place}. Each person picks what they want from the menu."
        if served else f"Green Truck serves the meals in {place} on a date posted here. Each person picks what they want from the menu."
    )
    steps = [
        "Pick how many meals to buy.",
        "Enter your card. It is saved, not charged.",
        f"If we reach {needed} meals{by}, every saved card is charged once. "
        "If we don't, nobody is charged and saved cards are removed.",
        serve_step,
    ]
    return {"title": title, "paragraphs": paragraphs, "facts": facts, "steps": steps}


def office_snapshot(page):
    event = page.event
    price = _meal_price(page) if _is_community(page) else combo_price()
    if price == int(price):
        price = int(price)
    raised = float(event.current_pledges or 0) if event else 0.0
    meals = int(round(raised / price)) if price else 0
    goal_amount = float(event.pledge_goal) if event and event.pledge_goal else float(minimum_amount())
    if goal_amount == int(goal_amount):
        goal_amount = int(goal_amount)
    needed = max(1, math.ceil(goal_amount / price)) if price else combos_needed()
    gap = max(0, needed - meals)
    pledges = _event_pledges(page.event_id)
    team_meals = 0
    wall = []
    for pledge in pledges:
        if pledge.status == "cancelled":
            continue
        meta = _pledge_meta(pledge)
        qty = meta.get("quantity")
        count = int(qty) if isinstance(qty, int) else int(round((pledge.amount or 0) / (price or 1)))
        if meta.get("team"):
            team_meals += count
        label = _public_name(meta.get("supporter") or "")
        if label and len(wall) < 5:
            wall.append({"name": label, "count": count, "team": bool(meta.get("team"))})
    weekday = _WEEKDAY_NAME.get(page.preferred_weekday or "", "")
    community = _is_community(page)
    when = _community_when(page) if community else _when_label(page, event)
    share_url = url_for("campaign_page", slug=page.slug, _external=True)
    if event:
        percent, percent_label = _progress_percent(
            raised, event.get_total_goal_amount(), event.is_goal_met()
        )
    else:
        percent, percent_label = 0, "0%"
    if community:
        share_text = _meal_share(page, share_url)
        share = _share_pack(share_url, page.company_name, gap, when, "", "")
        share["text"] = share_text
        share["mailto"] = "mailto:?subject=" + quote(f"Meals for {page.neighborhood or 'Los Angeles'}") + "&body=" + quote(share_text)
        share["sms"] = "sms:?&body=" + quote(share_text)
    else:
        share = _share_pack(share_url, page.company_name, gap, when, _host_line(page), percent_label)
    closes = None
    urgent = False
    countdown = ""
    if event and event.created_at and event.status == "pending" and not event.is_goal_met():
        closes = campaign_closes_at(
            event,
            page.deadline_on if community else None,
            limit_to_hold=not community,
        )
        urgent = (closes - datetime.utcnow()).total_seconds() <= 48 * 3600
        if community:
            countdown = _urgent_label(closes, gap, "meals", "nobody is served") if urgent else _countdown_label(closes)
        else:
            countdown = _urgent_label(closes, gap) if urgent else _countdown_label(closes)
    return {
        "started": event is not None,
        "host": _is_host(page),
        "raised": raised,
        "to_go": max(0, goal_amount - raised),
        "meals": meals,
        "goal": goal_amount,
        "needed": needed,
        "gap": gap,
        "team_meals": team_meals,
        "wall": wall,
        "percent": percent,
        "percent_label": percent_label,
        "milestone": _milestone(percent),
        "goal_met": bool(event and event.is_goal_met()),
        "booked": bool(page.booked_date and event and event.organizer_entree_claimed),
        "booked_label": format_date(page.booked_date) if page.booked_date else "",
        "when": when,
        "city": (page.neighborhood or "").strip() if community else office_city(page.office_address),
        "community": community,
        "partner_name": (page.partner_name or "").strip(),
        "match_line": (page.match_line or "").strip(),
        "disclosure": _disclosure(page) if community else "",
        "unit": "meals" if community else "combos",
        "meal_price": price if community else combo_price(),
        "bonus_meals": int(page.bonus_meals or 0) if community else 0,
        "bonus_line": (
            f"If we reach our goal, Green Truck will donate an additional {int(page.bonus_meals)} meals."
            if community and page.bonus_meals else ""
        ),
        "meals_total": meals + int(page.bonus_meals or 0) if community and event and event.is_goal_met() else meals,
        "deadline_label": _deadline_label(page) if community else "",
        "charge_note": (
            f"only charged if we reach {needed} meals by {_deadline_label(page)}"
            if community and _deadline_label(page) else
            ("only charged if funded" if community else "only charged if goal met")
        ),
        "dates": [(item, format_date(item)) for item in _office_dates(page)],
        "status": _status_label(page),
        "share_url": share["url"],
        "share_text": share["text"],
        "mailto": share["mailto"],
        "sms": share["sms"],
        "qr": share["qr"],
        "weekday_label": weekday,
        "free_meal": bool(event and event.organizer_entree_claimed),
        "cancelled": bool(event and event.status == "cancelled"),
        "closes_at": closes.strftime("%Y-%m-%dT%H:%M:%SZ") if closes else "",
        "countdown": countdown,
        "urgent": urgent,
        "close_gap": bool(event and _is_host(page) and percent >= 75 and not event.is_goal_met() and gap > 0),
        "host_line": (
            f"Green Truck is cooking meals for {page.neighborhood or 'Los Angeles'}."
            if community and event else (_host_line(page) if event else "")
        ),
        "paste": (_meal_share(page, share_url) if community else _sponsor_paste(page, share_url)) if event else "",
        "days": campaign_days(),
        "anonymous": bool(page.sponsor_anonymous),
        "ticket_host": "Your office's host" if page.sponsor_anonymous else _public_host(page),
        "about": _community_about(page, needed) if community else None,
        "payments_locked": _payments_locked(page),
        "max_quantity": _max_meals() if community else 200,
    }


def _log_campaign_email(recipient, subject, body, sent):
    db.session.add(EmailLog(
        recipient=(recipient or "unconfigured")[:120],
        subject=subject[:200],
        body=body,
        status="sent" if sent else "logged",
        sent_at=datetime.utcnow() if sent else None,
    ))


def _notify_goal(page, event):
    if page.goal_notified:
        return
    recipient = (page.contact_email or (event.organizer.email if event.organizer else ""))[:120]
    if _is_community(page):
        subject = f"{page.company_name} reached its meal goal"
        body = (
            f"{page.company_name} reached ${float(event.pledge_goal):,.0f}. "
            f"Green Truck will cook and serve the meals. {_community_when(page)}.\n"
            f"{url_for('campaign_page', slug=page.slug, _external=True)}"
        )
    else:
        subject = f"{page.company_name} reached the Green Truck goal"
        body = (
            f"{page.company_name} reached ${minimum_amount():,}. "
            f"Pick one {office_snapshot(page)['weekday_label'] or 'day'} in December.\n"
            f"{url_for('campaign_page', slug=page.slug, _external=True)}"
        )
    sent = False
    if recipient and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(recipient, subject, body))
    else:
        logging.info("Goal email logged, not sent, for %s to %s", page.slug, recipient or "nobody")
    _log_campaign_email(recipient, subject, body, sent)
    page.goal_notified = True


def _meal_count(pledge):
    meta = _pledge_meta(pledge)
    qty = meta.get("quantity")
    if isinstance(qty, int):
        return qty
    price = combo_price() or 1
    return max(1, int(round((pledge.amount or 0) / price)))


def _ticket_body(page, event, pledge, total):
    subtotal = pledge.amount or 0
    fee = pledge.processing_fee or 0
    rate_label = f"{campaign_fee_rate() * 100:.1f}".rstrip("0").rstrip(".")
    if _is_community(page):
        count = _meal_count(pledge)
        word = "meal" if count == 1 else "meals"
        place = page.neighborhood or "Los Angeles"
        return (
            f"You funded {count} {word} for {place}.\n\n"
            f"Meals: ${subtotal:.2f}\n"
            f"Service fee ({rate_label}%): ${fee:.2f}\nTotal charged: ${total:.2f}\n\n"
            f"{_disclosure(page)}\n\n"
            f"{page.company_name}\n{event.location}\n{_community_when(page)}\n"
        )
    host_label = "Your office's host" if page.sponsor_anonymous else (page.contact_name or "Your office's host")
    return (
        f"Thank you for your pledge! Your payment has been processed.\n\n"
        f"PAYMENT BREAKDOWN:\nCombos: ${subtotal:.2f}\n"
        f"Service fee ({rate_label}%): ${fee:.2f}\nTotal Charged: ${total:.2f}\n\n"
        f"Host: {host_label}\n\n"
        f"E-TICKET CODE: {pledge.ticket_code}\n\nEvent: {event.name}\nDate: {event.date}\n"
        f"Location: {event.location}\n\nShow this code at the food truck to redeem your meal."
    )


def _send_meal_hold(page, event, pledge):
    """Receipt for a community meal that is authorized, not captured yet."""
    count = _meal_count(pledge)
    word = "meal" if count == 1 else "meals"
    place = page.neighborhood or "Los Angeles"
    subtotal = pledge.amount or 0
    fee = pledge.processing_fee or 0
    total = subtotal + fee
    rate_label = f"{campaign_fee_rate() * 100:.1f}".rstrip("0").rstrip(".")
    deadline = _deadline_label(page)
    by = f" by {deadline}" if deadline else ""
    subject = f"You reserved {count} {word} for {place}"
    body = (
        f"You reserved {count} {word} for {place}.\n\n"
        f"Meals: ${subtotal:.2f}\n"
        f"Service fee ({rate_label}%): ${fee:.2f}\n"
        f"Total if the goal is met: ${total:.2f}\n\n"
        "Your card was saved, not charged. "
        f"It is charged ${total:.2f} only if the campaign reaches its goal{by}. "
        "If it does not, your saved card is removed and nobody is charged.\n\n"
        f"{_disclosure(page)}\n"
    )
    sent = False
    if pledge.email and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(pledge.email, subject, body))
    else:
        logging.info("Meal hold email logged, not sent, for pledge %s", pledge.id)
    _log_campaign_email(pledge.email, subject, body, sent)
    db.session.commit()
    return sent


def _send_ticket(page, event, pledge, total):
    if _is_community(page):
        subject = f"Receipt: meals for {page.neighborhood or 'Los Angeles'}"
    else:
        subject = f"Your E-Ticket for {event.name}"
    body = _ticket_body(page, event, pledge, total)
    sent = False
    if pledge.email and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(pledge.email, subject, body))
    else:
        logging.info("E-ticket logged, not sent, for pledge %s", pledge.id)
    _log_campaign_email(pledge.email, subject, body, sent)
    pledge.ticket_sent = sent
    return sent


def _pay_token(pledge):
    """Private token for the pay link and thank-you view. Never the public referral code."""
    items = pledge.get_selected_menu_items()
    meta = items[0] if items else {}
    token = meta.get("pay_token") or ""
    if not token:
        token = secrets.token_urlsafe(16)
        meta["pay_token"] = token
        pledge.set_selected_menu_items([meta] + items[1:])
    return token


def _find_by_pay_token(event_id, token):
    if not token or not event_id:
        return None
    for pledge in _event_pledges(event_id):
        stored = _pledge_meta(pledge).get("pay_token") or ""
        if stored and hmac.compare_digest(stored, token) and pledge.status != "cancelled":
            return pledge
    return None


def _send_pay_link(page, pledge):
    token = _pay_token(pledge)
    db.session.commit()
    url = url_for("campaign_meal_pay", slug=page.slug, code=token, _external=True)
    count = _meal_count(pledge)
    word = "meal" if count == 1 else "meals"
    total = (pledge.amount or 0) + (pledge.processing_fee or 0)
    subject = f"Finish paying for your {word}"
    body = (
        f"{page.company_name} reached its goal, but your card could not be charged "
        f"${total:.2f} for {count} {word}. Your bank may need one more step, "
        "or the card may need to be replaced.\n\n"
        f"Pay here: {url}\n\n"
        f"{_disclosure(page)}\n"
    )
    sent = False
    if pledge.email and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(pledge.email, subject, body))
    else:
        logging.info("Pay link logged, not sent, for pledge %s", pledge.id)
    _log_campaign_email(pledge.email, subject, body, sent)
    db.session.commit()


def _pledge_total_cents(pledge):
    """What the donor agreed to at pledge time. Never recomputed from current prices."""
    return int(round(((pledge.amount or 0) + (pledge.processing_fee or 0)) * 100))


def _charge_metadata(page, event, pledge):
    return {
        "kind": "community_meal",
        "pledge_id": str(pledge.id),
        "campaign_slug": page.slug,
        "event_id": str(event.id),
        "quantity": str(_meal_count(pledge)),
        "subtotal": f"{pledge.amount or 0:.2f}",
        "fee": f"{pledge.processing_fee or 0:.2f}",
    }


def _mark_charged(page, event, pledge, amount_cents=None):
    """Record a successful charge, commit, then send the receipt. Safe to call twice."""
    if pledge.status == "charged":
        return
    pledge.status = "charged"
    pledge.charged_at = datetime.utcnow()
    db.session.commit()
    total = (amount_cents if amount_cents else _pledge_total_cents(pledge)) / 100.0
    try:
        _send_ticket(page, event, pledge, total)
    except Exception:
        logging.exception("Receipt failed for pledge %s", pledge.id)
    db.session.commit()


def _claim_for_charge(pledge_id):
    """Move one pledge to "charging". Only one request or worker can win it.

    A pledge stuck in "charging" past STALE_CHARGING can be claimed again;
    the Stripe idempotency key makes that retry return the first charge.
    """
    now = datetime.utcnow()
    result = db.session.execute(
        update(Pledge)
        .where(
            Pledge.id == pledge_id,
            or_(
                Pledge.status == "pending",
                and_(Pledge.status == "charging", Pledge.charged_at < now - STALE_CHARGING),
            ),
        )
        .values(status="charging", charged_at=now)
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    return result.rowcount == 1


def _card_error_intent_id(exc):
    error = getattr(exc, "error", None)
    intent = getattr(error, "payment_intent", None) if error is not None else None
    if isinstance(intent, dict):
        return intent.get("id")
    return getattr(intent, "id", None)


def _charge_community_pledge(page, event, pledge):
    """Charge one claimed pledge. Caller has already set it to "charging".

    Outcomes: "charged"; "payment_due" (declined or bank step, pay link sent
    once); or still "charging" when Stripe could not be reached, retried later.
    """
    import stripe
    if pledge.stripe_token == "simulated" or (pledge.stripe_payment_intent_id or "").startswith("sim_"):
        logging.info("Simulated community charge for pledge %s", pledge.id)
        _mark_charged(page, event, pledge)
        return
    meta = _pledge_meta(pledge)
    count = _meal_count(pledge)
    card_error = getattr(stripe, "CardError", None) or stripe.error.CardError
    try:
        existing = pledge.stripe_payment_intent_id or ""
        if existing.startswith("pi_"):
            intent = stripe.PaymentIntent.retrieve(existing)
        else:
            intent = charge_off_session(
                meta.get("stripe_customer") or "",
                pledge.stripe_token or "",
                _pledge_total_cents(pledge),
                f"Green Truck meals x{count} - {page.company_name}",
                metadata=_charge_metadata(page, event, pledge),
                receipt_email=pledge.email,
                idempotency_key=f"ftf-pledge-{pledge.id}-charge",
            )
    except card_error as exc:
        intent_id = _card_error_intent_id(exc)
        if intent_id:
            pledge.stripe_payment_intent_id = intent_id
        pledge.status = "payment_due"
        db.session.commit()
        logging.warning("Charge declined for pledge %s: %s", pledge.id, getattr(exc, "code", exc))
        _send_pay_link(page, pledge)
        return
    except Exception:
        # Unknown outcome (timeout, outage). Leave it "charging"; a later sweep
        # retries with the same idempotency key and gets the same PaymentIntent.
        db.session.rollback()
        logging.exception("Off-session charge did not complete for pledge %s", pledge.id)
        return
    pledge.stripe_payment_intent_id = intent.id
    db.session.commit()
    logging.info("Community charge %s status %s", intent.id, intent.status)
    if intent.status == "succeeded":
        _mark_charged(page, event, pledge, getattr(intent, "amount", None))
        return
    if intent.status in {"requires_action", "requires_payment_method", "requires_confirmation"}:
        pledge.status = "payment_due"
        db.session.commit()
        _send_pay_link(page, pledge)
    # "processing": stays "charging". The webhook or a later sweep finishes it.


def _charge_community_batch(page, event, limit=None):
    """Charge up to `limit` pledges, committing after each one. Returns how many are left."""
    limit = limit or _charge_batch_size()
    cutoff = datetime.utcnow() - STALE_CHARGING
    due = or_(
        Pledge.status == "pending",
        and_(Pledge.status == "charging", Pledge.charged_at < cutoff),
    )
    batch = (
        Pledge.query.filter(Pledge.event_id == event.id, due)
        .order_by(Pledge.id)
        .limit(limit)
        .all()
    )
    for pledge in batch:
        if not _claim_for_charge(pledge.id):
            continue
        db.session.refresh(pledge)
        _charge_community_pledge(page, event, pledge)
    return Pledge.query.filter(Pledge.event_id == event.id, due).count()


def _capture_pending(page, event):
    """Capture authorized pledges once the office has reached the goal."""
    if _is_community(page):
        # Mark funded and notify first, so a cut-off request never reopens the drive.
        if event.status == "pending":
            event.status = "funded"
        _notify_goal(page, event)
        db.session.commit()
        _charge_community_batch(page, event)
        return
    pending = Pledge.query.filter_by(event_id=event.id, status="pending").all()
    for pledge in pending:
        intent_id = pledge.stripe_payment_intent_id or ""
        if intent_id.startswith("sim_") or pledge.stripe_token == "simulated":
            pledge.status = "charged"
            pledge.charged_at = datetime.utcnow()
            pledge.ticket_code = pledge.ticket_code or generate_ticket_code()
            logging.info("Simulated capture for pledge %s on event %s", pledge.id, event.id)
            _send_ticket(page, event, pledge, (pledge.amount or 0) + (pledge.processing_fee or 0))
            continue
        result = charge_stripe_payment(intent_id, pledge.amount, f"Food Truck Event: {event.name}")
        if not result.get("success"):
            logging.error("Capture failed for pledge %s: %s", pledge.id, result.get("error"))
            continue
        pledge.status = "charged"
        pledge.charged_at = datetime.utcnow()
        pledge.ticket_code = pledge.ticket_code or generate_ticket_code()
        total = result.get("total_charged") or ((pledge.amount or 0) + (pledge.processing_fee or 0))
        logging.info("Captured %s for %s total %s", intent_id, page.slug, total)
        _send_ticket(page, event, pledge, total)
    if event.status == "pending":
        event.status = "funded"
    _notify_goal(page, event)
    db.session.commit()


def _settle(page, event, pledge):
    event.update_pledge_total()
    if event.is_goal_met():
        _capture_pending(page, event)
        return
    try:
        gift = pledge.is_gift
        if gift and not pledge.recipient_email:
            pledge.is_gift = False
        if _is_community(page):
            _send_meal_hold(page, event, pledge)
        else:
            send_conditional_pledge_confirmation(pledge, event)
        pledge.is_gift = gift
    except Exception:
        logging.exception("Conditional pledge email failed for pledge %s", pledge.id)


def _thanks_view(page):
    code = (request.args.get("thanks") or "").strip()
    if not code or not page.event_id:
        return None
    pledge = _find_by_pay_token(page.event_id, code)
    if not pledge:
        return None
    meta = _pledge_meta(pledge)
    referral = meta.get("referral_code") or ""
    url = url_for("campaign_page", slug=page.slug, r=referral, _external=True)
    when = _when_label(page, page.event)
    gap = max(0, combos_needed() - int(round((page.event.current_pledges or 0) / (combo_price() or 1))))
    _, percent_label = _progress_percent(
        page.event.current_pledges or 0,
        page.event.get_total_goal_amount(),
        page.event.is_goal_met(),
    )
    pack = _share_pack(url, page.company_name, gap, when, percent_label=percent_label)
    quantity = int(meta.get("quantity") or 1)
    if _is_community(page):
        pack["text"] = _meal_share(page, url, quantity)
        pack["mailto"] = "mailto:?subject=" + quote(f"Meals for {page.neighborhood or 'Los Angeles'}") + "&body=" + quote(pack["text"])
        pack["sms"] = "sms:?&body=" + quote(pack["text"])
    return {
        "url": pack["url"],
        "text": pack["text"],
        "mailto": pack["mailto"],
        "sms": pack["sms"],
        "qr": pack["qr"],
        "brought": _referred_meals(page.event_id, referral),
        "ticket": pledge.ticket_code or "",
        "gift": bool(pledge.is_gift),
        "recipient": pledge.recipient_name or "",
        "quantity": quantity,
    }


def _render_campaign(page, form=None, errors=None, open_sheet=None):
    office = office_snapshot(page)
    if open_sheet is None:
        open_sheet = bool(office["started"] or errors)
    return render_template(
        "campaigns/page.html",
        page=page,
        photos=photo_library(),
        possessive_name=possessive(page.company_name),
        classic_menu=CLASSIC_MENU,
        entrees=ENTREES,
        minimum_label=minimum_label(),
        combo_label=combo_label(),
        combo_price=combo_price(),
        unit_cents=_meal_unit_cents(page) if _is_community(page) else combo_unit_cents(),
        fee_rate=campaign_fee_rate(),
        weekdays=WEEKDAYS,
        office=office,
        form=form or {},
        errors=errors or [],
        open_sheet=open_sheet,
        stripe_key=app.config.get("STRIPE_PUBLISHABLE_KEY") or "",
        payments_mode=app.config.get("PAYMENTS_MODE"),
        thanks=_thanks_view(page),
        open_pledge=request.endpoint == "campaign_pledge" and bool(errors),
        just_started=request.args.get("started") == "1",
    )


@app.route("/c/<slug>")
def campaign_page(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page:
        abort(404)
    token = (request.args.get("host") or "").strip()
    ref = (request.args.get("r") or "").strip()
    if token and page.host_token and token == page.host_token:
        _remember_host(page)
    if ref:
        refs = session.get("campaign_refs") or {}
        if not isinstance(refs, dict):
            refs = {}
        refs[page.slug] = ref[:32]
        session["campaign_refs"] = refs
        session.modified = True
    if (token or ref) and not request.args.get("thanks"):
        return redirect(url_for("campaign_page", slug=slug))
    sweep_campaign_deadlines(page)
    _record_view(page)
    return _render_campaign(page)


@app.route("/c/<slug>/card.png")
def campaign_card(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page:
        abort(404)
    office = office_snapshot(page)
    from PIL import Image, ImageDraw, ImageFont
    card = Image.new("RGB", (1200, 630), (17, 17, 17))
    board = os.path.join(static_photo_dir(), "img", "brand-classic-menu-board-01.jpg")
    if os.path.isfile(board):
        photo = Image.open(board).convert("RGB")
        photo.thumbnail((560, 630))
        card.paste(photo, (1200 - photo.width, 0))
    draw = ImageDraw.Draw(card)
    font = ImageFont.load_default(size=54)
    small = ImageFont.load_default(size=32)
    draw.text((48, 70), f"Green Truck X {page.company_name}"[:42], fill="white", font=font)
    draw.text((48, 150), (office.get("host_line") or "")[:64], fill=(255, 244, 230), font=small)
    draw.text((48, 200), f"{office['meals']} of {office['needed']} {office['unit']}", fill="white", font=small)
    draw.text((48, 230), office["milestone"], fill=(255, 220, 180), font=small)
    draw.rounded_rectangle((48, 320, 620, 356), radius=18, fill=(255, 255, 255, ))
    fill_to = 48 + int(572 * (office["percent"] / 100))
    draw.rounded_rectangle((48, 320, max(66, fill_to), 356), radius=18, fill=(196, 122, 48))
    out = io.BytesIO()
    card.save(out, format="PNG")
    out.seek(0)
    response = app.response_class(out.getvalue(), mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=60"
    response.headers["ETag"] = f'"{office["meals"]}"'
    return response


def _send_sponsor_started(page):
    """Mail the host their steps. Logged for admin when SMTP is off."""
    url = url_for("campaign_page", slug=page.slug, _external=True)
    paste = _sponsor_paste(page, url)
    subject = f"You started a Green Truck day for {page.company_name}"
    body = (
        f"{_host_line(page)}\n\n"
        "You're bringing the truck in for the holidays. Coworkers each chip in for a combo. "
        f"Nobody is charged unless the office hits ${minimum_amount():,} in {campaign_days()} days. "
        "Then you pick the date, and your meal is on us.\n\n"
        "How it works for you\n"
        "1. Share your link in Slack, email, or the group chat.\n"
        "2. Watch the meter. Nudge people before the countdown ends.\n"
        "3. When it hits the goal, pick your date.\n"
        "4. We confirm and show up.\n\n"
        f"Paste this:\n{paste}\n"
    )
    recipient = (page.contact_email or "")[:120]
    sent = False
    if recipient and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(recipient, subject, body))
    else:
        logging.info("Sponsor start email logged, not sent, for %s", page.slug)
    _log_campaign_email(recipient, subject, body, sent)
    db.session.commit()


@app.route("/c/<slug>/start", methods=["POST"])
def campaign_start(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page:
        abort(404)
    if _honeypot_tripped():
        return redirect(url_for("campaign_page", slug=slug))
    form = {
        "organizer_name": (request.form.get("organizer_name") or "").strip(),
        "organizer_email": (request.form.get("organizer_email") or "").strip(),
        "office_address": (request.form.get("office_address") or "").strip(),
        "guest_count": (request.form.get("guest_count") or "").strip(),
        "weekday": (request.form.get("weekday") or "").strip(),
        "sponsor_anonymous": request.form.get("sponsor_anonymous") == "1",
    }
    errors = []
    if not form["organizer_name"]:
        errors.append("Add your name.")
    if not form["organizer_email"]:
        errors.append("Add your email.")
    elif not _valid_email(form["organizer_email"]):
        errors.append("That email doesn't look right.")
    if not form["office_address"]:
        errors.append("Add the office address.")
    try:
        guests = int(form["guest_count"])
        if guests < 1 or guests > 5000:
            raise ValueError
    except ValueError:
        guests = None
        errors.append("Add an approximate guest count.")
    if form["weekday"] not in _WEEKDAY_NAME:
        errors.append("Pick a weekday.")
    if errors:
        return _render_campaign(page, form=form, errors=errors, open_sheet=True), 400
    if page.event_id:
        _remember_host(page)
        return redirect(url_for("campaign_page", slug=slug))

    organizer = _sponsor_organizer(page, form["organizer_name"], form["organizer_email"])
    truck = _green_truck()
    event = Event(
        name=f"{page.company_name} Holiday Truck Day"[:200],
        description=combo_label(),
        date=datetime(2026, 12, 31, 18, 0),
        location=form["office_address"][:200],
        organizer_id=organizer.id,
        food_truck_id=truck.id,
        markup_percentage=0,
        pledge_goal=E2E_FUND_GOAL if page.slug == "e2e-fund" else float(minimum_amount()),
        status="pending",
        organizer_fee_charged=True,
    )
    event.set_selected_menu_items([{
        "name": "Combo",
        "price": combo_price(),
        "original_price": combo_price(),
        "marked_up_price": combo_price(),
        "description": combo_description(),
    }])
    db.session.add(event)
    db.session.flush()
    page.event_id = event.id
    page.contact_name = form["organizer_name"][:120]
    page.contact_email = form["organizer_email"][:120]
    page.office_address = form["office_address"][:240]
    page.guest_count = guests
    page.preferred_weekday = form["weekday"]
    page.host_token = secrets.token_urlsafe(24)
    page.booked_date = None
    page.goal_notified = False
    page.sponsor_anonymous = bool(form["sponsor_anonymous"])
    db.session.commit()
    _remember_host(page)
    _send_sponsor_started(page)
    logging.info("Campaign %s started as event %s without the organizer fee", page.slug, event.id)
    return redirect(url_for("campaign_page", slug=slug, started=1))


@app.route("/c/<slug>/pledge", methods=["POST"])
def campaign_pledge(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page or not page.event:
        abort(404)
    if _honeypot_tripped(card_ok=True):
        return redirect(url_for("campaign_page", slug=slug))
    if _payments_locked(page):
        return _render_campaign(page, errors=["This is an example page. It does not take payments."], open_sheet=True), 400
    sweep_campaign_deadlines(page)
    event = page.event
    if event.status == "cancelled":
        return _render_campaign(page, errors=["This truck day ended before the goal. Cards were not charged."], open_sheet=True), 400
    if event.status not in {"pending", "funded", "approved", "completed"}:
        return _render_campaign(page, errors=["This truck day is no longer taking combos."], open_sheet=True), 400

    form = {
        "supporter_name": (request.form.get("supporter_name") or "").strip(),
        "supporter_email": (request.form.get("supporter_email") or "").strip(),
        "quantity": (request.form.get("quantity") or "1").strip(),
        "entree": (request.form.get("entree") or "").strip(),
    }
    errors = []
    if not form["supporter_name"]:
        errors.append("Add your name.")
    email = form["supporter_email"]
    if "@" not in email or "." not in email.split("@")[-1]:
        errors.append("Add your email.")
    max_quantity = _max_meals() if _is_community(page) else 200
    try:
        quantity = int(form["quantity"])
        if quantity < 1 or quantity > max_quantity:
            raise ValueError
    except ValueError:
        quantity = 1
        if _is_community(page):
            errors.append(f"Choose 1 to {max_quantity} meals.")
        else:
            errors.append("Choose how many combos.")
    entree_names = {item["name"] for item in ENTREES}
    if form["entree"] and form["entree"] not in entree_names:
        form["entree"] = ""
    is_gift = request.form.get("gift") == "on"
    recipient = (request.form.get("recipient_name") or "").strip()
    recipient_email = (request.form.get("recipient_email") or "").strip()
    team = request.form.get("team_pool") == "1" and quantity in {5, 10, 20}
    if is_gift and not recipient:
        errors.append("Add the recipient's name.")
    if recipient_email and ("@" not in recipient_email or "." not in recipient_email.split("@")[-1]):
        errors.append("That recipient email does not look right.")
    if errors:
        return _render_campaign(page, form=form, errors=errors, open_sheet=True), 400

    if _is_community(page):
        subtotal_cents, fee_cents, total_cents = _meal_charge(page, quantity)
    else:
        subtotal_cents, fee_cents, total_cents = combo_charge(quantity)
    amount = subtotal_cents / 100.0
    processing_fee = fee_cents / 100.0
    payment_method = (request.form.get("stripe_payment_method") or "").strip()
    intent_id = None
    token = "simulated"
    description = (
        f"Green Truck meals x{quantity} - {page.company_name}"
        if _is_community(page)
        else f"Green Truck Office Combo x{quantity} - {page.company_name}"
    )
    metadata = {
        "product_id": combo_product_id(),
        "price_id": combo_price_id(),
        "quantity": quantity,
        "campaign_slug": page.slug,
        "event_id": event.id,
        "subtotal": f"{amount:.2f}",
        "fee": f"{processing_fee:.2f}",
        "fee_rate": f"{campaign_fee_rate():.3f}",
    }
    saved_customer = ""
    setup_id = ""
    if _is_community(page) and app.config.get("PAYMENTS_MODE") == "stripe":
        if not payment_method:
            return _render_campaign(page, form=form, errors=["Add a card."], open_sheet=True), 400
        if not _save_card_allowed(email):
            logging.warning("Card save rate limit hit for %s from %s", page.slug, _client_ip())
            return _render_campaign(page, form=form, errors=["Too many tries. Wait a few minutes and try again."], open_sheet=True), 429
        try:
            saved_customer, setup_id, setup_status = save_card(
                email,
                form["supporter_name"],
                payment_method,
                request.url_root,
                metadata=metadata,
            )
        except Exception:
            logging.exception("Could not save card for %s", page.slug)
            return _render_campaign(page, form=form, errors=["The card could not be saved."], open_sheet=True), 400
        logging.info("Campaign %s saved card %s status %s", page.slug, setup_id, setup_status)
        if setup_status != "succeeded":
            return _render_campaign(page, form=form, errors=["Your bank needs a card that can be charged later. Try another card."], open_sheet=True), 400
        token = payment_method
    elif app.config.get("PAYMENTS_MODE") == "stripe":
        if not payment_method:
            return _render_campaign(page, form=form, errors=["Add a card."], open_sheet=True), 400
        try:
            intent_id, intent_status = authorize_card(
                amount + processing_fee,
                email,
                description,
                payment_method,
                request.url_root,
                metadata=metadata,
                amount_cents=total_cents,
            )
        except Exception:
            logging.exception("Could not authorize pledge for %s", page.slug)
            return _render_campaign(page, form=form, errors=["The card could not be authorized."], open_sheet=True), 400
        if not intent_id:
            return _render_campaign(page, form=form, errors=["The card could not be authorized."], open_sheet=True), 400
        logging.info("Campaign %s authorized %s status %s", page.slug, intent_id, intent_status)
        if intent_status not in {"requires_capture", "succeeded"}:
            return _render_campaign(page, form=form, errors=["The card could not be authorized."], open_sheet=True), 400
        token = payment_method
    elif app.config.get("PAYMENTS_MODE") != "simulate":
        return _render_campaign(page, form=form, errors=["Payments are not configured."], open_sheet=True), 400
    else:
        intent_id = f"sim_{uuid.uuid4().hex}"

    referred_by = ""
    refs = session.get("campaign_refs") or {}
    prior_code = refs.get(page.slug) if isinstance(refs, dict) else ""
    prior = _find_by_code(event.id, prior_code)
    if prior and prior.email.lower() != email.lower():
        referred_by = prior_code
    referral_code = secrets.token_hex(4)
    pay_token = secrets.token_urlsafe(16)
    pledge = Pledge(
        email=email[:120],
        amount=amount,
        processing_fee=processing_fee,
        stripe_token=token,
        stripe_payment_intent_id=intent_id,
        event_id=event.id,
        status="pending",
        is_gift=is_gift,
        recipient_name=recipient[:120] if is_gift else None,
        recipient_email=recipient_email[:120] if is_gift and recipient_email else None,
        ticket_code=generate_ticket_code() if is_gift else None,
    )
    pledge.set_selected_menu_items([{
        "name": form["entree"] or ("Meal" if _is_community(page) else "Combo"),
        "description": combo_description(),
        "price": _meal_price(page) if _is_community(page) else combo_price(),
        "quantity": quantity,
        "stripe_customer": saved_customer,
        "setup_intent": setup_id,
        "supporter": form["supporter_name"][:120],
        "entree": form["entree"],
        "team": team,
        "referral_code": referral_code,
        "referred_by": referred_by,
        "pay_token": pay_token,
    }])
    db.session.add(pledge)
    db.session.commit()
    _settle(page, event, pledge)
    return redirect(url_for("campaign_page", slug=slug, thanks=pay_token))


@app.route("/c/<slug>/book", methods=["POST"])
def campaign_book(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page or not page.event:
        abort(404)
    if not _is_host(page):
        abort(403)
    chosen = (request.form.get("event_date") or "").strip()
    allowed = set(_office_dates(page))
    if chosen not in allowed or not page.event.is_goal_met():
        return _render_campaign(page, errors=["Pick one of the open days."], open_sheet=True), 400
    event = page.event
    event.date = datetime.strptime(chosen, "%Y-%m-%d").replace(hour=11)
    event.status = "approved"
    event.approved_at = datetime.utcnow()
    event.organizer_entree_claimed = True
    page.booked_date = chosen
    _capture_pending(page, event)
    recipient = (page.contact_email or event.organizer.email or "")[:120]
    subject = f"Your meal is on us — {page.company_name}"
    body = (
        f"{page.company_name} is booked for {format_date(chosen)}. "
        "Your meal is on us.\n"
        f"{url_for('campaign_page', slug=page.slug, _external=True)}"
    )
    sent = False
    if recipient and not app.config.get("MAIL_SUPPRESS_SEND"):
        sent = bool(send_email(recipient, subject, body))
    else:
        logging.info("Booking email logged, not sent, for %s", page.slug)
    _log_campaign_email(recipient, subject, body, sent)
    db.session.commit()
    return redirect(url_for("campaign_page", slug=slug))


@app.route("/c/<slug>/test-payments")
def campaign_test_payments(slug):
    """Stripe status for the fictional end-to-end slugs only."""
    page = _e2e_page(slug)
    if not page or not page.event:
        abort(404)
    import stripe
    rows = []
    for pledge in Pledge.query.filter_by(event_id=page.event_id).all():
        intent_id = pledge.stripe_payment_intent_id or ""
        stripe_status = None
        if intent_id and not intent_id.startswith("sim_") and stripe.api_key:
            try:
                stripe_status = stripe.PaymentIntent.retrieve(intent_id).status
            except Exception as exc:
                stripe_status = f"error:{exc.__class__.__name__}"
        meta = _pledge_meta(pledge)
        setup_id = meta.get("setup_intent") or ""
        setup_status = None
        if setup_id and stripe.api_key:
            try:
                setup_status = stripe.SetupIntent.retrieve(setup_id).status
            except Exception as exc:
                setup_status = f"error:{exc.__class__.__name__}"
        rows.append({
            "id": intent_id,
            "setup_intent": setup_id,
            "setup_status": setup_status,
            "pledge_status": pledge.status,
            "stripe_status": stripe_status,
            "amount": pledge.amount,
        })
    event = page.event
    return {
        "slug": slug,
        "event_status": event.status,
        "goal": event.pledge_goal,
        "raised": event.current_pledges,
        "payments": rows,
    }


@app.route("/c/<slug>/test-release", methods=["POST"])
def campaign_test_release(slug):
    """Cancel leftover test-card holds on the fictional miss slug."""
    page = _e2e_page(slug)
    if not page or not page.event:
        abort(404)
    event = page.event
    release_and_notify_pledgers(event)
    event.status = "cancelled"
    db.session.commit()
    logging.info("Released test holds for %s", slug)
    return campaign_test_payments(slug)


@app.route("/c/<slug>/test-miss", methods=["POST"])
def campaign_test_miss(slug):
    """Move a fictional long drive past its deadline and release nothing charged."""
    if slug != "feed-long-miss":
        abort(404)
    page = _e2e_page(slug)
    if not page or not page.event:
        abort(404)
    page.deadline_on = (datetime.utcnow() - timedelta(days=2)).strftime("%Y-%m-%d")
    db.session.commit()
    sweep_campaign_deadlines(page)
    return campaign_test_payments(slug)


def _pay_pledge(slug, token):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page or not _is_community(page) or not page.event:
        abort(404)
    pledge = _find_by_pay_token(page.event_id, token)
    if not pledge:
        abort(404)
    return page, pledge


@app.route("/c/<slug>/pay/<code>")
def campaign_meal_pay(slug, code):
    """Finish a community charge after a decline or a bank step."""
    import stripe
    page, pledge = _pay_pledge(slug, code)
    if pledge.status == "charged":
        return render_template("campaigns/pay.html", message="This meal payment is already complete.", secret="", stripe_key="", needs_card=False)
    if pledge.status != "payment_due":
        abort(404)
    intent_id = pledge.stripe_payment_intent_id or ""
    if intent_id.startswith("pi_"):
        intent = stripe.PaymentIntent.retrieve(intent_id)
    else:
        # The decline came back without a PaymentIntent. Open one for this pledge only.
        meta = _pledge_meta(pledge)
        intent = stripe.PaymentIntent.create(
            amount=_pledge_total_cents(pledge),
            currency="usd",
            customer=meta.get("stripe_customer") or None,
            description=f"Green Truck meals x{_meal_count(pledge)} - {page.company_name}",
            receipt_email=pledge.email or None,
            metadata=_charge_metadata(page, page.event, pledge),
            payment_method_types=["card"],
            idempotency_key=f"ftf-pledge-{pledge.id}-pay",
        )
        pledge.stripe_payment_intent_id = intent.id
        db.session.commit()
    if intent.status == "succeeded":
        _mark_charged(page, page.event, pledge, getattr(intent, "amount", None))
        return render_template("campaigns/pay.html", message="This meal payment is already complete.", secret="", stripe_key="", needs_card=False)
    total = _pledge_total_cents(pledge) / 100.0
    needs_card = intent.status == "requires_payment_method"
    return render_template(
        "campaigns/pay.html",
        message=(
            f"Enter a card to pay ${total:.2f} for {_meal_count(pledge)} meals."
            if needs_card else "Your bank needs one more step."
        ),
        secret=intent.client_secret,
        stripe_key=app.config.get("STRIPE_PUBLISHABLE_KEY") or "",
        needs_card=needs_card,
        disclosure=_disclosure(page),
    )


@app.route("/c/<slug>/pay/<code>", methods=["POST"])
def campaign_meal_pay_done(slug, code):
    import stripe
    page, pledge = _pay_pledge(slug, code)
    intent_id = pledge.stripe_payment_intent_id or ""
    if not intent_id.startswith("pi_"):
        abort(404)
    intent = stripe.PaymentIntent.retrieve(intent_id)
    if intent.status == "succeeded":
        _mark_charged(page, page.event, pledge, getattr(intent, "amount", None))
    return {"status": intent.status}


@app.route("/stripe/webhook", methods=["POST"])
def stripe_campaign_webhook():
    """Reconcile community meal charges. Signature is required."""
    import stripe
    secret = (os.environ.get("STRIPE_WEBHOOK_SECRET") or "").strip()
    if not secret:
        logging.error("Stripe webhook called but STRIPE_WEBHOOK_SECRET is not set")
        return {"error": "not configured"}, 503
    try:
        event_obj = stripe.Webhook.construct_event(
            request.get_data(), request.headers.get("Stripe-Signature", ""), secret
        )
    except Exception:
        return {"error": "bad signature"}, 400
    kind = event_obj["type"]
    if kind not in {"payment_intent.succeeded", "payment_intent.payment_failed"}:
        return {"received": True}
    intent = event_obj["data"]["object"]
    meta = intent.get("metadata") or {}
    if meta.get("kind") != "community_meal":
        return {"received": True}
    try:
        pledge = Pledge.query.get(int(meta.get("pledge_id") or 0))
    except (TypeError, ValueError):
        pledge = None
    if not pledge:
        return {"received": True}
    page = CampaignPage.query.filter_by(event_id=pledge.event_id).first()
    if not page:
        return {"received": True}
    if not (pledge.stripe_payment_intent_id or "").startswith("pi_"):
        pledge.stripe_payment_intent_id = intent.get("id")
    if kind == "payment_intent.succeeded":
        _mark_charged(page, page.event, pledge, intent.get("amount"))
    elif pledge.status == "charging":
        # Async failure after "processing". Synchronous declines already sent a link.
        pledge.status = "payment_due"
        db.session.commit()
        _send_pay_link(page, pledge)
    db.session.commit()
    return {"received": True}


@app.route("/campaigns/sweep", methods=["GET", "POST"])
def campaign_sweep():
    """Close missed campaigns and charge funded ones in batches.

    Page views and the admin list also run this. The Render cron in
    render.yaml calls it every 5 minutes with the X-Sweep-Token header.
    """
    expected = (os.environ.get("CAMPAIGN_SWEEP_TOKEN") or "").strip()
    supplied = (request.headers.get("X-Sweep-Token") or request.args.get("token") or "").strip()
    token_ok = bool(expected and supplied and hmac.compare_digest(expected, supplied))
    if not session.get("admin_id") and not token_ok:
        abort(403)
    closed = sweep_campaign_deadlines()
    return {"closed": closed}


@app.route("/c/<slug>/quote", methods=["POST"])
def campaign_quote(slug):
    page = CampaignPage.query.filter_by(slug=slug).first()
    if not page:
        abort(404)
    if _honeypot_tripped():
        return redirect(url_for("campaign_page", slug=slug, requested=1))

    form = {
        "organizer_name": (request.form.get("organizer_name") or "").strip(),
        "organizer_email": (request.form.get("organizer_email") or "").strip(),
        "service_format": (request.form.get("service_format") or "classic").strip(),
        "event_date": (request.form.get("event_date") or "").strip(),
        "headcount": (request.form.get("headcount") or "").strip(),
        "location": (request.form.get("location") or "").strip(),
        "notes": (request.form.get("notes") or "").strip(),
        "give_back": request.form.get("give_back") == "on",
        "cause": (request.form.get("cause") or "").strip(),
        "give_back_percent": (request.form.get("give_back_percent") or "").strip(),
        "preorder": request.form.get("preorder") == "on",
    }
    errors = []
    if not form["organizer_name"]:
        errors.append("Add your name.")
    if "@" not in form["organizer_email"] or "." not in form["organizer_email"].split("@")[-1]:
        errors.append("Add a real email so we can reply.")
    if form["service_format"] not in {"truck", "dropoff", "classic"}:
        form["service_format"] = "classic"
    if not form["event_date"]:
        errors.append("Pick a date, or type one in.")
    try:
        headcount = int(form["headcount"])
        if headcount < 1 or headcount > 5000:
            raise ValueError
    except ValueError:
        headcount = None
        errors.append("Add a headcount.")
    percent = None
    if form["give_back"]:
        try:
            percent = int(form["give_back_percent"] or "10")
            if percent < 1 or percent > 100:
                raise ValueError
        except ValueError:
            errors.append("Give-back percent should be between 1 and 100.")

    if errors:
        return _render_campaign(page, form=form, errors=errors, open_sheet=True), 400

    quote = QuoteRequest(
        campaign_id=page.id,
        organizer_name=form["organizer_name"][:120],
        organizer_email=form["organizer_email"][:200],
        service_format=form["service_format"],
        event_date=form["event_date"][:40],
        headcount=headcount,
        location=(form["location"] or "Not specified")[:240],
        notes=form["notes"][:2000],
        give_back=form["give_back"],
        cause=(form["cause"] or page.give_back_cause or "")[:200] if form["give_back"] else "",
        give_back_percent=percent if form["give_back"] else None,
        preorder_requested=bool(form["give_back"] and form["preorder"]),
        email_notified=False,
    )
    db.session.add(quote)
    db.session.commit()
    try:
        quote.email_notified = _send_quote_email(page, quote)
        db.session.commit()
    except Exception:
        logging.exception("Campaign notification failed for %s", page.slug)
        db.session.rollback()
    first_name = (form["organizer_name"].split() or [""])[0][:40]
    recap_line = " · ".join(
        bit for bit in (format_date(form["event_date"]), f"{headcount} people") if bit
    )
    recaps = session.get("campaign_quote_recaps") or {}
    recaps[slug] = {"first_name": first_name, "line": recap_line}
    session["campaign_quote_recaps"] = recaps
    session.modified = True
    logging.info("Campaign quote saved for %s", page.slug)
    return redirect(url_for("campaign_page", slug=slug, requested=1))


@app.route("/campaign-photos/<filename>")
def campaign_photo_file(filename):
    if not re.fullmatch(r"[a-z0-9-]+(?:-800)?\.jpg", filename or ""):
        abort(404)
    directory = override_photo_dir()
    path = os.path.join(directory, filename)
    if not os.path.isfile(path):
        abort(404)
    return send_from_directory(directory, filename, max_age=86400)


@app.route("/admin/campaigns")
def admin_campaigns():
    blocked = _require_admin()
    if blocked:
        return blocked
    sweep_campaign_deadlines()
    pages = CampaignPage.query.order_by(CampaignPage.created_at.desc()).all()
    views, unique, requests = _campaign_counts()
    offices = {page.id: office_snapshot(page) for page in pages}
    slots = photo_list()
    filled = sum(1 for slot in slots if not slot["placeholder"])
    return render_template(
        "admin/campaigns.html",
        pages=pages,
        views=views,
        unique=unique,
        requests=requests,
        photo_slots=slots,
        photos_filled=filled,
        photos_total=len(slots),
        csv_fields=CSV_FIELDS,
        offices=offices,
    )


@app.route("/admin/campaigns/sample.csv")
def admin_campaign_sample_csv():
    blocked = _require_admin()
    if blocked:
        return blocked
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
    writer.writeheader()
    writer.writerow({
        "company": "Northwind Labs",
        "contact_name": "Avery Chen",
        "contact_email": "avery@northwind.example",
        "personal_note": "A short note from Green Truck. This row is fake sample data.",
        "logo_url": "",
        "suggested_dates": "2026-12-04|2026-12-09|2026-12-11",
        "give_back_cause": "a local school garden",
        "slug": "northwind-labs",
    })
    return app.response_class(buffer.getvalue(), mimetype="text/csv")


@app.route("/admin/campaigns/import", methods=["POST"])
def admin_campaign_import():
    blocked = _require_admin()
    if blocked:
        return blocked
    _check_csrf()
    upload = request.files.get("csv_file")
    if not upload or not upload.filename:
        flash("Choose a CSV file.", "error")
        return redirect(url_for("admin_campaigns"))
    raw = upload.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        flash("That CSV is larger than 2MB.", "error")
        return redirect(url_for("admin_campaigns"))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("Save the CSV as UTF-8 and try again.", "error")
        return redirect(url_for("admin_campaigns"))
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or "company" not in {(name or "").strip().lower() for name in reader.fieldnames}:
        flash("The CSV needs a company column.", "error")
        return redirect(url_for("admin_campaigns"))
    created = 0
    errors = []
    for index, original in enumerate(reader, start=2):
        if index > 501:
            errors.append("Stopped after 500 rows.")
            break
        row = {(key or "").strip().lower(): (value or "").strip() for key, value in original.items()}
        page, error = upsert_campaign_row(row)
        if error:
            errors.append(f"Row {index}: {error}")
            continue
        if page is not None:
            created += 1
    db.session.commit()
    flash(f"Saved {created} campaign page{'s' if created != 1 else ''}.", "success")
    for error in errors[:8]:
        flash(error, "error")
    return redirect(url_for("admin_campaigns"))


@app.route("/admin/campaigns/<int:campaign_id>")
def admin_campaign_detail(campaign_id):
    blocked = _require_admin()
    if blocked:
        return blocked
    page = CampaignPage.query.get_or_404(campaign_id)
    sweep_campaign_deadlines(page)
    quotes = QuoteRequest.query.filter_by(campaign_id=page.id).order_by(QuoteRequest.created_at.desc()).all()
    recent_views = (
        CampaignView.query.filter_by(campaign_id=page.id)
        .order_by(CampaignView.viewed_at.desc())
        .limit(25)
        .all()
    )
    unique = (
        db.session.query(func.count(func.distinct(CampaignView.visitor_hash)))
        .filter(CampaignView.campaign_id == page.id)
        .scalar()
        or 0
    )
    pledges = []
    if page.event_id:
        pledges = Pledge.query.filter_by(event_id=page.event_id).order_by(Pledge.created_at.desc()).all()
    goal_mail = []
    if page.contact_email:
        goal_mail = (
            EmailLog.query.filter_by(recipient=page.contact_email[:120])
            .order_by(EmailLog.created_at.desc())
            .limit(8)
            .all()
        )
    return render_template(
        "admin/campaign_detail.html",
        page=page,
        quotes=quotes,
        pledges=pledges,
        goal_mail=goal_mail,
        office=office_snapshot(page),
        recent_views=recent_views,
        view_count=CampaignView.query.filter_by(campaign_id=page.id).count(),
        unique_count=unique,
        date_choices=_office_dates(page),
    )


@app.route("/admin/campaigns/<int:campaign_id>/dates", methods=["POST"])
def admin_campaign_dates(campaign_id):
    blocked = _require_admin()
    if blocked:
        return blocked
    _check_csrf()
    page = CampaignPage.query.get_or_404(campaign_id)
    raw = request.form.get("available_dates") or ""
    chosen = []
    for line in raw.splitlines():
        item = line.strip()
        if not item:
            continue
        try:
            chosen.append(datetime.strptime(item, "%Y-%m-%d").date().isoformat())
        except ValueError:
            flash(f"Skipped {item}. Dates look like 2026-12-04.", "error")
    page.set_available_dates(chosen)
    db.session.commit()
    flash("Available dates saved." if chosen else "Cleared the date list. The weekday defaults apply.", "success")
    return redirect(url_for("admin_campaign_detail", campaign_id=page.id))


@app.route("/admin/campaigns/<int:campaign_id>/story", methods=["POST"])
def admin_campaign_story(campaign_id):
    blocked = _require_admin()
    if blocked:
        return blocked
    _check_csrf()
    page = CampaignPage.query.get_or_404(campaign_id)
    page.story_title = (request.form.get("story_title") or "").strip()[:160]
    page.story = (request.form.get("story") or "").strip()[:6000]
    note = (request.form.get("personal_note") or "").strip()
    if note:
        page.personal_note = note[:2000]
    db.session.commit()
    flash("Page copy saved.", "success")
    return redirect(url_for("admin_campaign_detail", campaign_id=page.id))


@app.route("/admin/campaigns/photos", methods=["POST"])
def admin_campaign_photo_upload():
    blocked = _require_admin()
    if blocked:
        return blocked
    _check_csrf()
    slot_id = (request.form.get("slot") or "").strip()
    known = {item["id"] for item in photo_list()}
    if slot_id not in known:
        flash("Choose a photo slot from the list.", "error")
        return redirect(url_for("admin_campaigns"))
    upload = request.files.get("photo")
    if not upload or not upload.filename:
        flash("Choose an image.", "error")
        return redirect(url_for("admin_campaigns"))
    data = upload.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        flash("Images need to be 8MB or smaller.", "error")
        return redirect(url_for("admin_campaigns"))
    try:
        from PIL import Image
        image = Image.open(io.BytesIO(data))
        image = image.convert("RGB")
    except Exception:
        flash("That file is not a JPEG, PNG, or WebP.", "error")
        return redirect(url_for("admin_campaigns"))
    directory = override_photo_dir()
    os.makedirs(directory, exist_ok=True)
    large = image.copy()
    large.thumbnail((1600, 1600))
    small = image.copy()
    small.thumbnail((800, 800))
    large_name = f"{slot_id}.jpg"
    small_name = f"{slot_id}-800.jpg"
    large.save(os.path.join(directory, large_name), "JPEG", quality=82, optimize=True)
    small.save(os.path.join(directory, small_name), "JPEG", quality=82, optimize=True)
    override_path = os.path.join(directory, "overrides.json")
    overrides = {}
    if os.path.exists(override_path):
        try:
            with open(override_path, "r", encoding="utf-8") as handle:
                overrides = json.load(handle)
        except (OSError, ValueError):
            overrides = {}
    overrides[slot_id] = large_name
    with open(override_path, "w", encoding="utf-8") as handle:
        json.dump(overrides, handle)
    flash(f"Photograph saved in the {slot_id} frame. It is stored on the server, not in git.", "success")
    return redirect(url_for("admin_campaigns"))


try:
    ensure_campaign_columns()
except Exception:
    db.session.rollback()
    logging.exception("Could not add campaign sponsor columns")
