import datetime as dt
import json

from fastapi.testclient import TestClient

from app import training
from app.main import create_app
from tests.fakes import FakeClient
from tests.test_revision import FICHE, settings, training_json  # noqa: F401 (fixture)


def test_parse_and_public_hide_answers():
    data = training.parse("Voici :\n" + training_json())
    assert [len(data[k]) for k in ("qcm", "trous_choix", "trous_libres", "redaction")] == [10, 10, 10, 5]
    for ex in ("qcm", "trous_choix", "trous_libres", "redaction"):
        shown = json.dumps(training.public(data, ex))
        assert "reponse" not in shown and "explication" not in shown and "exemple" not in shown and "Coran" not in shown
    assert training.public(data, "trous_choix")[0]["avant"] == "Phrase 0 : le "


def test_grade_auto():
    data = training.parse(training_json())
    r = training.grade_auto(data, "qcm", [str(i % 4) for i in range(10)])
    assert r["score"] == 10 and r["max"] == 10
    r = training.grade_auto(data, "trous_libres", ["  coran "] * 5 + ["le Corân"] * 2 + ["Bible"] * 3)
    assert r["good"] == 7 and r["score"] == 7
    assert r["details"][9]["attendu"] == "Coran"


def test_grade_redaction_form_counts():
    """Phrase complète, majuscule et point comptent dans la note, comme demandé en consigne."""
    data = training.parse(training_json())
    notes = {"notes": [{"n": i, "fond": 2.5, "phrase_complete": True, "commentaire": "Bien."} for i in range(1, 6)]}
    answers = ["Parce que c'est ainsi.", "parce que c'est ainsi", "Parce que c'est ainsi", "", "Il part."]
    r = training.grade_redaction(data, answers, lambda p: json.dumps(notes), "Lucas", "collège", "Histoire")
    pts = [d["points"] for d in r["details"]]
    assert pts == [4, 3, 3.5, 0, 4] and r["score"] == 14.5 and r["max"] == 20
    assert r["details"][1]["forme"] == {"majuscule": False, "point": False, "phrase_complete": True}


def test_parent_code(tmp_path):
    pc = training.ParentCode(tmp_path)
    assert not pc.is_set() and not pc.check("1234")
    pc.set("1234")
    assert pc.check("1234") and not pc.check("0000")
    assert "1234" not in (tmp_path / "code-parent.json").read_text()
    try:
        pc.set("5678", old="0000")
        raise AssertionError("l'ancien code devait être demandé")
    except ValueError:
        pass
    pc.set("5678", old="1234")
    assert pc.check("5678")


def test_training_pages(settings):
    def ask(prompt, **kw):
        if "Fais LA fiche" in prompt:
            return FICHE
        if "Prépare un entraînement" in prompt:
            return training_json()
        if "Tu corriges" in prompt:
            return json.dumps({"notes": [{"n": i, "fond": 2, "phrase_complete": True, "commentaire": "Ok"} for i in range(1, 6)]})
        return "## Fiche\n- point"

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()),
                     start_scheduler=False, ask=ask, background=False)
    with TestClient(app) as client:
        client.post("/refresh")
        test = client.get("/api/data").json()["children"]["college"]["tests"][0]
        key = test["key"]
        assert "🎯 S'entraîner" in client.get("/enfant/college").text
        home = client.get(f"/revision/college/entrainement?key={key}").text
        assert home.count('class="lvl"') == 4 and "noté sur 20" in home and "Pas encore fait" in home
        page = client.get(f"/revision/college/entrainement?key={key}&ex=qcm").text
        assert "Q0" in page and "car 0" not in page and "✅ Valider" in page and "Réglages" in page

        res = client.post(f"/revision/college/entrainement?key={key}&ex=qcm", data={f"r{i}": str(i % 4) for i in range(10)})
        assert "10<small" in res.text and "Bravo" in res.text
        res = client.post(f"/revision/college/entrainement?key={key}&ex=redaction",
                          data={f"r{i}": "Parce que c'est ainsi." for i in range(5)})
        assert "17,5<small" in res.text and "phrase complète" in res.text and "Exemple de bonne réponse" in res.text
        home = client.get(f"/revision/college/entrainement?key={key}").text
        assert "10/10" in home and "17,5/20" in home

        # Réponses avec le code parent seulement
        assert client.post("/api/parent-code", json={"code": "12"}).status_code == 400
        assert client.post("/api/parent-code", json={"code": "2468"}).status_code == 200
        bad = client.post(f"/revision/college/entrainement/reponses?key={key}&ex=trous_libres", data={"code": "0000"})
        assert "Code parent incorrect" in bad.text and "Coran" not in bad.text.split("Code parent incorrect")[1]
        good = client.post(f"/revision/college/entrainement/reponses?key={key}&ex=trous_libres", data={"code": "2468"})
        assert 'class="answer">Coran' in good.text
        assert client.get(f"/revision/college/entrainement?key={key}&ex=autre").status_code == 404
        # Effacer les résultats (essais du parent), avec le code parent
        assert "Effacer les résultats" in client.get(f"/revision/college/entrainement?key={key}").text
        res = client.post(f"/revision/college/entrainement/effacer?key={key}", data={"code": "0000"})
        assert "résultats non effacés" in res.text and "10/10" in res.text
        res = client.post(f"/revision/college/entrainement/effacer?key={key}", data={"code": "2468"})
        assert "2 résultats effacés" in res.text and "10/10" not in res.text and res.text.count("Pas encore fait") == 4
