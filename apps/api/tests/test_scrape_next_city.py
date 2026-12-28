"""The daily new-city job tries each queued city once and stops at the first clean draft (#272)."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
sys.path.insert(0, str(_SCRIPTS))
_spec = importlib.util.spec_from_file_location("scrape_next_city", _SCRIPTS / "scrape_next_city.py")
job = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(job)


def test_queue_parses_and_ids_are_unique() -> None:
    from batch_scrape import parse_city_list

    entries = parse_city_list(job.QUEUE)
    ids = [e["jurisdiction_id"] for e in entries]
    assert len(ids) == len(set(ids)) and all(i.endswith(("-va", "-tn")) for i in ids)


def test_moves_past_a_failed_city_and_never_retries_it(tmp_path, monkeypatch) -> None:
    queue = tmp_path / "queue.json"
    queue.write_text(json.dumps([
        {"city": c, "state": "VA", "jurisdiction_id": f"{c}-va"} for c in ("covered", "nope", "good", "later")
    ]))
    monkeypatch.setattr(job, "QUEUE", queue)
    monkeypatch.setattr(job, "covered_ids", lambda: {"covered-va"})
    calls = []

    def fake_batch(entries, output_root):
        jid = entries[0]["jurisdiction_id"]
        calls.append(jid)
        ok = jid == "good-va"
        city = SimpleNamespace(jurisdiction_id=jid, status=job.SCRAPE_OK if ok else "blocked", validation_ok=ok,
                               section_count=9 if ok else 0, error_detail="" if ok else "not on municode",
                               validation_warnings=0, output_path="x")
        return SimpleNamespace(cities=[city])

    monkeypatch.setattr(job, "run_batch", fake_batch)
    monkeypatch.setattr(job, "looks_like_zoning", lambda manifest: True)
    monkeypatch.setattr(job, "missing_sections", lambda manifest: "")
    ledger = tmp_path / "ledger.jsonl"
    argv = ["--ledger", str(ledger), "--output-root", str(tmp_path)]
    sent = []
    monkeypatch.setattr(job, "notify", lambda title, body: sent.append((title, body)))

    assert job.main(argv) == 0
    assert calls == ["nope-va", "good-va"]
    assert job.main(argv) == 1  # "later" is tried next; the faked scrape fails it
    assert calls == ["nope-va", "good-va", "later-va"]
    assert job.main(argv) == 0  # queue exhausted
    assert len(ledger.read_text().splitlines()) == 3
    assert [title for title, _ in sent] == ["New city scraped: good, VA", "New-city scrape failed: later"]
    assert "not on municode" in sent[0][1] and "not on municode" in sent[1][1]  # the owner is told why


@pytest.mark.parametrize("key", ["pdf_only_sections", "unparsed_sections"])
def test_a_draft_missing_sections_is_not_clean(tmp_path, monkeypatch, key) -> None:
    """Chattanooga's downtown code exists only as a PDF (#286) and Culpeper's 4A-2 style
    numbers didn't parse (#366); both scrapes looked clean."""
    queue, manifest = tmp_path / "queue.json", tmp_path / "manifest.json"
    queue.write_text(json.dumps([{"city": "pdf", "state": "TN", "jurisdiction_id": "pdf-tn"}]))
    manifest.write_text(json.dumps({"scrape_provenance": {key: ["ARTICLE VI. - DOWNTOWN"]}}))
    city = SimpleNamespace(jurisdiction_id="pdf-tn", status=job.SCRAPE_OK, validation_ok=True, section_count=9,
                           error_detail="", validation_warnings=0, output_path=str(manifest))
    sent = []
    monkeypatch.setattr(job, "QUEUE", queue)
    monkeypatch.setattr(job, "covered_ids", set)
    monkeypatch.setattr(job, "run_batch", lambda entries, output_root: SimpleNamespace(cities=[city]))
    monkeypatch.setattr(job, "looks_like_zoning", lambda manifest: True)
    monkeypatch.setattr(job, "notify", lambda title, body: sent.append(body))

    assert job.main(["--ledger", str(tmp_path / "ledger.jsonl"), "--output-root", str(tmp_path)]) == 1
    assert "incomplete" in sent[0] and "ARTICLE VI. - DOWNTOWN" in sent[0]


def test_every_live_pack_looks_like_zoning() -> None:
    packs = sorted((job.ROOT / "apps" / "api" / "app" / "data" / "source_packs").glob("*/*/manifest.json"))
    assert len(packs) >= 30
    assert [p.parent.name for p in packs if not job.looks_like_zoning(p)] == []


def test_a_charter_does_not_look_like_zoning(tmp_path) -> None:
    def pack(text: str):
        path = tmp_path / "manifest.json"
        path.write_text(json.dumps({"sources": [{"full_text": text * 2000}] * 20}), encoding="utf-8")
        return path

    assert not job.looks_like_zoning(pack("The board of supervisors shall appoint a clerk. "))
    assert job.looks_like_zoning(pack("Uses allowed in the commercial zones. "))
