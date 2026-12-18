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


def raw_item(subject, date, contents, travail=()):
    """Élément du cahier de textes tel que Pronote le renvoie (simplifié)."""
    pj = lambda files: {"_T": 24, "V": [{"N": n, "L": n, "G": g} for n, g in files]}
    return {
        "Matiere": {"V": {"L": subject}}, "Date": {"V": date},
        "listeContenus": {"V": [{"L": title, "ListePieceJointe": pj(files)} for title, files in contents]},
        "ListeTravailAFaire": {"V": [{"ListePieceJointe": pj(travail)}]},
    }


FILES = {"WS2": PDF + b"ws2", "WS3": PDF + b"ws3", "WS4.PDF": PDF + b"ws4", "photo.jpg": b"jpeg",
         "Cours suites.pdf": PDF + b"suites", "fiche-suites.pdf": PDF}


def test_harvest_courses(tmp_path):
    client = FakeClient(TODAY)
    client.start_day = dt.datetime(2026, 9, 1)
    weeks = []

    def week_items(c, week):
        weeks.append(week)
        if week != 1:
            return []
        return [
            raw_item("ANGLAIS LV1", "08/12/2026 10:00:00",
                     [("Unit 3 - worksheets", [("WS2", 1), ("WS3", 1)]),       # 2e contenu ignoré avant
                      ("Correction", [("WS4.PDF", 1), ("https://youtu.be/x", 0)])],
                     travail=[("photo.jpg", 1)]),
            raw_item("MATHEMATIQUES", "09/12/2026 08:00:00", [("Suites", [("Cours suites.pdf", 1)])]),
        ]

    downloads = []

    def download(c, att):
        downloads.append(att.name)
        return FILES[att.name]

    make = lambda c, raw: NS(id=raw["N"], name=raw["L"], type=raw["G"], url=raw["L"])
    lib = CourseLibrary(tmp_path, "college")
    client.get_week = lambda d: 1 if d >= dt.date(2026, 12, 7) else 0
    added = harvest_courses(client, lib, TODAY, 0, week_items=week_items, make_attachment=make, download=download)
    assert added == 5  # WS2, WS3, WS4, le cours de maths et la fiche jointe au devoir
    assert len(weeks) == 16  # toutes les semaines depuis la rentrée
    english = lib.for_subject("Anglais LV1")
    assert sorted(f["name"] for f in english) == ["WS2", "WS3", "WS4.PDF"]
    assert (tmp_path / "courses/college/anglais-lv1/2026-12-08_WS2.pdf").exists()
    assert lib.data["seen"]["photo.jpg|photo.jpg"]["status"] == "pas un PDF"

    # Second passage : seules les 3 dernières semaines sont redemandées, rien n'est retéléchargé
    weeks.clear(); downloads.clear()
    assert harvest_courses(client, lib, TODAY, 0, week_items=week_items, make_attachment=make, download=download) == 0
    assert len(weeks) == 3 and downloads == []


def test_written_course_text(tmp_path, settings):
    """Le prof d'histoire n'envoie pas de PDF : il écrit le cours dans le cahier de textes."""
    client = FakeClient(TODAY)
    client.get_week = lambda d: 1
    text = "<p>La Révolution française commence en 1789.</p><ul><li>Prise de la Bastille le 14 juillet</li>" \
           "<li>Déclaration des droits de l'homme en août</li></ul>"
    item = {"Matiere": {"V": {"L": "HISTOIRE-GEOGRAPHIE"}}, "Date": {"V": "10/12/2026 14:00:00"},
            "listeContenus": {"V": [{"L": "La Révolution", "descriptif": {"_T": 21, "V": text}},
                                    {"L": "Exercice", "descriptif": {"_T": 21, "V": "<p>voir livre</p>"}}]}}
    lib = CourseLibrary(tmp_path, "college")
    added = harvest_courses(client, lib, TODAY, 7, week_items=lambda c, w: [item], make_attachment=None, download=None)
    assert added == 2  # le cours d'histoire + la fiche jointe au devoir de maths ; « voir livre » est trop court
    assert len(lib.for_subject("Histoire-géographie")) == 1
    entry = lib.for_subject("Histoire-géographie")[0]
    assert entry["kind"] == "texte" and entry["name"] == "La Révolution"
    assert "Prise de la Bastille" in lib.path_of(entry).read_text(encoding="utf-8")
    assert harvest_courses(client, lib, TODAY, 7, week_items=lambda c, w: [item]) == 0  # pas de doublon

    prompts = []
    rev = RevisionService(settings, settings.children[1], lambda t, x: None,
                          ask=lambda prompt, **kw: prompts.append(prompt) or "## Fiche")
    rev.library = lib
    assert rev.summarize_pending() == 2
    assert any("Prise de la Bastille" in p for p in prompts), prompts


