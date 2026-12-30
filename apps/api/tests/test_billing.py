from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from uuid import uuid4

import pytest
import stripe
from fastapi.testclient import TestClient

from app.auth import AuthContext
from app.billing import daily_analysis_limit, gate_result_for_tier, resolve_tier
from app.main import app, _throttle_windows
from app.models import (
    AnalysisRecord,
    AnalyzeResult,
    Checklist,
    ChecklistStep,
    ComplianceResult,
    Feasibility,
    PipelineStageReport,
    ProjectRecord,
    SourceCitation,
    TrustIndicators,
    UserRecord,
)
from app.storage import store


@pytest.fixture(autouse=True)
def clear_store(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [
        "ADMIN_ACCESS_KEY",
        "APP_ENV",
        "AUTH_PROVIDER",
        "AUTH_REQUIRED",
        "SUPABASE_JWT_SECRET",
        "ADMIN_USER_EMAILS",
        "CORS_ALLOW_ORIGINS",
        "DAILY_ANALYSIS_LIMIT_FREE",
        "DAILY_ANALYSIS_LIMIT_PRO",
        "DAILY_PROJECT_LIMIT_FREE",
        "BURST_LLM_LIMIT_PER_MIN",
        "STRIPE_SECRET_KEY",
        "STRIPE_WEBHOOK_SECRET",
        "STRIPE_PRICE_ID_PRO",
        "STRIPE_SUCCESS_URL",
        "STRIPE_CANCEL_URL",
    ]:
        monkeypatch.delenv(name, raising=False)
    store.reset()
    _throttle_windows.clear()


def _jwt(subject: str, *, email: str = "user@example.com", secret: str = "test-secret") -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": subject,
        "email": email,
        "exp": int(time.time()) + 3600,
        "aud": "authenticated",
        "role": "authenticated",
    }

    def encode(value: dict) -> str:
        raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("utf-8").rstrip("=")

    signing_input = f"{encode(header)}.{encode(payload)}"
    signature = hmac.new(secret.encode("utf-8"), signing_input.encode("utf-8"), hashlib.sha256).digest()
    encoded_signature = base64.urlsafe_b64encode(signature).decode("utf-8").rstrip("=")
    return f"{signing_input}.{encoded_signature}"


def _auth_headers(user_id: str, *, email: str = "user@example.com") -> dict[str, str]:
    return {"Authorization": f"Bearer {_jwt(user_id, email=email)}"}


def _enable_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_PROVIDER", "supabase")
    monkeypatch.setenv("AUTH_REQUIRED", "true")
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "test-secret")


def _full_result() -> AnalyzeResult:
    return AnalyzeResult(
        status="success",
        trace_id="trace-123",
        feasibility=Feasibility(
            decision="conditional",
            confidence=0.8,
            summary="Likely allowed with conditions.",
        ),
        trust_indicators=TrustIndicators(
            zoning_district="mixed-use-core",
            citation_count=3,
            source_count=2,
        ),
        compliance=ComplianceResult(
            feasibility="conditional",
            confidence=0.8,
            summary="Planning review is likely required.",
        ),
        checklist=Checklist(
            steps=[
                ChecklistStep(
                    order=1,
                    action="Apply for a zoning permit",
                    required_docs=["site plan"],
                    department="Planning",
                )
            ],
            permits=["zoning-permit"],
            documents=["site-plan"],
            departments=["Planning"],
        ),
        citations=[
            SourceCitation(
                source_id="src-1",
                title="Zoning Ordinance",
                excerpt="Home occupations are permitted subject to review.",
                section_ref="Sec. 4.2",
            )
        ],
        disclaimers=["Not legal advice."],
        follow_up_questions=[],
        warnings=[],
    )


def _seed_project(user_id: str = "user-1") -> ProjectRecord:
    project = ProjectRecord(
        session_id=uuid4(),
        user_id=user_id,
        project_description="Convert garage to bakery.",
        input_address="123 Main St",
        normalized_address="123 Main St, Blacksburg, VA",
        district="mixed-use-core",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
    )
    store.create_project(project)
    return project


