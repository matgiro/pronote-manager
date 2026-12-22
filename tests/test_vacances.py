import datetime as dt
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app import fetcher, main, vacances
from app.config import Child, Settings
from app.main import create_app
from app.summary import build_summary
from tests.fakes import FakeClient, subj

D = dt.date
NOEL = D(2026, 12, 22)
URL = "https://0382495f.index-education.net/pronote/parent.html"
FICHE = '{"titre": "Fiche", "matiere": "Maths"}'


class HolidayClient(FakeClient):
    """Pronote pendant les vacances de Noël : tout est la semaine de la rentrée."""

    def homework(self, start, end):
        items = [NS(date=D(2027, 1, 4), subject=subj("FRANCAIS"), description="Lire Candide", done=False),
                 NS(date=D(2027, 1, 8), subject=subj("ANGLAIS LV1"), description="Workbook p. 12", done=False),
                 NS(date=D(2027, 1, 7), subject=subj("MATHEMATIQUES"), description="Contrôle sur Thalès", done=False),
                 NS(date=D(2027, 1, 12), subject=subj("SVT"), description="Trop loin", done=False)]
        return [h for h in items if start <= h.date <= end]

    def lessons(self, start, end):
        mk = lambda day, h, s: NS(id=f"{day}{h}", start=dt.datetime.combine(day, dt.time(h)),
                                  end=dt.datetime.combine(day, dt.time(h + 1)), subject=subj(s), teacher_name="M. X",
                                  classroom="B12", canceled=False, status=None, num=0, test=False)
        items = [mk(D(2027, 1, 4), 9, "HISTOIRE-GEOGRAPHIE"), mk(D(2027, 1, 5), 8, "MATHEMATIQUES"),
                 mk(D(2027, 1, 5), 10, "VIE DE CLASSE")]
        return [l for l in items if start <= l.start.date() <= end]


@pytest.fixture
def settings(tmp_path):
    return Settings(children=[Child(id="lycee", display_name="Clara", pronote_url=URL),
                              Child(id="college", display_name="Lucas", pronote_url=URL, revision=True)],
                    data_dir=tmp_path)


@pytest.fixture
def noel(monkeypatch):
    monkeypatch.setattr(main.Service, "today", lambda self: NOEL)


def test_zones():
    assert vacances.detect_zone(URL) == "A"
    assert vacances.detect_zone("https://0590001a.index-education.net/pronote/parent.html") == "B"
    assert vacances.detect_zone("https://0750001a.index-education.net/pronote/") == "C"
    assert vacances.detect_zone("https://pronote.exemple.fr/") == ""
    deps = [d for v in vacances._DEPARTMENTS.values() for d in v.split()]
    assert len(deps) == len(set(deps)) == 94  # métropole hors Corse


def test_calendar_is_consistent():
    for periods in vacances.CALENDAR.values():
        for a, b in zip(periods, periods[1:]):
            assert a.start < a.back < b.start
        for h in periods:
            assert h.back.weekday() < 5 and (h.bridge or h.start.weekday() == 5)


def test_current_and_next_school_day():
    assert vacances.current("A", D(2026, 12, 18)) is None
    assert vacances.current("A", D(2026, 12, 19)).back == D(2027, 1, 4)
    assert vacances.current("A", D(2027, 1, 3)) and vacances.current("A", D(2027, 1, 4)) is None
    assert vacances.next_school_day("A", D(2026, 12, 18)) == D(2027, 1, 4)
    assert vacances.next_school_day("", D(2026, 12, 18)) == D(2026, 12, 21)
    assert vacances.next_school_day("A", D(2027, 5, 5)) == D(2027, 5, 10)  # pont de l'Ascension
    assert vacances.current("A", D(2027, 5, 7)) is None
    assert vacances.return_week("A", D(2026, 12, 17)) is None
    assert vacances.return_week("A", D(2026, 12, 18)) == (D(2027, 1, 4), D(2027, 1, 10))
    assert vacances.current("A", D(2027, 2, 15)) and not vacances.current("B", D(2027, 2, 15))


@pytest.mark.parametrize("today", [D(2026, 12, 18), D(2026, 12, 19), NOEL, D(2027, 1, 3)])
def test_fetch_return_week(settings, today):
    data = fetcher.fetch_child(settings.children[0], settings, today=today, client_factory=lambda c: HolidayClient(today))
    assert [h["date"] for h in data["homework"]][:3] == ["2027-01-04", "2027-01-07", "2027-01-08"]
    assert len(data["lessons"]) == 3 and "2027-01-07|mathematiques" in [t["key"] for t in data["tests"]]


def test_fetch_survives_closed_next_year(settings):
    class Closed(HolidayClient):
        def homework(self, start, end):
            if end > D(2026, 12, 31) + dt.timedelta(days=9):
                raise ValueError("semaine inconnue")
            return super().homework(start, end)
    settings.tests_days = 7
    data = fetcher.fetch_child(settings.children[0], settings, today=D(2026, 12, 19), client_factory=lambda c: Closed(NOEL))
    assert data["homework"] == [] and data["lessons"]


