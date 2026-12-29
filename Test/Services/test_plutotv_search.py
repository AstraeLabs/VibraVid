import pytest
from curl_cffi.requests.headers import Headers

from VibraVid.services.plutotv import client


class _Response:
    def raise_for_status(self):
        pass

    def json(self):
        return {"data": {"searchVODContent": {"data": []}}}


@pytest.mark.parametrize(
    ("query", "encoded"),
    [("star", "star"), ("star trek", "star%20trek"), ("città", "citt%C3%A0"), ("日本", "%E6%97%A5%E6%9C%AC")],
)
def test_hub_search_sends_ascii_headers(monkeypatch, query, encoded):
    sent = {}

    class _Client:
        def get(self, url):
            return _Response()

    def fake_create_client(headers):
        sent["headers"] = headers
        return _Client()

    monkeypatch.setattr(client, "create_client", fake_create_client)
    monkeypatch.setattr(client, "get_persisted_hash", lambda operation: "hash")

    assert client.hub_search(query) == []
    assert sent["headers"]["request-source"] == f"search-vod-content-{encoded}"
    assert sent["headers"]["Referer"].endswith(f"?term={encoded}")
    # curl_cffi decodes every header here while preparing the request.
    assert Headers(sent["headers"]).multi_items()