def training_json(n_qcm=10):
    import json
    return json.dumps({
        "qcm": [{"question": f"Q{i}", "choix": ["a", "b", "c", "d"], "reponse": i % 4, "explication": f"car {i}"}
                for i in range(n_qcm)],
        "trous_choix": [{"phrase": f"Phrase {i} : le ___ est bleu.", "choix": ["ciel", "mur", "sol"], "reponse": "ciel"}
                        for i in range(10)],
        "trous_libres": [{"phrase": "Le livre sacré de l'Islam est le ___.", "reponses": ["Coran"], "indice": "un mot"}
                         for _ in range(10)],
        "redaction": [{"question": f"Pourquoi {i} ?", "elements": ["idée"], "exemple": "Parce que c'est ainsi."}
                      for i in range(5)],
    })


def fake_ask(calls=None):
    def ask(prompt, **kw):
        if calls is not None:
            calls.append(prompt)
        if "Fais LA fiche" in prompt:
            return FICHE
        if "Prépare un entraînement" in prompt:
            return training_json()
        return "## Fiche\n- point clé"
    return ask


def test_process_summaries_questions_and_notifications(settings, monkeypatch):
    monkeypatch.setattr(revision, "pdf_text", lambda p: "Une suite arithmétique… " * 20)
    calls, sent = [], []
    ask = fake_ask(calls)

    rev = RevisionService(settings, settings.children[1], lambda t, x: sent.append((t, x)), ask=ask)
    rev.library.add(subject="Mathématiques", date=dt.date(2026, 12, 10), name="suites.pdf", content=PDF)
    tests = find_tests(FakeClient(TODAY), TODAY, 21)

    rev.process(tests, TODAY)
    assert sent[0][0] == "Lucas : 2 nouvelles interros"
    assert "http://casa:8085/revision/college" in sent[0][1]
    assert rev.library.files()[0]["summary"].startswith("## Fiche")
    # les deux interros sont à moins de 4 jours ? Physique (demain) oui, Maths (6 jours) non
    assert [t for t, _ in sent[1:]] == ["Lucas : fiche et exercices de Physique prêts"]
    assert len(rev.training(tests[0]["key"])["qcm"]) == 10 and rev.fiche(tests[0]["key"])
    assert rev.training(tests[1]["key"]) is None

    # Le lendemain du passage suivant : rien de nouveau à notifier ni à résumer
    n = len(calls)
    rev.process(tests, TODAY)
    assert len(sent) == 2 and len(calls) == n

    # Trois jours plus tard, l'interro de maths entre dans la fenêtre : le résumé sert de base
    rev.process(tests, TODAY + dt.timedelta(days=3))
    assert "## Fiche" in calls[-1] and "suites" in calls[-1]
    assert sent[-1][0] == "Lucas : fiche et exercices de Mathématiques prêts"


def test_revision_page(settings, monkeypatch):
    monkeypatch.setattr(revision, "pdf_text", lambda p: "texte du cours " * 30)
    ask = lambda prompt, **kw: "**Fiche** de cours" if "fiche de révision" in prompt else "# Questions <script>x</script>"
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        home = client.get("/").text
        assert "📝 Interros" in home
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


def _jpeg(size=(40, 30)) -> bytes:
    import io
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, "JPEG")
    return out.getvalue()