def _stripe_event(event_type: str, data_object: dict):
    # A real StripeObject, not a dict literal. construct_event returns one of
    # these in production, and it does not behave like a dict -- a plain-dict
    # fixture let an AttributeError on data_object.get() reach prod.
    return stripe.Event.construct_from(
        {"type": event_type, "data": {"object": data_object}}, "sk_test_fixture"
    )


# ---------------------------------------------------------------------------
# Tier -> limit lookup
# ---------------------------------------------------------------------------


def test_daily_analysis_limit_by_tier():
    assert daily_analysis_limit("pro") == 50
    assert daily_analysis_limit("free") == 3


def test_resolve_tier_no_auth_required_is_pro():
    assert resolve_tier(AuthContext()) == "pro"


def test_resolve_tier_admin_is_pro(monkeypatch):
    _enable_auth(monkeypatch)
    assert resolve_tier(AuthContext(user_id="admin-1", role="admin", auth_mode="supabase")) == "pro"


def test_resolve_tier_unknown_user_defaults_free(monkeypatch):
    _enable_auth(monkeypatch)
    assert resolve_tier(AuthContext(user_id="user-x", role="user", auth_mode="supabase")) == "free"


def test_resolve_tier_reads_stored_pro_tier(monkeypatch):
    _enable_auth(monkeypatch)
    store.upsert_user(UserRecord(user_id="user-1", role="user"))
    store.set_subscription_tier("user-1", "pro")
    assert resolve_tier(AuthContext(user_id="user-1", role="user", auth_mode="supabase")) == "pro"


# ---------------------------------------------------------------------------
# The deliverable gate
# ---------------------------------------------------------------------------


def test_gate_result_for_tier_pro_is_unchanged():
    result = _full_result()
    gated = gate_result_for_tier(result, "pro")
    assert gated.gated is False
    assert gated.compliance is not None
    assert gated.citations
    assert gated.checklist.steps


def test_gated_result_does_not_name_the_hidden_citations():
    result = _full_result()
    cited = result.citations[0]
    named = f"{cited.title} ({cited.section_ref})"
    result = result.model_copy(
        update={
            "warnings": [f'"Hotel" also appears in "{cited.title}".', "4 details are missing."],
            "agents": [
                PipelineStageReport(
                    key="retrieval", label="Sources", status="completed", headline="Found 1 source", details=[named, "Citations: 1"]
                )
            ],
        }
    )
    gated = gate_result_for_tier(result, "free")
    assert cited.title not in gated.model_dump_json()
    assert gated.warnings == ['"Hotel" also appears in "a cited section".', "4 details are missing."]
    assert gated.agents[0].details == ["Citations: 1"]
    assert cited.title in result.model_dump_json()


def test_the_summary_and_questions_do_not_name_a_hidden_section_however_it_is_written():
    result = _full_result()
    cited = result.citations[0]
    refs = [("Sec. 41-3.E", "Hotel Uses"), ("2100", "Shopping Center"), ("1.F", "E. - Attached Residential District")]
    citations = [cited.model_copy(update={"section_ref": ref, "title": title}) for ref, title in refs]
    result = result.model_copy(
        update={
            "citations": citations,
            "feasibility": result.feasibility.model_copy(update={"summary": "Another list does (Section 41-3.E), so not here."}),
            "follow_up_questions": ["Does the shop meet E. - Attached Residential District?"],
            "warnings": ["See § 2100 and 1.F.", "The 2100 square foot limit applies to a shopping center.", 'See "Shopping Center".'],
        }
    )
    gated = gate_result_for_tier(result, "free")
    assert gated.feasibility.summary == "Another list does (a cited section), so not here."
    assert gated.follow_up_questions == ["Does the shop meet a cited section?"]
    assert gated.warnings == ["See a cited section and a cited section.", "The 2100 square foot limit applies to a shopping center.", 'See "a cited section".']


