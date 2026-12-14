"""The scheduled rescrape rebuilds each pack's own URLs, or refresh can't pair sections (#266)."""
from __future__ import annotations

import importlib.util
import json
from datetime import date
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rescrape_due_packs.py"
_spec = importlib.util.spec_from_file_location("rescrape_due_packs", _SCRIPT)
rescrape = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rescrape)


def test_every_due_pack_scrapes_with_its_own_slug_product_and_code() -> None:
    due = rescrape.due_packs(0, date(2100, 1, 1))  # every live Municode pack
    assert len(due) >= 20
    for _, manifest, provenance in due:
        args = rescrape.scrape_args(manifest, provenance, Path("/out"), None)
        flag = lambda name: args[args.index(name) + 1]  # noqa: E731
        # URLs are https://library.municode.com/{state}/{city_slug}/codes/{code_slug}?nodeId=...
        url = next(
            s["url"] for s in json.loads(manifest.read_text(encoding="utf-8"))["sources"]
            if "library.municode.com" in s.get("url", "") and "nodeId=" in s["url"]
        )
        state, city_slug, _, code_slug = url.split("?")[0].split("/")[3:7]
        assert (flag("--state"), flag("--city"), flag("--jurisdiction-id")) == (
            state.upper(), city_slug, manifest.parent.name,
        )
        assert flag("--product-id") == str(provenance["product_id"])
        assert (flag("--code-slug") if "--code-slug" in args else "code_of_ordinances") == code_slug, manifest