def test_summary_in_holidays(settings):
    data = fetcher.fetch_child(settings.children[0], settings, today=NOEL, client_factory=lambda c: HolidayClient(NOEL))
    text = build_summary({"children": {"lycee": data}}, NOEL, {"lycee": "A"}, {"lycee": ["Français", "SVT"]})
    assert "pour lundi 04/01" in text and "Vacances de Noël : reprise lundi 04/01" in text
    assert "vendredi 08/01 · ANGLAIS LV1 : Workbook p. 12" in text
    assert "Révisions à faire : Français, SVT" in text
    assert "jeudi 07/01 : MATHEMATIQUES" in text


def test_pages_and_revisions(settings, noel):
    asked = []

    def ask(prompt, **kwargs):
        asked.append(prompt)
        if "Fais une fiche de révision en français" in prompt:
            return "résumé"
        if "LA fiche de révision" in prompt:
            return FICHE
        raise RuntimeError("pas d'exercices dans ce test")

    app = create_app(settings, client_factory=lambda c: HolidayClient(NOEL), start_scheduler=False, ask=ask, background=False)
    app.state.service.ask = lambda *a, **k: "ok"
    lib = app.state.service.revision["college"].library
    for i, (subject, day) in enumerate([("ANGLAIS LV1", D(2026, 12, 1)), ("FRANCAIS", D(2026, 11, 20)),
                                        ("HISTOIRE-GEOGRAPHIE", D(2026, 12, 10)), ("SVT", D(2026, 10, 1))]):
        lib.add_text(subject=subject, date=day, title=f"Cours {i}", text=f"Texte du cours {subject} " * 6)
    with TestClient(app) as client:
        client.post("/refresh")
        for url in ("/enfant/lycee", "/enfant/college", "/eleve/college"):
            page = client.get(url).text
            assert "Devoirs de la semaine de la rentrée" in page and "Reprise lundi 4 janvier" in page
            assert "Lire Candide" in page and "Workbook p. 12" in page and "Trop loin" not in page
            assert "Vacances de Noël" in page
            assert "Interro jeudi 07/01" in page and "Vie de classe" not in page.split("Révisions, par jour")[1].split('id="p-')[0]
        assert "3 devoirs pour la semaine de la rentrée" in client.get("/").text

        fiches = [p for p in asked if "LA fiche de révision" in p]
        assert len(fiches) == 3  # l'interro de la rentrée, puis 2 matières par passage
        assert "interrogation de MATHEMATIQUES" in fiches[0] and "révisions des vacances de Noël" in fiches[1]
        client.post("/refresh")
        fiches = [p for p in asked if "LA fiche de révision" in p]
        assert len(fiches) == 4 and not any("SVT" in p for p in fiches)  # cours d'avant la Toussaint : pas repris
        client.post("/refresh")
        assert len([p for p in asked if "LA fiche de révision" in p]) == 4  # rien n'est refait

        key = "2027-01-04|vacances|francais"
        assert "Rentrée" in client.get("/revision/college/fiche", params={"key": key}).text
        assert client.post("/revision/college/questions", params={"key": key}, follow_redirects=False).status_code == 303
        assert "Français" in client.get("/summary").text.split("Lucas")[1].split("Révisions à faire")[1]
        client.post("/vacances/college/revu", params={"key": key})
        assert "Français" not in client.get("/summary").text.split("Lucas")[1].split("Révisions à faire")[1].split("\n")[0]
        assert "1/" in client.get("/enfant/college").text.split("Révisions, par jour")[1][:120]
        client.post("/vacances/college/revu", params={"key": key, "undo": "1"})

        assert "zone A" in client.get("/settings").text
        assert client.post("/api/vacances", json={"zone": "Z"}).status_code == 400
        assert client.post("/api/vacances", json={"zone": "aucune"}).status_code == 200
        assert "Devoirs de la semaine de la rentrée" not in client.get("/enfant/lycee").text
    again = Settings(children=settings.children, data_dir=settings.data_dir)
    vacances.ZoneStore(settings.data_dir).apply(again)
    assert again.zone == "aucune"


def test_revisions_grouped_by_first_lesson(settings):
    data = fetcher.fetch_child(settings.children[0], settings, today=NOEL, client_factory=lambda c: HolidayClient(NOEL))
    data["lessons"].append({**data["lessons"][0], "subject": "SVT", "start": "2027-01-04T08:00:00"})
    holiday = vacances.current("A", NOEL)
    rows = [(r["day"], r["subject"]) for r in vacances.program(data, holiday, None, [])]
    assert rows[:3] == [("2027-01-04", "SVT"), ("2027-01-04", "HISTOIRE-GEOGRAPHIE"), ("2027-01-05", "MATHEMATIQUES")]
    assert all(day == "" for day, _ in rows[3:]) and ("", "FRANCAIS") in rows


def test_back_to_normal_after_holidays(settings, monkeypatch):
    monkeypatch.setattr(main.Service, "today", lambda self: D(2027, 1, 4))
    app = create_app(settings, client_factory=lambda c: HolidayClient(D(2027, 1, 4)), start_scheduler=False,
                     ask=lambda *a, **k: "x", background=False)
    app.state.service.ask = lambda *a, **k: "ok"
    with TestClient(app) as client:
        client.post("/refresh")
        page = client.get("/enfant/lycee").text
        assert "semaine de la rentrée" not in page and "Pour aujourd'hui · lundi 04/01" in page.replace("&#39;", "'")
