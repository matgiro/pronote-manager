import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app import fetcher
from app.config import Child, Settings
from app.main import create_app
from app.summary import build_summary, next_school_day
from tests.fakes import FakeClient

TODAY = dt.date(2026, 12, 15)  # un mardi


@pytest.fixture
def settings(tmp_path):
    return Settings(
        children=[
            Child(id="lycee", display_name="Fils", pronote_url="https://x/pronote/parent.html"),
            Child(id="college", display_name="Fille", pronote_url="https://y/pronote/parent.html"),
        ],
        data_dir=tmp_path,
    )


def test_fetch_child(settings):
    data = fetcher.fetch_child(settings.children[0], settings, today=TODAY,
                               client_factory=lambda c: FakeClient(TODAY))
    assert [g["subject"] for g in data["grades"]] == ["Mathématiques"]  # récente, dédoublonnée
    assert data["grades"][0]["value_20"] == 15.0
    assert len(data["homework"]) == 3
    assert [l["subject"] for l in data["lessons"]] == ["Maths", "Physique", "EPS"]
    assert data["unread_messages"] == 2


def test_summary(settings):
    child = fetcher.fetch_child(settings.children[0], settings, today=TODAY,
                                client_factory=lambda c: FakeClient(TODAY))
    text = build_summary({"children": {"lycee": child}, "errors": {}}, TODAY)
    assert "mercredi 16/12" in text
    assert "Français : Lire le chapitre 3" in text
    assert "Histoire" not in text  # devoir déjà fait
    assert "Mathématiques : 15/20" in text
    assert "EPS : Prof. absent" in text
    assert "2 message(s)" in text


def test_next_school_day():
    assert next_school_day(dt.date(2026, 12, 18)) == dt.date(2026, 12, 21)  # vendredi -> lundi


def test_dashboard_and_errors(settings):
    def factory(child):
        if child.id == "college":
            raise RuntimeError("Connexion Pronote refusée")
        return FakeClient(dt.date.today())

    app = create_app(settings, client_factory=factory, start_scheduler=False)
    with TestClient(app) as client:
        assert client.post("/refresh", follow_redirects=False).status_code == 303
        page = client.get("/").text
        assert "Fils" in page and "Physique" in page
        assert "Connexion Pronote refusée" in page
        snap = client.get("/api/data").json()
        assert "lycee" in snap["children"] and "college" in snap["errors"]
        assert "Fils" in client.get("/summary").text
