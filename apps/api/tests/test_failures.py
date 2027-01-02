"""What a user gets, and is charged, when something the app depends on breaks."""
from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.ai.embedding_provider import GeminiEmbeddingProvider, LocalHashEmbeddingProvider
from app.ai.failover_provider import FailoverAnalysisProvider
from app.ai.hybrid_local_retriever import HybridLocalRetrievalProvider
from app.ai.interfaces import (
    AnalysisProviderRequest,
    AnalysisProviderResult,
    EmbeddingProviderRequest,
    RetrievalProviderRequest,
)
from app.ai.openai_compatible import OpenAICompatibleAnalysisProvider
from app.ai.openai_provider import parse_analysis_payload
from app.ingestion import build_source_chunks
from app.main import _throttle_windows, app
from app.models import SourceRegistryEntry
from app.storage import store
from app.tools.report_tool import ReportTool
from tests.test_billing import _auth_headers, _enable_auth, _full_result, _seed_project, _store_prior_analysis

KEY = "AIza-secret"
REQUEST = AnalysisProviderRequest(project_description="bakery", district="d", citation_excerpts=["x"], missing_fields=[])


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    store.reset()
    _throttle_windows.clear()
    monkeypatch.setattr("app.ai.openai_provider.time.sleep", lambda seconds: pytest.fail("slept") if seconds > 10 else None)


def _reply(**changes) -> dict:
    content = {"decision": "likely_allowed", "summary": "Allowed by right.", "confidence": 0.9, **changes}
    return {"choices": [{"message": {"content": json.dumps(content)}}]}


@pytest.mark.parametrize("path", ["suggest", "intake"])
def test_a_google_failure_never_shows_or_logs_the_key(monkeypatch, caplog, path):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", KEY)
    monkeypatch.setattr(
        httpx, "get", lambda url, params, **_: httpx.Response(403, request=httpx.Request("GET", url, params=params))
    )
    client = TestClient(app)
    if path == "suggest":
        response = client.get("/api/v1/address/suggest", params={"query": "12 Oak"})
    else:
        body = {"session_id": str(uuid4()), "project_description": "Open a bakery", "address": "12 Oak St, Richmond, VA"}
        response = client.post("/api/v1/projects/intake", json=body)

    assert response.status_code == 502
    assert KEY not in response.text and "googleapis" not in response.text
    assert KEY not in caplog.text


@pytest.mark.parametrize(
    "bad",
    [
        {"decision": "allowed"},
        {"summary": None},
        {"summary": ""},
        {"required_permits": {"permit": "SUP"}},
        {"warnings": [{"text": "x"}]},
    ],
)
def test_a_malformed_reply_moves_on_to_the_next_provider(monkeypatch, bad):
    monkeypatch.setattr("app.ai.openai_compatible._post_with_retry", lambda **_: _reply(**bad))
    broken = OpenAICompatibleAnalysisProvider(name="one", base_url="http://x", api_key="k", model="m", timeout=1)

    class Second:
        name = "two"

        def generate_analysis(self, request):
            return AnalysisProviderResult(decision="conditional", summary="From the second.")

    assert FailoverAnalysisProvider([broken, Second()]).generate_analysis(REQUEST).summary == "From the second."


def test_harmless_oddities_in_a_reply_are_read():
    result = parse_analysis_payload(
        _reply(required_permits="Special use permit", warnings=None, unlisted_use_determination="false")
    )
    assert (result.decision, result.required_permits, result.warnings) == ("likely_allowed", ["Special use permit"], [])


def test_an_unlisted_use_does_not_keep_the_summary_of_the_dropped_decision():
    result = parse_analysis_payload(_reply(unlisted_use_determination=True, required_permits=["Permit"]))
    assert result.decision == "unknown" and result.required_permits == []
    assert "by right" not in result.summary and "5.1.1" not in " ".join(result.warnings)


def test_the_checklist_follows_the_decision():
    def checklist(decision):
        return ReportTool().build_checklist(citations=_full_result().citations, permits_override=[], decision=decision)

    for decision in ("restricted", "unknown"):
        assert not any("apply" in step.action for step in checklist(decision).steps)
    assert any("apply" in step.action for step in checklist("conditional").steps)
    for decision in ("likely_allowed", "restricted", "unknown"):
        assert not {"Health Permit", "Business License"} & set(checklist(decision).permits)


def _rate_limited(calls: list, retry_after: str):
    def post(url, **_):
        calls.append(url)
        return httpx.Response(429, headers={"retry-after": retry_after}, request=httpx.Request("POST", url))

    return post