def test_gate_result_for_tier_free_strips_deliverable_but_keeps_hook():
    result = _full_result()
    gated = gate_result_for_tier(result, "free")

    assert gated.gated is True
    assert gated.compliance is None
    assert gated.checklist == Checklist(steps=[], permits=[], documents=[], departments=[])
    assert gated.citations == []

    # The hook survives the gate.
    assert gated.feasibility == result.feasibility
    assert gated.trust_indicators == result.trust_indicators
    # The UI reads the evidence COUNT from trust_indicators precisely because
    # citations[] is emptied here -- otherwise a free user sees "No cited
    # sources" under a high-confidence verdict. Keep the count when gating.
    assert gated.trust_indicators is not None
    assert gated.trust_indicators.citation_count == result.trust_indicators.citation_count
    assert gated.trust_indicators.citation_count > 0
    assert gated.status == result.status
    assert gated.disclaimers == result.disclaimers


# ---------------------------------------------------------------------------
# Gate applied at the HTTP layer (analyze + result)
# ---------------------------------------------------------------------------


def test_analyze_response_is_gated_for_free_user(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()

    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())

    response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={"project_id": str(project.project_id), "clarification_answers": {}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["gated"] is True
    assert body["compliance"] is None
    assert body["checklist"] == {"steps": [], "permits": [], "documents": [], "departments": []}
    assert body["citations"] == []
    assert body["feasibility"]["decision"] == "conditional"
    assert body["trust_indicators"]["citation_count"] == 3

    # The stored analysis is the FULL, ungated result.
    stored = store.get_analysis(project.project_id)
    assert stored is not None
    assert stored.result.gated is False
    assert stored.result.compliance is not None
    assert stored.result.citations


def test_analyze_response_is_full_for_pro_user(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    store.upsert_user(UserRecord(user_id="user-1", role="user"))
    store.set_subscription_tier("user-1", "pro")

    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())

    response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={"project_id": str(project.project_id), "clarification_answers": {}},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["gated"] is False
    assert body["compliance"] is not None
    assert body["citations"]
    assert body["checklist"]["steps"]


def test_get_result_gate_matches_tier(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())

    client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={"project_id": str(project.project_id), "clarification_answers": {}},
    )

    gated_response = client.get(
        f"/api/v1/projects/{project.project_id}/result",
        headers=_auth_headers("user-1"),
    )
    assert gated_response.json()["gated"] is True
    assert gated_response.json()["citations"] == []


def test_upgrade_unlocks_cached_result_with_no_reanalysis(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()

    call_count = {"n": 0}

    def fake_analyze(**_):
        call_count["n"] += 1
        return _full_result()

    monkeypatch.setattr("app.routers.api.analyze_project", fake_analyze)

    analyze_response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={"project_id": str(project.project_id), "clarification_answers": {}},
    )
    assert analyze_response.json()["gated"] is True
    assert call_count["n"] == 1

    gated_result = client.get(
        f"/api/v1/projects/{project.project_id}/result",
        headers=_auth_headers("user-1"),
    )
    assert gated_result.json()["gated"] is True

    # Simulate a completed Stripe checkout upgrading the user.
    store.set_subscription_tier("user-1", "pro")

    unlocked_result = client.get(
        f"/api/v1/projects/{project.project_id}/result",
        headers=_auth_headers("user-1"),
    )

    assert unlocked_result.status_code == 200
    body = unlocked_result.json()
    assert body["gated"] is False
    assert body["compliance"] is not None
    assert body["citations"]
    # No re-analysis: same cached report, provider called exactly once.
    assert call_count["n"] == 1


# ---------------------------------------------------------------------------
# upsert_user preserves billing fields set outside the auth upsert path
# ---------------------------------------------------------------------------


def test_upsert_user_preserves_pro_tier_and_stripe_customer_id():
    store.upsert_user(UserRecord(user_id="user-1", email="a@example.com", role="user"))
    store.set_subscription_tier("user-1", "pro", stripe_customer_id="cus_123")

    # Simulate _persist_user running again on a later request: it builds a
    # fresh UserRecord with tier defaulted back to "free" and no customer id.
    persisted = store.upsert_user(UserRecord(user_id="user-1", email="a@example.com", role="user"))

    assert persisted.subscription_tier == "pro"
    assert persisted.stripe_customer_id == "cus_123"

    stored = store.get_user("user-1")
    assert stored is not None
    assert stored.subscription_tier == "pro"
    assert stored.stripe_customer_id == "cus_123"


