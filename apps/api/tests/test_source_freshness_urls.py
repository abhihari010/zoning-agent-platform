import io
import sys
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import check_source_freshness as freshness  # noqa: E402


def test_only_a_get_can_call_a_link_dead(monkeypatch) -> None:
    """Charlottesville's server answers HEAD with 404 for a PDF that GET serves (#285)."""

    def urlopen(request, timeout):
        if request.get_method() == "HEAD" or "gone" in request.full_url:
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
        response = io.BytesIO()
        response.status = 200
        return response

    monkeypatch.setattr(freshness.urllib.request, "urlopen", urlopen)

    assert freshness._url_reachable("https://example.test/code.pdf", 1)
    assert not freshness._url_reachable("https://example.test/gone", 1)