def test_a_long_retry_after_fails_over_at_once(monkeypatch):
    calls: list = []
    monkeypatch.setattr(httpx, "post", _rate_limited(calls, "600"))
    providers = [
        OpenAICompatibleAnalysisProvider(name=n, base_url=f"http://{n}", api_key="k", model="m", timeout=1) for n in "ab"
    ]
    with pytest.raises(RuntimeError):
        FailoverAnalysisProvider(providers).generate_analysis(REQUEST)
    assert calls == ["http://a/chat/completions", "http://b/chat/completions"]


def test_a_reindex_still_waits_for_the_embedding_limit(monkeypatch):
    calls, slept = [], []
    monkeypatch.setattr(httpx, "post", _rate_limited(calls, "27"))
    monkeypatch.setattr("app.ai.openai_provider.time.sleep", slept.append)
    for quick, attempts in ((False, 5), (True, 1)):
        calls.clear()
        with pytest.raises(RuntimeError):
            GeminiEmbeddingProvider().embed(EmbeddingProviderRequest(texts=["x"], quick=quick))
        assert len(calls) == attempts
    assert slept and min(slept) >= 27


@pytest.mark.parametrize("broken", ["embedding", "qdrant"])
def test_search_falls_back_to_keywords_and_does_not_cache_that(monkeypatch, tmp_path, broken):
    monkeypatch.setenv("VECTOR_PROVIDER", "qdrant")
    monkeypatch.setenv("QDRANT_URL", "http://localhost:6333")
    monkeypatch.setenv("CACHE_ENABLED", "true")
    entry = SourceRegistryEntry(
        source_id="s1", title="Bakery rule", excerpt="Bakeries are permitted here.", section_ref="Sec 1",
        jurisdiction_id="blacksburg-va", districts=["mixed-use-core"], uses=["food_service"],
    )
    store.upsert_source(entry)
    store.replace_source_chunks(build_source_chunks([entry]))
    calls: list = []

    class Embedder(LocalHashEmbeddingProvider):
        def embed(self, request):
            calls.append(len(request.texts))
            if broken == "embedding":
                raise RuntimeError("quota")
            return super().embed(request)

    def query(*_, **__):
        raise RuntimeError("down")

    monkeypatch.setattr("app.rag.vector_store.QdrantVectorStore.query", query)
    puts: list = []
    monkeypatch.setattr("app.cache.get_cache", lambda: type("C", (), {"get": lambda *_: None, "put": lambda *a, **k: puts.append(a)})())

    result = HybridLocalRetrievalProvider(store, embedding_provider=Embedder()).retrieve(
        RetrievalProviderRequest(
            district="mixed-use-core", inferred_use="food_service", project_description="bakery", jurisdiction_id="blacksburg-va"
        )
    )
    assert [c.source_id for c in result.citations] == ["s1"]
    assert calls == [3] and puts == []


def _analyze(client, project, answers=None):
    return client.post(
        f"/api/v1/projects/{project.project_id}/analyze",
        headers=_auth_headers("user-1"),
        json={"project_id": str(project.project_id), "clarification_answers": answers or {}},
    )


def test_a_run_that_crashes_is_not_charged_and_the_browser_can_read_the_error(monkeypatch):
    _enable_auth(monkeypatch)
    project = _seed_project()

    def crash(**_):
        raise KeyError("secret detail")

    monkeypatch.setattr("app.routers.api.analyze_project", crash)
    client = TestClient(app)
    for _ in range(4):  # one more than the free daily limit
        response = client.post(
            f"/api/v1/projects/{project.project_id}/analyze",
            headers={**_auth_headers("user-1"), "Origin": "http://localhost:5173"},
            json={"project_id": str(project.project_id), "clarification_answers": {}},
        )
        assert response.status_code == 500 and "secret detail" not in response.text
        assert response.headers["access-control-allow-origin"]


def test_only_one_follow_up_is_free(monkeypatch):
    _enable_auth(monkeypatch)
    project = _seed_project()
    _store_prior_analysis(project.project_id, "needs_clarification")
    asks_again = _full_result().model_copy(update={"status": "needs_clarification"})
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: asks_again)
    charged: list = []
    monkeypatch.setattr("app.routers.api.reserve_daily_usage", lambda *a: charged.append(a[0]))
    client = TestClient(app)

    counts = []
    for _ in range(4):
        assert _analyze(client, project, {"hours": "9-5"}).status_code == 200
        counts.append(len(charged))
    assert counts == [0, 1, 1, 2]


