"""Subscription tier resolution and the deliverable gate -- the money boundary.

Pricing model is subscription tiers (free/pro), not a credits ledger. Pro simply
raises the daily analysis cap; the real monetization lever is the deliverable
gate in ``gate_result_for_tier`` below.
"""
from __future__ import annotations

import logging
import re

import stripe

from app.auth import AuthContext
from app.models import AnalyzeResult, Checklist, PipelineStageReport, UserRecord
from app.settings import get_settings
from app.storage import store

logger = logging.getLogger(__name__)

PRO_STATUSES = {"active", "trialing"}
# Never charged, and Stripe drops it by itself, so it must not block a second try.
UNSTARTED_STATUSES = {"incomplete", "incomplete_expired", "canceled"}


class AlreadySubscribedError(Exception):
    """The user has a subscription, so a checkout would sell them a second one."""


class BillingNotConfiguredError(Exception):
    """Stripe has to be asked, but there is no key to ask with."""


def _use_stripe() -> None:
    key = get_settings().stripe_secret_key
    if not key:
        raise BillingNotConfiguredError
    stripe.api_key = key


def _subscriptions(customer_id: str | None, ignoring: set[str] = UNSTARTED_STATUSES) -> list[stripe.Subscription]:
    """The customer's subscriptions that have started and not ended, straight from Stripe."""
    if not customer_id:
        return []
    _use_stripe()
    try:
        found = list(stripe.Subscription.list(customer=customer_id, limit=100).auto_paging_iter())
    except stripe.InvalidRequestError as exc:
        if exc.code != "resource_missing":
            raise
        # Test-mode customers do not exist once live keys are installed.
        logger.warning("Stripe does not know customer %s", customer_id)
        return []
    return [subscription for subscription in found if subscription.status not in ignoring]


def sync_subscription(user: UserRecord, customer_id: str | None = None) -> str:
    """Set the user's tier from what Stripe holds now, and return it.

    Events arrive late, twice and out of order, and a user can have more than one
    subscription, so an event only says that something changed, never what is true now.
    """
    customers = [c for c in dict.fromkeys([user.stripe_customer_id, customer_id]) if c]
    stored = None
    # Events overlap, and a slow one could store what it read before a faster one's change.
    # So whoever writes looks again afterwards: the last to write has then read the latest.
    for _ in range(5):
        paying = next((c for c in customers if any(s.status in PRO_STATUSES for s in _subscriptions(c))), None)
        tier = "pro" if paying else "free"
        if tier == stored:
            break
        store.set_subscription_tier(user.user_id, tier, stripe_customer_id=paying or next(iter(customers), None))
        stored = tier
    if tier != user.subscription_tier:
        store.audit(f"billing.tier.{'upgraded' if paying else 'downgraded'}", user.user_id, user_id=user.user_id)
    return tier


def start_checkout(auth: AuthContext) -> str:
    """A Stripe checkout page for Pro, unless the user already has a subscription."""
    user = store.get_user(auth.user_id)
    customer_id = user.stripe_customer_id if user else None
    # A stored Pro with a customer is checked with Stripe below: it may have ended unseen.
    if resolve_tier(auth) == "pro" and (auth.is_admin or not customer_id):
        raise AlreadySubscribedError
    settings = get_settings()
    _use_stripe()
    if user and (subscriptions := _subscriptions(customer_id)):
        # Pro here means the webhook has not landed yet, or was lost.
        if sync_subscription(user) != "pro":
            for subscription in subscriptions:  # a failed renewal: pay that bill, not a second plan
                invoice = stripe.Invoice.retrieve(subscription.latest_invoice) if subscription.latest_invoice else None
                if invoice and invoice.status == "open" and invoice.hosted_invoice_url:
                    return invoice.hosted_invoice_url
            return _portal_url(customer_id)  # unpaid or paused with no open bill: it can be fixed there
        raise AlreadySubscribedError
    if user and user.subscription_tier == "pro":
        sync_subscription(user)

    # One Stripe customer per user, made before the first checkout, so that every later
    # question about this user has one place to look.
    if not customer_id or not _customer_exists(customer_id):
        customer_id = stripe.Customer.create(
            email=auth.email,
            metadata={"user_id": auth.user_id},
            idempotency_key=f"customer-{auth.user_id}-{customer_id or 'first'}",
        ).id
        store.set_subscription_tier(auth.user_id, "free", stripe_customer_id=customer_id)

    # Two open pages could both be paid, so hand back the one that is already open.
    # ponytail: two requests in the same instant can still open two; the button is disabled meanwhile.
    for session in stripe.checkout.Session.list(customer=customer_id, status="open", limit=1).data:
        return session.url
    return stripe.checkout.Session.create(
        mode="subscription",
        line_items=[{"price": settings.stripe_price_id_pro, "quantity": 1}],
        client_reference_id=auth.user_id,
        subscription_data={"metadata": {"user_id": auth.user_id}},
        success_url=settings.stripe_success_url,
        cancel_url=settings.stripe_cancel_url,
        customer=customer_id,
    ).url


