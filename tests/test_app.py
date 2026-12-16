from fastapi.testclient import TestClient

from app.main import app


def test_application_is_configured() -> None:
    assert app.title == "POS"
    assert {route.path for route in app.routes} >= {"/", "/health"}


def test_welcome_page_renders_frontend() -> None:
    with TestClient(app) as client:
        response = client.get("/")

    assert response.status_code == 200
    assert "POS is ready" in response.text
    assert 'href="/health"' in response.text


def test_health_endpoint() -> None:
    with TestClient(app) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_static_stylesheet_is_served() -> None:
    with TestClient(app) as client:
        response = client.get("/static/css/site.css")

    assert response.status_code == 200
    assert "font-family" in response.text