def test_images_from_courses(tmp_path):
    """Les images jointes au cahier de textes (schémas, cartes…) sont des supports de cours."""
    client = FakeClient(TODAY)
    client.get_week = lambda d: 1
    item = raw_item("HISTOIRE-GEOGRAPHIE", "10/12/2026 14:00:00", [("Carte de l'Europe", [("carte", 1)])])
    lib = CourseLibrary(tmp_path, "college")
    lib.data["seen"] = {"carte|carte": {"status": "pas un PDF"}}  # déjà vue avant la v4
    lib.data["version"] = 3
    lib.save()
    lib = CourseLibrary(tmp_path, "college")  # passage en v4 : l'image est réexaminée
    assert "carte|carte" not in lib.data["seen"]
    added = harvest_courses(client, lib, TODAY, 7, week_items=lambda c, w: [item],
                            make_attachment=lambda c, raw: NS(id=raw["N"], name=raw["L"], type=1, url=""),
                            download=lambda c, att: _jpeg() if att.name == "carte" else PDF)
    entry = next(f for f in lib.for_subject("Histoire-géographie"))
    assert added >= 1 and entry["kind"] == "image" and entry["path"].endswith(".jpg")


def test_photo_for_test(settings):
    """Photo d'un cours prise au téléphone : résumée en lisant l'image, puis utilisée pour l'interro."""
    calls = []

    def ask(prompt, **kw):
        calls.append((prompt, kw))
        return "## Fiche photo\n- Bastille" if "fiche de révision" in prompt else "## Interro blanche"

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        rev = app.state.service.revision["college"]
        test = client.get("/api/data").json()["children"]["college"]["tests"][0]
        page = client.get("/enfant/college").text
        assert "Ajouter une photo du cours" in page and 'capture="environment"' in page
        calls.clear()
        big = _jpeg((3000, 2000))
        res = client.post(f"/revision/college/photo?key={test['key']}&back=/enfant/college%23co",
                          files=[("photos", ("IMG_1.jpg", big, "image/jpeg"))], follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/enfant/college#co"
        photo = rev.library.photos_for(test["key"])[0]
        assert photo["kind"] == "photo" and photo["summary"].startswith("## Fiche photo")
        assert len(rev.library.path_of(photo).read_bytes()) < len(big)  # réduite
        summary_call = next(kw for p, kw in calls if "fiche de révision" in p)
        assert summary_call["allow_read"] is True
        assert "Photo du cours — " in calls[-1][0]
        assert client.get(f"/revision/college/pdf/{photo['key']}").headers["content-type"] == "image/jpeg"
        assert 'class="photos"' in client.get("/enfant/college").text
        bad = client.post(f"/revision/college/photo?key={test['key']}", files=[("photos", ("x.txt", b"hello", "text/plain"))])
        assert bad.status_code == 400


FICHE = """Voici la fiche :
```json
{"matiere": "Histoire", "chapitre": "Chapitre 2", "titre": "Le monde de l'Islam",
 "problematique": "Comment naît le **monde de l'Islam** ?",
 "frise": [{"date": "622", "texte": "L'Hégire"}, {"date": "632", "texte": "Mort de Mohammed"}],
 "parties": [{"titre": "La naissance de l'Islam", "points": ["**Mohammed** se dit prophète <script>x</script>"],
              "encadre": {"titre": "3 pouvoirs", "items": ["Politique", "Militaire", "Religieux"], "note": ""}},
             {"titre": "Un immense empire", "points": ["De l'Inde à l'Espagne"], "encadre": {}}],
 "definitions": [{"mot": "Calife", "definition": "« **successeur** » de Mohammed"}],
 "mots_utiles": [], "methode": [], "defi": "Récite jusqu'à **8 sur 8** !"}
```"""


def test_fiche_like_matthieu_model(settings):
    """Fiche de préparation sur le modèle de la fiche d'histoire de Matthieu : frise, parties A/B, définitions, défi."""
    def ask(prompt, **kw):
        if "Fais LA fiche" in prompt:
            return FICHE
        return "## Fiche\n- point" if "fiche de révision" in prompt else "## Interro blanche"

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        rev = app.state.service.revision["college"]
        test = client.get("/api/data").json()["children"]["college"]["tests"][0]
        client.post(f"/revision/college/questions?key={test['key']}")
        assert rev.fiche(test["key"])["titre"] == "Le monde de l'Islam"
        page = client.get(f"/revision/college/fiche?key={test['key']}").text
        assert "La frise des dates à connaître" in page and ">622<" in page
        assert "<b>Mohammed</b>" in page and "<script>x" not in page
        assert "Les 1 définition du cours" in page and "Défi" in page and "<b>8 sur 8</b>" in page
        assert "3 pouvoirs" in page and page.count('class="box"') == 1  # encadré vide ignoré
        assert "📖 Lire la fiche" in client.get("/enfant/college").text


def test_activity_progress(settings):
    """Les tâches de fond s'affichent : en cours avec leur étape, puis terminées."""
    from app.activity import TRACKER

    seen = []

    def ask(prompt, **kw):
        if "Fais LA fiche" in prompt:
            seen.append(TRACKER.snapshot()["running"])
            return FICHE
        return "## Fiche\n- point" if "fiche de révision" in prompt else "## Interro blanche"

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        labels = [r["label"] for r in client.get("/api/activity").json()["recent"]]
        assert "Récupération Pronote" in labels and "Révisions de Lucas" in labels
        assert any(l.startswith("Interro de Physique") for l in labels)
        running = {t["label"]: t for t in seen[0]}
        interro = next(t for l, t in running.items() if l.startswith("Interro de Physique"))
        assert interro["detail"] == "Fiche de révision" and interro["total"] == 2
        assert running["Révisions de Lucas"]["detail"] == "Fiches et interros blanches"
        assert 'id="activity"' in client.get("/").text


def test_schemas_and_one_off_instructions(settings):
    """Schémas SVG (nettoyés) dans les fiches et les résumés ; consigne ponctuelle du parent pour refaire une fiche ou des exercices."""
    import json as _json

    from app.svg import sanitize

    bad = '<svg viewBox="0 0 10 10" onload="x()"><script>alert(1)</script><circle cx="5" cy="5" r="4" fill="url(javascript:x)"/>' \
          '<image href="http://x/y.png"/><text x="1" y="9">A</text></svg>'
    clean = sanitize(bad)
    assert "script" not in clean and "onload" not in clean and "image" not in clean and "javascript" not in clean
    assert 'viewBox="0 0 10 10"' in clean and "<circle" in clean and ">A</text>" in clean
    assert sanitize("pas un svg") == "" and sanitize("<svg><g>") == ""

    svg = '<svg viewBox="0 0 400 300" xmlns="http://www.w3.org/2000/svg"><polygon points="40,260 360,260 40,40" fill="none" stroke="#1D4ED8" stroke-width="2"/><text x="20" y="280" font-size="16">A</text></svg>'
    fiche = _json.loads(FICHE[FICHE.index("{"):FICHE.rindex("}") + 1])
    fiche["schemas"] = [{"titre": "Triangle rectangle en A", "svg": svg, "legende": "L'angle droit est en **A**."},
                        {"titre": "Vide", "svg": "rien"}]
    prompts = []

    def ask(prompt, **kw):
        prompts.append(prompt)
        if "Fais LA fiche" in prompt:
            return _json.dumps(fiche)
        if "fiche de révision en français" in prompt:
            return "## L'essentiel\nPythagore.\n\n```svg\n" + svg + "\n```\n"
        return training_json()

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        test = client.get("/api/data").json()["children"]["college"]["tests"][0]
        client.post(f"/revision/college/questions?key={test['key']}")
        page = client.get(f"/revision/college/fiche?key={test['key']}").text
        assert "Triangle rectangle en A" in page and "<polygon" in page and "Vide" not in page
        assert "<b>A</b>" in page
        summary_prompts = [p for p in prompts if "fiche de révision en français" in p]
        assert summary_prompts and all("```svg" in p and "Consigne du parent" not in p for p in summary_prompts)
        assert not any("Consigne du parent" in p for p in prompts)
        assert any("élève de collège" in p for p in prompts)
        child = client.get("/enfant/college").text
        assert 'class="schema-box"' in child and "<polygon" in child
        assert 'name="consigne"' in child and "Refaire…" in child
        assert "Consignes pour Claude" not in client.get("/settings").text

        # Refaire seulement la fiche, avec une consigne pour cette fois
        prompts.clear()
        r = client.post(f"/revision/college/questions?key={test['key']}&back=/enfant/college%23co",
                        data={"quoi": "fiche", "consigne": "Toujours un exemple chiffré."}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/enfant/college#co"
        assert len(prompts) == 1 and "Fais LA fiche" in prompts[0] and "Toujours un exemple chiffré." in prompts[0]
        # Les exercices seuls, sans consigne : la consigne précédente n'est pas gardée
        prompts.clear()
        client.post(f"/revision/college/questions?key={test['key']}", data={"quoi": "exercices"})
        assert len(prompts) == 1 and "Fais LA fiche" not in prompts[0] and "Consigne du parent" not in prompts[0]
        assert client.post(f"/revision/college/questions?key={test['key']}", data={"quoi": "x"}).status_code == 400


def test_add_remove_children_and_level(settings):
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    service = app.state.service
    with TestClient(app) as client:
        kids = client.get("/api/children").json()
        assert [k["level"] for k in kids] == ["lycée", "collège"]
        assert "Ajouter un enfant" in client.get("/settings").text
        new = {"first_name": "Léa", "last_name": "", "ent": "", "pronote_url": "https://z/pronote/parent.html",
               "level": "lycée", "revision": True}
        res = client.post("/api/children", json=kids + [new]).json()
        assert [k["id"] for k in res] == ["lycee", "college", "lea"]
        assert "lea" in service.revision and service.revision["lea"].level == "lycée"
        assert 'href="/enfant/lea"' in client.get("/").text and ">Tous<" in client.get("/").text
        # Niveau et révisions modifiables ; retirer un enfant
        res = client.post("/api/children", json=[{**kids[0], "level": "collège", "fiches": True},
                                                {**kids[1], "removed": True}, {**res[2]}]).json()
        assert [k["id"] for k in res] == ["lycee", "lea"] and "college" not in service.revision
        assert service.revision["lycee"].level == "collège"
        assert client.post("/api/children", json=[{**k, "removed": True} for k in res]).status_code == 400
        assert client.post("/api/children", json=[{**res[0], "level": "fac"}]).status_code == 400

    # Repris au redémarrage
    from app.config import Child, Settings
    fresh = Settings(children=[Child(id="lycee", display_name="A", pronote_url="https://x"),
                               Child(id="college", display_name="B", pronote_url="https://y", revision=True)],
                     data_dir=settings.data_dir)
    app2 = create_app(fresh, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    assert [c.id for c in fresh.children] == ["lycee", "lea"]
    assert set(app2.state.service.revision) == {"lycee", "lea"}


def test_revision_options_per_child(settings):
    """Trois cases par enfant : cours, fiches de révision, s'entraîner."""
    import json as _json

    prompts = []

    def ask(prompt, **kw):
        prompts.append(prompt)
        if "Fais LA fiche" in prompt:
            return FICHE
        return training_json() if "entraînement en 4 niveaux" in prompt else "## Résumé\nRien."

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        kids = client.get("/api/children").json()
        college = next(k for k in kids if k["id"] == "college")
        assert college["cours"] and college["fiches"] and college["entrainement"]  # ancienne case « revision »
        assert 'name="cours"' in client.get("/settings").text
        # Fiches seulement
        client.post("/api/children", json=[{**k, "cours": False, "fiches": k["id"] == "college", "entrainement": False}
                                           for k in kids])
        client.post("/refresh")
        test = client.get("/api/data").json()["children"]["college"]["tests"][0]
        prompts.clear()
        client.post(f"/revision/college/questions?key={test['key']}", data={"quoi": "tout"})
        assert len(prompts) == 1 and "Fais LA fiche" in prompts[0]
        page = client.get("/enfant/college").text
        assert "Lire la fiche" in page and "🎯 S'entraîner" not in page and "Les cours ne sont pas activés" in page
        assert 'value="exercices"' not in page
        assert client.get(f"/revision/college/entrainement?key={test['key']}").status_code == 404
        # S'entraîner seulement : la fiche déjà faite n'est plus proposée
        client.post("/api/children", json=[{**k, "cours": True, "fiches": False, "entrainement": k["id"] == "college"}
                                           for k in client.get("/api/children").json()])
        prompts.clear()
        client.post(f"/revision/college/questions?key={test['key']}", data={"quoi": "tout"})
        made = [p for p in prompts if "Fais LA fiche" in p or "entraînement en 4 niveaux" in p]
        assert len(made) == 1 and "entraînement en 4 niveaux" in made[0]
        page = client.get("/enfant/college").text
        assert "Lire la fiche" not in page and "🎯 S'entraîner" in page
        assert client.get(f"/revision/college/fiche?key={test['key']}").status_code == 404
        assert _json.loads(client.get("/api/children").text)[0]["cours"] is True
