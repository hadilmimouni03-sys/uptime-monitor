import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app import main, safe_http

client = TestClient(main.app)

PUBLIC_IP = "93.184.215.14"
DOWN_IP = "93.184.215.15"
FAKE_DNS = {}


def default_dns():
    return {
        "example.com": [PUBLIC_IP],
        "down.example.com": [DOWN_IP],
        "localhost": ["127.0.0.1"],
        "internal.example.com": ["10.0.0.5"],
        "mapped.example.com": ["::ffff:127.0.0.1"],
        "mixed.example.com": [PUBLIC_IP, "192.168.1.10"],
    }


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    FAKE_DNS.clear()
    FAKE_DNS.update(default_dns())

    def getaddrinfo(host, *_args, **_kwargs):
        if host not in FAKE_DNS:
            raise safe_http.socket.gaierror("unknown host")
        return [(None, None, None, "", (ip, 0)) for ip in FAKE_DNS[host]]

    monkeypatch.setattr(safe_http.socket, "getaddrinfo", getaddrinfo)
    main.monitors.clear()


def create(name="Example", url="https://example.com"):
    return client.post("/monitors", json={"name": name, "url": url})


def test_health():
    assert client.get("/health").json() == {"status": "ok"}


def test_security_headers():
    headers = client.get("/health").headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cross-Origin-Resource-Policy"] == "same-origin"


def test_create_and_list():
    res = create()
    assert res.status_code == 201
    body = res.json()
    assert body["name"] == "Example"
    assert body["last_check"] is None
    assert [m["id"] for m in client.get("/monitors").json()] == [body["id"]]


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000",
        "http://internal.example.com",
        "http://169.254.169.254",
        "http://[::1]",
        "http://mapped.example.com",
        "http://mixed.example.com",
        "http://nope.invalid",
    ],
)
def test_rejects_non_public_targets(url):
    res = create(url=url)
    assert res.status_code == 400


def test_rejects_invalid_payload():
    assert create(name="", url="not-a-url").status_code == 422


def test_get_unknown_monitor():
    assert client.get("/monitors/999").status_code == 404


@respx.mock
def test_check_up():
    respx.get(f"https://{PUBLIC_IP}/").mock(return_value=httpx.Response(200))
    monitor_id = create().json()["id"]
    res = client.post(f"/monitors/{monitor_id}/check")
    assert res.status_code == 200
    assert res.json()["up"] is True
    assert res.json()["status_code"] == 200
    detail = client.get(f"/monitors/{monitor_id}").json()
    assert len(detail["history"]) == 1
    assert detail["last_check"]["up"] is True


@respx.mock
def test_check_connects_to_validated_ip_with_original_host():
    route = respx.get(f"https://{PUBLIC_IP}:8443/status").mock(return_value=httpx.Response(200))
    monitor_id = create(url="https://example.com:8443/status").json()["id"]
    client.post(f"/monitors/{monitor_id}/check")
    request = route.calls.last.request
    assert request.headers["host"] == "example.com:8443"
    assert request.extensions["sni_hostname"] == "example.com"


@respx.mock
def test_check_blocks_dns_rebinding():
    route = respx.get(url__regex=r".*").mock(return_value=httpx.Response(200))
    monitor_id = create().json()["id"]
    FAKE_DNS["example.com"] = ["127.0.0.1"]
    res = client.post(f"/monitors/{monitor_id}/check")
    assert res.status_code == 400
    assert not route.called


@respx.mock
def test_check_server_error_marks_down():
    respx.get(f"https://{DOWN_IP}/").mock(return_value=httpx.Response(503))
    monitor_id = create(url="https://down.example.com").json()["id"]
    body = client.post(f"/monitors/{monitor_id}/check").json()
    assert body["up"] is False
    assert body["status_code"] == 503


@respx.mock
def test_check_timeout_marks_down():
    respx.get(f"https://{PUBLIC_IP}/").mock(side_effect=httpx.ConnectTimeout("timeout"))
    monitor_id = create().json()["id"]
    body = client.post(f"/monitors/{monitor_id}/check").json()
    assert body["up"] is False
    assert body["error"] == "ConnectTimeout"


@respx.mock
def test_history_is_capped():
    respx.get(f"https://{PUBLIC_IP}/").mock(return_value=httpx.Response(200))
    monitor_id = create().json()["id"]
    for _ in range(main.HISTORY_SIZE + 5):
        client.post(f"/monitors/{monitor_id}/check")
    assert len(client.get(f"/monitors/{monitor_id}").json()["history"]) == main.HISTORY_SIZE


@respx.mock
def test_delete_monitor():
    respx.get(f"https://{PUBLIC_IP}/").mock(return_value=httpx.Response(200))
    monitor_id = create().json()["id"]
    client.post(f"/monitors/{monitor_id}/check")
    assert client.delete(f"/monitors/{monitor_id}").status_code == 204
    assert client.get(f"/monitors/{monitor_id}").status_code == 404
    assert client.delete(f"/monitors/{monitor_id}").status_code == 404


@respx.mock
def test_metrics_endpoint():
    respx.get(f"https://{PUBLIC_IP}/").mock(return_value=httpx.Response(200))
    monitor_id = create().json()["id"]
    client.post(f"/monitors/{monitor_id}/check")
    text = client.get("/metrics").text
    assert "http_requests_total" in text
    assert f'monitor_up{{id="{monitor_id}",name="Example"}} 1.0' in text