def test_a_follow_up_that_fails_costs_nothing_and_gives_nothing_back(monkeypatch):
    """Giving its charge back would make a follow-up that always fails a free review."""
    _enable_auth(monkeypatch)
    project = _seed_project()
    _store_prior_analysis(project.project_id, "needs_clarification")
    moved: list = []
    monkeypatch.setattr("app.routers.api.reserve_daily_usage", lambda *a: moved.append("charged"))
    monkeypatch.setattr("app.routers.api.release_daily_usage", lambda *a: moved.append("released"))
    down = _full_result().model_copy(update={"analysis_unavailable": True})
    during: list = []

    def run(**_):
        during.append(store.get_analysis(project.project_id).result.free_follow_up)
        return down

    monkeypatch.setattr("app.routers.api.analyze_project", run)
    client = TestClient(app)
    for _ in range(2):
        assert _analyze(client, project, {"hours": "9-5"}).status_code == 200
    assert moved == [] and during == [True, True]  # taken while it runs, so two at once are not both free
    kept = store.get_analysis(project.project_id).result
    assert kept.status == "needs_clarification" and not kept.free_follow_up
    assert _analyze(client, project, {"hours": "9" * 2001}).status_code == 422


def test_a_charged_re_run_that_fails_keeps_the_earlier_review(monkeypatch):
    _enable_auth(monkeypatch)
    project = _seed_project()
    _store_prior_analysis(project.project_id, "success")
    down = _full_result().model_copy(update={"analysis_unavailable": True, "status": "low_confidence"})
    monkeypatch.setattr("app.routers.api.analyze_project", lambda **_: down)
    assert _analyze(TestClient(app), project).status_code == 200
    assert store.get_analysis(project.project_id).result.status == "success"


def test_a_run_that_fails_after_midnight_is_refunded_to_the_day_it_was_charged(monkeypatch):
    from datetime import datetime, timezone

    _enable_auth(monkeypatch)
    project = _seed_project()
    now = [datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr("app.routers.api.datetime", Clock)
    days: list = []
    monkeypatch.setattr(store, "reserve_usage", lambda _kind, _user, day, _limit: days.append(day) or True)
    monkeypatch.setattr(store, "release_usage", lambda _kind, _user, day: days.append(day))

    def run(**_):
        now[0] = datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc)
        return _full_result().model_copy(update={"analysis_unavailable": True})

    monkeypatch.setattr("app.routers.api.analyze_project", run)
    assert _analyze(TestClient(app), project).status_code == 200
    assert len(days) == 2 and days[0] == days[1]


def test_a_project_that_could_not_be_saved_is_not_charged(monkeypatch):
    _enable_auth(monkeypatch)
    released: list = []
    monkeypatch.setattr("app.routers.api.release_daily_usage", lambda *a: released.append(a[0]))
    monkeypatch.setattr(store, "create_project", lambda *_: (_ for _ in ()).throw(RuntimeError("down")))
    from app.services import AddressNormalizationResult

    found = AddressNormalizationResult(
        normalized_address="1 Main St", district="unknown", place_id=None, latitude=None, longitude=None, is_valid=True, warnings=[]
    )
    monkeypatch.setattr("app.routers.api.normalize_address", lambda _: found)
    body = {"session_id": str(uuid4()), "project_description": "A small bakery", "address": "1 Main St, Salem, VA"}
    response = TestClient(app, raise_server_exceptions=False).post(
        "/api/v1/projects/intake", json=body, headers=_auth_headers("user-1")
    )
    assert response.status_code == 500 and released == ["project"]


def test_sentry_gets_no_address_and_no_admin_key(monkeypatch):
    sentry_sdk = pytest.importorskip("sentry_sdk")
    from sentry_sdk.transport import Transport

    from app.main import _start_sentry

    sent: list[str] = []
    address, admin_key = uuid4().hex, uuid4().hex  # not in this file, whose lines a report quotes

    class Capture(Transport):
        def capture_envelope(self, envelope):
            sent.append(envelope.serialize().decode())

    init = sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: init(**{**kw, "transport": Capture, "traces_sample_rate": 1.0}))
    _start_sentry("https://public@localhost/1")

    def crash(**_):
        raise KeyError("boom")

    monkeypatch.setattr("app.routers.api.suggest_addresses", crash)
    try:
        TestClient(app, raise_server_exceptions=False).get(
            "/api/v1/address/suggest", params={"query": address}, headers={"X-Admin-Access-Key": admin_key}
        )
        sentry_sdk.flush()
    finally:
        init(default_integrations=False, auto_enabling_integrations=False)
    text = "".join(sent)
    assert "boom" in text and '"transaction"' in text
    assert [secret for secret in (address, admin_key) if secret in text] == []