def billing_portal(auth: AuthContext) -> str | None:
    """Stripe's own page for cancelling, cards and invoices, or None if there is nothing to manage."""
    user = store.get_user(auth.user_id)
    if not user or not user.stripe_customer_id:
        return None
    _use_stripe()
    if not _customer_exists(user.stripe_customer_id):
        sync_subscription(user)  # a test-mode customer, say: nothing is being paid
        return None
    return _portal_url(user.stripe_customer_id)


def _portal_url(customer_id: str) -> str:
    return stripe.billing_portal.Session.create(customer=customer_id, return_url=get_settings().stripe_cancel_url).url


def _customer_exists(customer_id: str) -> bool:
    try:
        return not getattr(stripe.Customer.retrieve(customer_id), "deleted", False)
    except stripe.InvalidRequestError as exc:
        if exc.code == "resource_missing":
            return False
        raise


def stop_billing(customer_id: str | None) -> None:
    """Cancel everything that could charge this customer again. Raises if any of it might remain."""
    if not customer_id:
        return
    _use_stripe()
    if not _customer_exists(customer_id):
        return
    for session in stripe.checkout.Session.list(customer=customer_id, status="open", limit=100).auto_paging_iter():
        stripe.checkout.Session.expire(session.id)
    # "incomplete" too: its first payment can still go through.
    for subscription in _subscriptions(customer_id, ignoring={"incomplete_expired", "canceled"}):
        stripe.Subscription.cancel(subscription.id)


def resolve_tier(auth: AuthContext) -> str:
    """Effective subscription tier for this requester."""
    settings = get_settings()
    if not settings.auth_required:
        return "pro"  # ponytail: no auth = local/dev, nobody to bill
    if auth.is_admin:
        return "pro"
    user = store.get_user(auth.user_id) if auth.user_id else None
    return user.subscription_tier if user else "free"


def daily_analysis_limit(tier: str) -> int:
    settings = get_settings()
    # ponytail: two tiers, an if. Generalize to a tier->limit map when a 3rd tier appears.
    return settings.daily_analysis_limit_pro if tier == "pro" else settings.daily_analysis_limit_free


def _without_source_names(result: AnalyzeResult) -> dict:
    """Every text a free user is shown, with the titles and sections of the hidden citations taken out."""
    prefix = r"(?:(?:sections?|secs?\.?|§+)\s*)"
    names: set[str] = set()
    for c in result.citations:
        ref = re.sub(rf"^{prefix}", "", (c.section_ref or "").strip(), flags=re.IGNORECASE)
        # "Shopping Center", "2100" and "4.2" are also ordinary words and sizes, so those need more
        # beside them: "a shopping center is allowed" must stay as it is.
        names |= {re.escape(f"{c.title} ({c.section_ref})"), re.escape(c.source_id)}
        title = re.escape(c.title)
        names.add(title if re.search(r"[\d§]", c.title) or len(c.title.split()) > 4 else rf'(?<="){title}(?=")')
        if re.search(r"\d", ref):
            names.add(prefix + ("" if re.fullmatch(r"\d+(\.\d+)?", ref) else "?") + re.escape(ref))
    if not names:
        return {}
    pattern = re.compile(rf"(?<!\w)(?:{'|'.join(sorted(names, key=len, reverse=True))})(?!\w)", re.IGNORECASE)

    def hide(text: str) -> str:
        return pattern.sub("a cited section", text)

    def stages(reports: list[PipelineStageReport]) -> list[PipelineStageReport]:
        return [
            report.model_copy(
                update={
                    "headline": hide(report.headline),
                    "details": [d for d in map(hide, report.details) if d != "a cited section"],
                }
            )
            for report in reports
        ]

    update = {
        "feasibility": result.feasibility.model_copy(update={"summary": hide(result.feasibility.summary)}),
        "follow_up_questions": [hide(q) for q in result.follow_up_questions],
        "pipeline_stages": stages(result.pipeline_stages),
        "agents": stages(result.agents),
        "warnings": [hide(w) for w in result.warnings],
    }
    if check := result.citation_validation:
        update["citation_validation"] = check.model_copy(
            update={
                "warnings": [hide(w) for w in check.warnings],
                "unsupported_claims": [hide(c) for c in check.unsupported_claims],
                "invalid_citation_ids": [],
            }
        )
    return update


def gate_result_for_tier(result: AnalyzeResult, tier: str) -> AnalyzeResult:
    if tier == "pro":
        return result
    # ponytail: free sees the verdict; the actionable deliverable (checklist,
    # citations, compliance findings) is Pro. The full result is always computed
    # and stored (save_analysis) -- gating happens only here, on read -- so
    # upgrading unlocks the SAME cached result: no re-run, no second charge.
    return result.model_copy(
        update={
            "compliance": None,
            "checklist": Checklist(steps=[], permits=[], documents=[], departments=[]),
            "citations": [],
            "gated": True,
            **_without_source_names(result),
        }
    )
