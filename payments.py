"""Card payments for office campaigns.

Launch provider is Stripe. Authorizations use manual capture, so a card
is charged only when the office reaches its goal. Apple Pay and Google Pay
are welcome when they arrive as a card PaymentMethod. Cash App Pay is not
offered.

TODO: Braintree Venmo can be a second provider behind authorize_card,
capture_card, and release_card. Do not add it until that provider exists.
"""

import stripe
from utils import charge_stripe_payment, create_stripe_payment_intent, release_stripe_hold

PROVIDER = "stripe"


def authorize_card(amount, email, description, payment_method, return_url, metadata=None, amount_cents=None):
    """Authorize a card and leave it uncaptured. Returns (intent id, status)."""
    intent_id = create_stripe_payment_intent(
        amount,
        email,
        description,
        metadata=metadata,
        amount_cents=amount_cents,
    )
    if not intent_id:
        return None, None
    intent = stripe.PaymentIntent.confirm(
        intent_id,
        payment_method=payment_method,
        return_url=return_url,
    )
    return intent_id, intent.status


def capture_card(payment_intent_id, amount, description):
    return charge_stripe_payment(payment_intent_id, amount, description)


def release_card(payment_intent_id):
    return release_stripe_hold(payment_intent_id)


def save_card(email, name, payment_method, return_url, metadata=None):
    """Save a card for a later off-session charge. No money moves yet.

    Returns (customer id, setup intent id, status).
    """
    customer = stripe.Customer.create(
        email=(email or "")[:200],
        name=(name or "")[:200],
        metadata=metadata or {},
    )
    setup = stripe.SetupIntent.create(
        customer=customer.id,
        payment_method=payment_method,
        usage="off_session",
        confirm=True,
        payment_method_types=["card"],
        automatic_payment_methods={"enabled": False},
        return_url=return_url,
        metadata=metadata or {},
    )
    return customer.id, setup.id, setup.status


def charge_off_session(customer_id, payment_method, amount_cents, description, metadata=None, receipt_email=None):
    """Charge a previously saved card. Returns the PaymentIntent."""
    return stripe.PaymentIntent.create(
        amount=int(amount_cents),
        currency="usd",
        customer=customer_id,
        payment_method=payment_method,
        off_session=True,
        confirm=True,
        description=description,
        receipt_email=receipt_email or None,
        metadata=metadata or {},
        payment_method_types=["card"],
        automatic_payment_methods={"enabled": False},
    )