def test_a_mistyped_sentry_address_does_not_stop_the_api(caplog):
    from app.main import _start_sentry

    _start_sentry("not-a-dsn-secret")
    assert "Sentry did not start" in caplog.text and "secret" not in caplog.text


def test_a_database_error_does_not_quote_what_was_saved():
    from sqlalchemy import text

    from app.database import create_engine_for_url

    with pytest.raises(Exception) as error, create_engine_for_url("sqlite://").connect() as connection:
        connection.execute(text("INSERT INTO missing VALUES (:address)"), {"address": "77 Private Lane"})
    assert "Private" not in str(error.value)


def test_changing_the_forwarded_address_does_not_reset_a_users_limit(monkeypatch):
    _enable_auth(monkeypatch)
    monkeypatch.setenv("BURST_LLM_LIMIT_PER_MIN", "2")
    client = TestClient(app)
    codes = [
        client.post(
            "/api/v1/projects/intake", json={}, headers={**_auth_headers("user-1"), "X-Forwarded-For": f"10.0.0.{i}"}
        ).status_code
        for i in range(3)
    ]
    assert codes == [422, 422, 429]


def test_details_already_given_are_not_asked_for_again() -> None:
    from app.services import extract_intent

    scope = "Coffee shop in a storefront, interior renovation only, "
    for given in ("open 7am to 6pm daily, 5 employees", "from 9 to 5 with a staff of 3", "open 24/7, one employee", "9:00 to 17:00, two workers"):
        assert extract_intent(scope + given).missing_fields == [], given
    for given in ("9-5 weekdays, team of 4", "open Monday to Friday 9 to 5, 2 workers"):
        assert extract_intent(scope + given).missing_fields == [], given
    other = "growing from 10 to 20 seats, a 1-hour fire wall, a 1:12 ramp and staff parking"
    assert extract_intent(scope + other).missing_fields == ["operating hours", "number of employees"]
    assert extract_intent(scope + "on 1200 square feet at 45 Main St").missing_fields == ["operating hours", "number of employees"]


def test_a_provider_that_times_out_is_not_tried_twice_while_a_person_waits(monkeypatch) -> None:
    """Three dead providers and search took about 198 seconds; the web app gives up at 180 (#550)."""
    from app.ai import openai_provider

    calls: list[float] = []

    def dead(*_, timeout, **__):
        calls.append(timeout)
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(openai_provider.httpx, "post", dead)
    monkeypatch.setattr(openai_provider.time, "sleep", lambda _: None)
    for wait, tries in ((openai_provider.QUICK_RETRY_WAIT, 1), (60.0, 2)):
        calls.clear()
        with pytest.raises(RuntimeError, match=f"after {tries} attempts"):
            openai_provider._post_with_retry("https://x.test", {}, {}, 20.0, max_attempts=2, max_retry_wait=wait)
        assert len(calls) == tries


@pytest.mark.parametrize(
    ("text", "use"),
    [
        ("Convert a former restaurant into a daycare.", "general"),
        ("Turn our old pizza restaurant into an art studio.", "general"),
        ("Convert the restaurant into offices.", "general"),
        ("Open a barber shop next to the cafe.", "general"),
        ("Convert an old 2,000 square foot restaurant into a daycare.", "general"),
        ("Change the restaurant to a daycare.", "general"),
        ("Open a shop beside Joe's restaurant.", "general"),
        ("Convert a house into a restaurant.", "food-service"),
        ("Reopen a closed restaurant.", "food-service"),
        ("Change our restaurant to open until 2am.", "food-service"),
        ("Convert the cafe to a larger one.", "food-service"),
        ("Open an old fashioned bakery.", "food-business"),
        ("Reopen a cafe in a former restaurant.", "food-service"),
        ("Open a restaurant near the park.", "food-service"),
        ("Expand our existing restaurant.", "food-service"),
        ("Convert my garage into a bakery.", "home-based-food-business"),
    ],
)
def test_a_neighbor_or_an_old_use_is_not_the_project(text: str, use: str) -> None:
    from app import services
    from app.orchestrator.pipeline_context import PipelineContext
    from app.tools.intake_tool import _intent_result

    context = PipelineContext(project_description=text, combined_description=text, district="unknown")
    assert _intent_result(context, services).inferred_use == use
