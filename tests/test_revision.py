import datetime as dt
from types import SimpleNamespace as NS

import pytest
from fastapi.testclient import TestClient

from app import revision
from app.config import Child, Settings
from app.main import create_app
from app.revision import CourseLibrary, RevisionService, find_tests, harvest_courses, mentions_test
from tests.fakes import PDF, FakeClient, subj

TODAY = dt.date(2026, 12, 15)  # un mardi


@pytest.fixture
def settings(tmp_path):
    return Settings(
        children=[
            Child(id="lycee", display_name="Fille", pronote_url="https://x/pronote/parent.html"),
            Child(id="college", display_name="Lucas", pronote_url="https://y/pronote/parent.html", revision=True),
        ],
        data_dir=tmp_path,
        public_url="http://casa:8085",
    )


def test_mentions_test():
    assert mentions_test("Interro sur le chapitre 3")
    assert mentions_test("Contrôle de maths")
    assert mentions_test("Préparer le DS de vendredi")
    assert mentions_test("évaluation des acquis")
    assert not mentions_test("Lire les pages 12 à 15")
    assert not mentions_test("faire les exercices ds le livre")


def test_find_tests():
    tests = find_tests(FakeClient(TODAY), TODAY, 21)
    assert [(t["date"], t["subject"]) for t in tests] == [
        ("2026-12-16", "Physique"),        # cours marqué devoir surveillé
        ("2026-12-21", "Mathématiques"),   # « Interro » dans le travail à faire
    ]
    assert "suites" in tests[1]["description"]


def lesson_content(files):
    return NS(title="Chapitre 4 : les suites", description="Cours + exercices", files=files)


def test_harvest_courses(tmp_path):
    client = FakeClient(TODAY)
    lessons_week = [NS(id="C1", start=dt.datetime(2026, 12, 14, 8), subject=subj("Mathématiques"))]
    client.lessons = lambda a, b: lessons_week
    files = [NS(type=1, name="cours suites.pdf", data=PDF + b"1"),
             NS(type=0, name="https://exemple.fr", data=b""),            # lien : ignoré
             NS(type=1, name="photo.jpg", data=b"jpeg")]                  # pas un PDF
    lib = CourseLibrary(tmp_path, "college")
    added = harvest_courses(client, lib, TODAY, 7, week_contents=lambda c, w: {"C1": lesson_content(files)})
    assert added == 2  # le PDF du cours + la fiche jointe au devoir
    assert harvest_courses(client, lib, TODAY, 7, week_contents=lambda c, w: {"C1": lesson_content(files)}) == 0
    maths = lib.for_subject("MATHEMATIQUES")
    assert {f["name"] for f in maths} == {"cours suites.pdf", "fiche-suites.pdf"}
    assert (tmp_path / "courses/college/mathematiques/2026-12-14_cours_suites.pdf").exists()


def test_process_summaries_questions_and_notifications(settings, monkeypatch):
    monkeypatch.setattr(revision, "pdf_text", lambda p: "Une suite arithmétique… " * 20)
    calls, sent = [], []

    def ask(prompt, **kw):
        calls.append(prompt)
        return "## Fiche\n- point clé" if "fiche de révision" in prompt else "## Interro blanche\n1. Question ?"

    rev = RevisionService(settings, settings.children[1], lambda t, x: sent.append((t, x)), ask=ask)
    rev.library.add(subject="Mathématiques", date=dt.date(2026, 12, 10), name="suites.pdf", content=PDF)
    tests = find_tests(FakeClient(TODAY), TODAY, 21)

    rev.process(tests, TODAY)
    assert sent[0][0] == "Lucas : 2 nouvelles interros"
    assert "http://casa:8085/revision/college" in sent[0][1]
    assert rev.library.files()[0]["summary"].startswith("## Fiche")
    # les deux interros sont à moins de 4 jours ? Physique (demain) oui, Maths (6 jours) non
    assert [t for t, _ in sent[1:]] == ["Lucas : interro blanche de Physique prête"]
    assert rev.questions_text(tests[0]["key"]).startswith("## Interro blanche")
    assert rev.questions_text(tests[1]["key"]) is None

    # Le lendemain du passage suivant : rien de nouveau à notifier ni à résumer
    n = len(calls)
    rev.process(tests, TODAY)
    assert len(sent) == 2 and len(calls) == n

    # Trois jours plus tard, l'interro de maths entre dans la fenêtre : le résumé sert de base
    rev.process(tests, TODAY + dt.timedelta(days=3))
    assert "## Fiche" in calls[-1] and "suites" in calls[-1]
    assert sent[-1][0] == "Lucas : interro blanche de Mathématiques prête"


def test_revision_page(settings, monkeypatch):
    monkeypatch.setattr(revision, "pdf_text", lambda p: "texte du cours " * 30)
    ask = lambda prompt, **kw: "**Fiche** de cours" if "fiche de révision" in prompt else "# Questions <script>x</script>"
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        home = client.get("/").text
        assert "Interros à venir" in home
        assert "/revision/college" in client.get("/enfant/college").text
        assert "/revision/lycee" not in client.get("/enfant/lycee").text
        page = client.get("/revision/college").text
        assert "Physique" in page and "fiche-suites.pdf" in page
        assert "<strong>Fiche</strong>" in page
        assert "<script>" not in page  # HTML de la réponse neutralisé
        key = app.state.service.revision["college"].library.files()[0]["key"]
        pdf = client.get(f"/revision/college/pdf/{key}")
        assert pdf.status_code == 200 and pdf.content == PDF
        assert client.get("/revision/lycee").status_code == 404
        assert "Interros à venir" in client.get("/summary").text
