import httpx
import pytest

from digest import fetch


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://192.168.1.1/",
                                  "http://[::1]/", "file:///etc/passwd"])
def test_private_addresses_refused(url):
    with pytest.raises(fetch.FetchError):
        fetch.get(url)


def test_redirect_to_private_address_refused(monkeypatch):
    def redirect(request):
        assert request.url.host == "8.8.8.8"
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/"})
    monkeypatch.setattr(fetch, "client", httpx.Client(transport=httpx.MockTransport(redirect)))
    with pytest.raises(fetch.FetchError):
        fetch.get("https://8.8.8.8/")