# ---------------------------------------------------------------------------
# /me
# ---------------------------------------------------------------------------


def test_me_reports_subscription_tier(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)

    free_response = client.get("/api/v1/me", headers=_auth_headers("user-1"))
    assert free_response.json()["subscription_tier"] == "free"

    store.set_subscription_tier("user-1", "pro")

    pro_response = client.get("/api/v1/me", headers=_auth_headers("user-1"))
    assert pro_response.json()["subscription_tier"] == "pro"


# ---------------------------------------------------------------------------
# /billing/checkout
# ---------------------------------------------------------------------------


def test_checkout_without_stripe_config_returns_503(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)

    response = client.post("/api/v1/billing/checkout", headers=_auth_headers("user-1"))

    assert response.status_code == 503


class _FakeStripe:
    """What Stripe holds, per customer. The app must act on this and not on an event's claims."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.subscriptions: dict[str, dict[str, str]] = {}
        self.open_sessions: dict[str, str] = {}  # session: customer
        self.invoice = "open"
        self.created: list[dict] = []
        self.customers: set[str] = set()
        self.error: Exception | None = None
        for name, value in {
            "STRIPE_SECRET_KEY": "sk_test_123",
            "STRIPE_PRICE_ID_PRO": "price_123",
            "STRIPE_WEBHOOK_SECRET": "whsec_test",
        }.items():
            monkeypatch.setenv(name, value)
        for target, fake in {
            "Subscription.list": self._list,
            "Subscription.cancel": self._cancel,
            "Customer.create": self._create_customer,
            "Customer.retrieve": self._customer,
            "Invoice.retrieve": lambda _id: _stripe_object(status=self.invoice, hosted_invoice_url="https://stripe.test/bill"),
            "billing_portal.Session.create": lambda **k: _stripe_object(url=f"https://stripe.test/portal/{k['customer']}"),
            "checkout.Session.list": self._sessions,
            "checkout.Session.create": self._create_session,
            "checkout.Session.expire": lambda session_id: self.open_sessions.pop(session_id),
        }.items():
            monkeypatch.setattr(f"app.billing.stripe.{target}", fake)

    def _page(self, items: list):
        return stripe.ListObject.construct_from({"object": "list", "data": items, "has_more": False}, "sk_test_123")

    def _sessions(self, *, customer: str, status: str, **_):
        assert status == "open"
        return self._page([_stripe_object(id=s, url=s) for s, owner in self.open_sessions.items() if owner == customer])

    def _list(self, *, customer: str, **_):
        if self.error:
            raise self.error
        held = self.subscriptions.get(customer, {})
        return self._page([_stripe_object(id=i, status=status, latest_invoice="in_1") for i, status in held.items()])

    def _cancel(self, subscription_id: str) -> None:
        for held in self.subscriptions.values():
            held.pop(subscription_id, None)

    def _create_customer(self, **kwargs):
        self.customers.add("cus_new")
        return _stripe_object(id="cus_new")

    def _customer(self, customer_id: str):
        if customer_id not in self.customers | set(self.subscriptions):
            raise stripe.InvalidRequestError("No such customer", "id", code="resource_missing")
        return _stripe_object(id=customer_id)

    def _create_session(self, **kwargs):
        self.created.append(kwargs)
        self.open_sessions["https://stripe.test/checkout"] = kwargs["customer"]
        return _stripe_object(id="cs_1", url="https://stripe.test/checkout")


def _stripe_object(**values):
    return stripe.StripeObject.construct_from(values, "sk_test_123")


@pytest.fixture
def fake_stripe(monkeypatch: pytest.MonkeyPatch) -> _FakeStripe:
    return _FakeStripe(monkeypatch)


def _user(tier: str = "free", customer: str | None = None) -> None:
    store.upsert_user(UserRecord(user_id="user-1", email="user@example.com", role="user"))
    store.set_subscription_tier("user-1", tier, stripe_customer_id=customer)


def _checkout():
    return TestClient(app).post("/api/v1/billing/checkout", headers=_auth_headers("user-1"))


def _send(monkeypatch: pytest.MonkeyPatch, event_type: str, **data):
    event = _stripe_event(event_type, data)
    monkeypatch.setattr("app.routers.api.stripe.Webhook.construct_event", lambda *a, **k: event)
    # No Authorization header: Stripe has none.
    return TestClient(app).post("/api/v1/billing/webhook", headers={"stripe-signature": "sig"}, content=b"{}")


def test_checkout_remembers_the_customer_and_reuses_an_open_page(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    fake_stripe.open_sessions = {"https://stripe.test/someone-else": "cus_other"}

    first, second = _checkout(), _checkout()

    assert first.json()["url"] == second.json()["url"] == "https://stripe.test/checkout"
    assert len(fake_stripe.created) == 1  # two open pages could both be paid
    session = fake_stripe.created[0]
    assert (session["mode"], session["customer"], session["client_reference_id"]) == ("subscription", "cus_new", "user-1")
    assert session["subscription_data"] == {"metadata": {"user_id": "user-1"}}
    assert store.get_user("user-1").stripe_customer_id == "cus_new"


def test_checkout_is_refused_to_a_pro_user(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("pro", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}

    assert _checkout().status_code == 409
    assert not fake_stripe.created


def test_checkout_right_after_paying_finds_the_subscription_before_the_webhook(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}

    assert _checkout().status_code == 409
    assert not fake_stripe.created
    assert store.get_user("user-1").subscription_tier == "pro"


def test_checkout_after_a_failed_renewal_opens_the_unpaid_bill(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "past_due"}

    assert _checkout().json()["url"] == "https://stripe.test/bill"
    assert not fake_stripe.created


def test_checkout_without_an_open_bill_opens_the_billing_page(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "unpaid"}
    fake_stripe.invoice = "draft"

    assert _checkout().json()["url"] == "https://stripe.test/portal/cus_abc"


def test_a_stored_pro_that_stripe_does_not_hold_is_corrected(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("pro", "cus_testmode")
    portal = TestClient(app).post("/api/v1/billing/portal", headers=_auth_headers("user-1"))
    assert portal.status_code == 404
    assert store.get_user("user-1").subscription_tier == "free"

    _user("pro", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "canceled"}
    assert _checkout().json()["url"] == "https://stripe.test/checkout"
    assert store.get_user("user-1").subscription_tier == "free"


def test_checkout_replaces_a_customer_stripe_does_not_know(monkeypatch, fake_stripe):
    """A test-mode customer id is still stored when the live keys go in."""
    _enable_auth(monkeypatch)
    _user("free", "cus_testmode")

    assert _checkout().status_code == 200
    assert store.get_user("user-1").stripe_customer_id == "cus_new"


def test_checkout_errors_do_not_show_stripes_text(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    fake_stripe.error = stripe.AuthenticationError("Invalid API Key provided: sk_live_xyz")

    response = _checkout()
    assert response.status_code == 502 and "sk_live" not in response.text


def test_a_subscriber_can_open_the_page_to_cancel(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    client, headers = TestClient(app), _auth_headers("user-1")

    _user()
    assert client.get("/api/v1/me", headers=headers).json()["has_billing"] is False
    assert client.post("/api/v1/billing/portal", headers=headers).status_code == 404

    fake_stripe.customers.add("cus_abc")
    _user("free", "cus_abc")  # a failed renewal is free here, and must still be able to cancel
    assert client.get("/api/v1/me", headers=headers).json()["has_billing"] is True
    assert client.post("/api/v1/billing/portal", headers=headers).json() == {"url": "https://stripe.test/portal/cus_abc"}
    assert client.post("/api/v1/billing/portal").status_code == 401


def test_deleting_an_account_stops_every_charge_first(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("pro", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active", "sub_2": "past_due", "sub_3": "incomplete"}
    fake_stripe.open_sessions = {"cs_open": "cus_abc", "cs_other": "cus_other"}

    assert TestClient(app).delete("/api/v1/me/data", headers=_auth_headers("user-1")).status_code == 200
    assert fake_stripe.subscriptions["cus_abc"] == {} and fake_stripe.open_sessions == {"cs_other": "cus_other"}
    assert store.get_user("user-1").disabled_at is not None


def test_an_account_is_kept_when_billing_cannot_be_stopped(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("pro", "cus_abc")
    project = _seed_project()
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}
    fake_stripe.error = stripe.APIConnectionError("down")
    client = TestClient(app)

    assert client.delete("/api/v1/me/data", headers=_auth_headers("user-1")).status_code == 502
    monkeypatch.delenv("STRIPE_SECRET_KEY")
    assert client.delete("/api/v1/me/data", headers=_auth_headers("user-1")).status_code == 502
    assert store.get_user("user-1").disabled_at is None
    assert store.get_project(project.project_id) is not None


# ---------------------------------------------------------------------------
# /billing/webhook (unauthenticated, signature-verified)
# ---------------------------------------------------------------------------


def test_webhook_without_stripe_config_returns_503():
    client = TestClient(app)
    response = client.post("/api/v1/billing/webhook", content=b"{}")
    assert response.status_code == 503


def test_webhook_bad_signature_returns_400(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    client = TestClient(app)

    def raise_sig_error(*_args, **_kwargs):
        raise stripe.SignatureVerificationError("bad signature", "sig_header")

    monkeypatch.setattr("app.routers.api.stripe.Webhook.construct_event", raise_sig_error)

    response = client.post(
        "/api/v1/billing/webhook",
        headers={"stripe-signature": "bad"},
        content=b"{}",
    )

    assert response.status_code == 400


def test_webhook_is_public_and_a_repeated_event_changes_nothing(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user()
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}

    for _ in range(2):
        response = _send(monkeypatch, "checkout.session.completed", client_reference_id="user-1", customer="cus_abc")
        assert response.status_code == 200
        user = store.get_user("user-1")
        assert (user.subscription_tier, user.stripe_customer_id) == ("pro", "cus_abc")


@pytest.mark.parametrize(
    ("event_type", "claimed", "held", "tier"),
    [
        ("updated", "active", {}, "free"),  # late: it was deleted since
        ("deleted", "canceled", {"sub_2": "active"}, "pro"),  # one of two
        ("deleted", "canceled", {}, "free"),
        ("updated", "unpaid", {"sub_1": "unpaid"}, "free"),
        ("updated", "past_due", {"sub_1": "active"}, "pro"),  # late: it was paid since
        ("updated", "active", {"sub_1": "active"}, "pro"),  # cancels at the period's end, still paid for
    ],
)
def test_webhook_sets_the_tier_stripe_holds_not_the_one_an_event_claims(
    monkeypatch, fake_stripe, event_type, claimed, held, tier
):
    _user("pro", "cus_abc")
    fake_stripe.subscriptions["cus_abc"] = held

    assert _send(monkeypatch, f"customer.subscription.{event_type}", customer="cus_abc", status=claimed).status_code == 200
    assert store.get_user("user-1").subscription_tier == tier


@pytest.mark.parametrize(("before", "after", "tier"), [("incomplete", "active", "pro"), ("active", "canceled", "free")])
def test_a_slow_event_does_not_store_what_a_faster_one_replaced(monkeypatch, fake_stripe, before, after, tier):
    _user()
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": before}
    write, overtaken = store.set_subscription_tier, []

    def set_tier(*args, **kwargs):
        if not overtaken:  # between this event's read and its write, a second event is handled in full
            overtaken.append(True)
            fake_stripe.subscriptions["cus_abc"] = {"sub_1": after}
            _send(monkeypatch, "customer.subscription.updated", customer="cus_abc", metadata={"user_id": "user-1"})
        return write(*args, **kwargs)

    monkeypatch.setattr(store, "set_subscription_tier", set_tier)
    _send(monkeypatch, "customer.subscription.created", customer="cus_abc", metadata={"user_id": "user-1"})
    assert store.get_user("user-1").subscription_tier == tier


def test_a_payment_after_the_account_was_deleted_is_cancelled(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    assert TestClient(app).delete("/api/v1/me/data", headers=_auth_headers("user-1")).status_code == 200
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}

    _send(monkeypatch, "checkout.session.completed", client_reference_id="user-1", customer="cus_abc")
    assert fake_stripe.subscriptions["cus_abc"] == {}
    assert store.get_user("user-1").subscription_tier == "free"


def test_a_request_in_progress_does_not_undo_a_new_plan(monkeypatch, fake_stripe):
    """The app loads on the way back from Stripe, just as the webhook lands."""
    from sqlalchemy import event

    from app.models import UserRecord

    _user()
    paid = []

    def pay_first(conn, cursor, statement, *_):
        if statement.startswith("UPDATE users") and not paid:  # after any read, before the write
            paid.append(True)
            conn.exec_driver_sql("UPDATE users SET subscription_tier = 'pro', stripe_customer_id = 'cus_abc'")

    event.listen(store.engine, "before_cursor_execute", pay_first)
    try:
        saved = store.upsert_user(UserRecord(user_id="user-1", email="new@example.com", role="user"))
    finally:
        event.remove(store.engine, "before_cursor_execute", pay_first)
    assert paid and (saved.subscription_tier, saved.stripe_customer_id, saved.email) == ("pro", "cus_abc", "new@example.com")


def test_a_payment_during_deletion_is_cancelled(monkeypatch, fake_stripe):
    _enable_auth(monkeypatch)
    _user("free", "cus_abc")
    delete_data = store.delete_user_data

    def pay_then_delete(user_id):
        fake_stripe.subscriptions["cus_abc"] = {"sub_1": "active"}
        return delete_data(user_id)

    monkeypatch.setattr(store, "delete_user_data", pay_then_delete)
    assert TestClient(app).delete("/api/v1/me/data", headers=_auth_headers("user-1")).status_code == 200
    assert fake_stripe.subscriptions["cus_abc"] == {}


def test_webhook_unpaid_checkout_is_not_pro(monkeypatch, fake_stripe):
    _user()
    fake_stripe.subscriptions["cus_abc"] = {"sub_1": "incomplete"}

    _send(monkeypatch, "checkout.session.completed", client_reference_id="user-1", customer="cus_abc", payment_status="unpaid")
    assert store.get_user("user-1").subscription_tier == "free"


def test_webhook_a_second_customer_does_not_hide_the_paying_one(monkeypatch, fake_stripe):
    _user("pro", "cus_old")
    fake_stripe.subscriptions = {"cus_old": {"sub_1": "active"}, "cus_two": {}}

    _send(monkeypatch, "customer.subscription.deleted", customer="cus_two", metadata={"user_id": "user-1"})
    user = store.get_user("user-1")
    assert (user.subscription_tier, user.stripe_customer_id) == ("pro", "cus_old")


def test_webhook_asks_stripe_to_retry_when_it_cannot_read_the_subscription(monkeypatch, fake_stripe):
    _user("pro", "cus_abc")
    fake_stripe.error = stripe.APIConnectionError("down")

    assert _send(monkeypatch, "customer.subscription.deleted", customer="cus_abc").status_code == 503
    assert store.get_user("user-1").subscription_tier == "pro"


def test_webhook_unknown_user_is_ignored_not_500(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    client = TestClient(app)

    event = _stripe_event(
        "checkout.session.completed",
        {"client_reference_id": "ghost-user", "customer": "cus_x"},
    )
    monkeypatch.setattr("app.routers.api.stripe.Webhook.construct_event", lambda *a, **k: event)

    response = client.post("/api/v1/billing/webhook", headers={"stripe-signature": "sig"}, content=b"{}")

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


def test_webhook_unhandled_event_type_is_ignored(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    client = TestClient(app)

    event = _stripe_event("invoice.paid", {"customer": "cus_abc"})
    monkeypatch.setattr("app.routers.api.stripe.Webhook.construct_event", lambda *a, **k: event)

    response = client.post("/api/v1/billing/webhook", headers={"stripe-signature": "sig"}, content=b"{}")

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"


# ---------------------------------------------------------------------------
# Clarification round-trips do not double-charge the daily cap
# ---------------------------------------------------------------------------


def _spy_on_reservations(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reserved: list[str] = []

    def _record(event_type, limit, auth):
        reserved.append(event_type)

    monkeypatch.setattr("app.routers.api.reserve_daily_usage", _record)
    return reserved


def _store_prior_analysis(project_id, status: str) -> None:
    store.save_analysis(
        AnalysisRecord(
            project_id=project_id,
            result=_full_result().model_copy(update={"status": status}),
            user_id="user-1",
        )
    )


def test_clarification_continuation_does_not_consume_a_second_slot(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    _store_prior_analysis(project.project_id, "needs_clarification")
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())
    reserved = _spy_on_reservations(monkeypatch)

    response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={
            "project_id": str(project.project_id),
            "clarification_answers": {"hours": "weekdays 7am-2pm"},
        },
    )

    assert response.status_code == 200
    # The first half of this determination was already charged.
    assert reserved == []


def test_a_second_round_of_questions_keeps_the_first_rounds_answers(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    seen = []

    def run(**kwargs):
        seen.append(kwargs["clarification_answers"])
        return _full_result().model_copy(update={"status": "needs_clarification"})

    monkeypatch.setattr("app.routers.api.analyze_project", run)
    for answers in ({}, {"Hours?": "9 to 5"}, {"New construction?": "no"}):
        body = {"project_id": str(project.project_id), "clarification_answers": answers}
        path = f"/api/v1/projects/{project.project_id}/analyze"
        assert client.post(path, headers=_auth_headers("user-1"), json=body).status_code == 200
    assert seen == [{}, {"Hours?": "9 to 5"}, {"Hours?": "9 to 5", "New construction?": "no"}]


def test_only_the_analysis_limit_says_the_words_that_offer_an_upgrade(monkeypatch):
    """App.tsx shows the upgrade button for messages that start this way."""
    from fastapi import HTTPException

    from app.routers.api import reserve_daily_usage

    for event_type, offers in (("analysis", True), ("project", False)):
        with pytest.raises(HTTPException) as error:
            reserve_daily_usage(event_type, 0, AuthContext(user_id="user-1"))
        assert error.value.detail.startswith("Daily analysis limit") is offers


def test_a_run_the_analysis_service_could_not_answer_is_not_charged(monkeypatch):
    _enable_auth(monkeypatch)
    monkeypatch.setenv("DAILY_ANALYSIS_LIMIT_FREE", "1")
    client = TestClient(app)
    project = _seed_project()
    down = True
    monkeypatch.setattr(
        "app.routers.api.analyze_project",
        lambda **_: _full_result().model_copy(update={"analysis_unavailable": down}),
    )

    def run() -> int:
        return client.post(
            f"/api/v1/projects/{project.project_id}/analyze",
            headers=_auth_headers("user-1"),
            json={"project_id": str(project.project_id)},
        ).status_code

    assert [run(), run()] == [200, 200]
    down = False
    assert [run(), run()] == [200, 429]


def test_forged_clarification_answers_still_consume_a_slot(monkeypatch):
    """clarification_answers is client-supplied -- trusting it alone would let
    anyone bypass the daily cap forever by always sending it."""
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    _store_prior_analysis(project.project_id, "success")
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())
    reserved = _spy_on_reservations(monkeypatch)

    response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={
            "project_id": str(project.project_id),
            "clarification_answers": {"pretending": "to resume"},
        },
    )

    assert response.status_code == 200
    assert reserved == ["analysis"]


def test_first_analysis_with_no_prior_result_consumes_a_slot(monkeypatch):
    _enable_auth(monkeypatch)
    client = TestClient(app)
    project = _seed_project()
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: _full_result())
    reserved = _spy_on_reservations(monkeypatch)

    response = client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={
            "project_id": str(project.project_id),
            "clarification_answers": {"answers": "sent with no question asked"},
        },
    )

    assert response.status_code == 200
    assert reserved == ["analysis"]
