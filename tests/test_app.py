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
    discs = data["discussions"]
    assert [d["id"] for d in discs] == ["d1", "d2"]  # ni vieux message, ni brouillon
    assert discs[0]["messages"][1]["author"] == "Moi"
    assert discs[0]["messages"][0]["content"].startswith("Bonjour,\n\nSortie")
    assert discs[1]["subject"] == "(sans objet)"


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


SUMMARY = """## En bref
Sortie au musée le 18/12 pour Fils.
## À faire
- Signer l'autorisation avant vendredi
- Prévoir 5 € et un pique-nique
## Discussion par discussion
- « Sortie au musée » (Mme Martin) : sortie le 18/12. [non lu]"""


def test_discussions_summary(settings):
    calls = []

    def fake_ask(prompt, cfg, system=""):
        calls.append(prompt)
        return SUMMARY

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    service = app.state.service
    service.ask = fake_ask
    with TestClient(app) as client:
        service.refresh(background=False)  # récupère puis résume
        calls[:] = [c for c in calls if "Discussions Pronote" in c]  # sans les résumés du jour
        assert len(calls) == 2  # un résumé des discussions par enfant
        assert "Prévoir 5 € et un pique-nique" in calls[0] and "Moi :" in calls[0]
        service.summarize_discussions()
        assert len(calls) == 2  # rien de nouveau : cache

        page = client.get("/discussions?voir=1").text
        assert "<h4>À faire</h4>" in page and "<li>Signer l&#39;autorisation avant vendredi</li>" in page
        assert "Sortie au musée" in page and "Question sur les devoirs" in page

        one = client.post("/api/discussions/lycee/d1/summary")
        assert one.status_code == 200 and one.json()["text"] == SUMMARY
        assert client.post("/api/discussions/lycee/nope/summary").status_code == 404

        text = client.get("/summary").text
        assert "Discussions : Sortie au musée le 18/12" in text
        assert "- Signer l'autorisation avant vendredi" in text


def test_summary_error_keeps_page(settings):
    from app.claude import ClaudeError

    def failing(prompt, cfg, system=""):
        raise ClaudeError("Claude n'est pas connecté à ton abonnement")

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    app.state.service.ask = failing
    with TestClient(app) as client:
        app.state.service.refresh(background=False)
        page = client.get("/discussions?voir=1").text
        assert "Résumé impossible : Claude n&#39;est pas connecté" in page


def test_settings(settings):
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    with TestClient(app) as client:
        assert client.get("/api/settings").json()["claude_token"] is None
        bad = client.post("/api/settings", json={"claude_token": "pas-un-jeton"})
        assert bad.status_code == 400
        ok = client.post("/api/settings", json={"claude_token": "sk-ant-oat01-secret-abcd", "model": "opus"}).json()
        assert ok["claude_token"] == "…abcd" and ok["model"] == "opus" and ok["mode"] == "abonnement"
        assert "oat01-secret" not in client.get("/settings").text
        cfg = app.state.service.claude.config()
        assert cfg["token"] == "sk-ant-oat01-secret-abcd"
        assert client.post("/api/settings", json={"claude_token": ""}).json()["claude_token"] is None


def test_cli_call(tmp_path, monkeypatch):
    """Appel de Claude Code avec un faux binaire qui renvoie la sortie JSON de claude -p."""
    from app import claude

    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\ncat > /dev/null\necho \"{\\\"result\\\": \\\"OK $CLAUDE_CODE_OAUTH_TOKEN\\\", \\\"is_error\\\": false}\"\n")
    fake.chmod(0o755)
    monkeypatch.setattr(claude, "CLAUDE_BIN", str(fake))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert claude.ask("Réponds juste OK", {"token": "sk-ant-oat01-x", "api_key": "", "model": "sonnet"}) == "OK sk-ant-oat01-x"
    monkeypatch.setattr(claude, "CLAUDE_BIN", str(tmp_path / "absent"))
    with pytest.raises(claude.ClaudeError, match="introuvable"):
        claude.ask("x", {"token": "", "api_key": "", "model": "sonnet"})


def test_children_settings(settings):
    from app.fetcher import pick_child
    from types import SimpleNamespace as NS

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    with TestClient(app) as client:
        page = client.get("/settings").text
        assert "Auvergne-Rhône-Alpes (ENT AURA)" in page and 'data-id="college"' in page
        body = [{"id": "college", "first_name": "Lucas", "last_name": "Durand", "ent": "ent_auvergnerhonealpe",
                 "pronote_url": "https://0380000X.index-education.net/pronote/parent.html"}]
        res = client.post("/api/children", json=body)
        assert res.status_code == 200
        college = next(c for c in res.json() if c["id"] == "college")
        assert college["first_name"] == "Lucas" and college["last_name"] == "Durand"
        assert settings.children[1].display_name == "Lucas"
        assert client.post("/api/children", json=[{"id": "college", "first_name": ""}]).status_code == 400
        assert client.post("/api/children", json=[{"id": "x", "first_name": "A"}]).status_code == 400
        assert client.post("/api/children", json=[{**body[0], "ent": "inconnu"}]).status_code == 400

    # Les réglages enregistrés sont repris au redémarrage
    fresh = Settings(children=[Child(id="lycee", display_name="Fils", pronote_url="https://x"),
                               Child(id="college", display_name="Fille", pronote_url="https://y")],
                     data_dir=settings.data_dir)
    create_app(fresh, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    assert fresh.children[1].display_name == "Lucas" and fresh.children[1].pronote_url.startswith("https://0380000X")

    kids = [NS(name="DURAND Lucas"), NS(name="DURAND Léa")]
    assert pick_child(kids, "lea", "Durand").name == "DURAND Léa"
    assert pick_child(kids, "Paul", "Durand") is None


def test_qrcode_login(settings, tmp_path, monkeypatch):
    import io
    import json

    import pronotepy
    from PIL import Image

    from app import qrlogin

    calls = []

    class FakeParent:
        def __init__(self, url, user, password, uuid):
            self.pronote_url, self.username, self.password, self.uuid = url, user, password, uuid
            self.client_identifier, self.logged_in, self.children = "cid", True, []

        def export_credentials(self):
            return {"pronote_url": self.pronote_url, "username": self.username, "password": self.password,
                    "client_identifier": self.client_identifier, "uuid": self.uuid}

        @classmethod
        def qrcode_login(cls, qr, pin, uuid, device_name=None):
            calls.append(("qr", pin, uuid))
            if pin != "1234":
                raise pronotepy.QRCodeDecryptError("bad pin")
            return cls(qr["url"], "parent", "jeton-1", uuid)

        @classmethod
        def token_login(cls, pronote_url, username, password, uuid, client_identifier=None, device_name=None):
            calls.append(("token", password, uuid))
            n = int(password.split("-")[1]) + 1
            return cls(pronote_url, username, f"jeton-{n}", uuid)

    monkeypatch.setattr(pronotepy, "ParentClient", FakeParent)
    store = qrlogin.TokenStore(tmp_path)
    child = settings.children[0]
    qr = {"login": "aa", "jeton": "bb", "url": "https://0380092u.index-education.net/pronote/mobile.parent.html"}

    with pytest.raises(qrlogin.QRCodeError):
        qrlogin.register(child, qr, "0000", store)
    qrlogin.register(child, qr, "1234", store)
    uuid = store.get(child.id)["uuid"]
    # Le jeton change à chaque connexion et l'identifiant d'appareil reste le même
    assert fetcher.make_client(child, tokens=store).password == "jeton-2"
    assert fetcher.make_client(child, tokens=store).password == "jeton-3"
    assert store.get(child.id)["password"] == "jeton-3" and store.get(child.id)["uuid"] == uuid
    assert oct((tmp_path / "pronote-tokens.json").stat().st_mode)[-3:] == "600"

    # Lecture du QR code dans une image
    import zxingcpp
    view = memoryview(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.QRCode, json.dumps(qr), width=400, height=400))
    buf = io.BytesIO()
    Image.frombytes("L", (view.shape[1], view.shape[0]), view.tobytes()).save(buf, "PNG")
    assert qrlogin.decode_image(buf.getvalue())["url"] == qr["url"]
    with pytest.raises(qrlogin.QRCodeError):
        qrlogin.decode_image(b"pas une image")
    with pytest.raises(qrlogin.QRCodeError):
        qrlogin.parse("bonjour")

    # API
    app = create_app(settings, start_scheduler=False)
    with TestClient(app) as client:
        assert "Connexion Pronote" in client.get("/settings").text
        res = client.post("/api/children/college/qrcode", data={"qr_text": json.dumps(qr), "pin": "12"})
        assert res.status_code == 400 and "4 chiffres" in res.json()["detail"]
        res = client.post("/api/children/college/qrcode", data={"qr_text": json.dumps(qr), "pin": "1234"})
        assert res.status_code == 200, res.text
        assert "connecté ✓" in client.get("/settings").text
        assert client.delete("/api/children/college/qrcode").status_code == 200


def test_daily_dashboard(settings):
    prompts = []

    def fake_ask(prompt, cfg, system=""):
        prompts.append(prompt)
        return "## En bref\nConseil de classe jeudi à 17h.\n## À faire\n- Prévoir 5 € pour la sortie.\n## Message par message\n- « Conseil de classe » : jeudi."

    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    service = app.state.service
    service.ask = fake_ask
    with TestClient(app) as client:
        service.refresh(background=False)
        day_prompts = [p for p in prompts if "reçus aujourd'hui" in p]
        assert len(day_prompts) == 2
        assert "conseil de classe aura lieu jeudi" in day_prompts[0] and "Prévoir 5 €" in day_prompts[0]
        assert "Photo de classe" not in day_prompts[0] and "Merci, c'est noté" not in day_prompts[0]

        home = client.get("/").text
        assert 'href="/enfant/lycee"' in home and 'href="/enfant/college"' in home  # bascule
        assert "Conseil de classe jeudi à 17h." in home and "Prévoir 5 € pour la sortie." in home
        assert "08h00 → 10h00" in home and "Prof. absent" in home
        assert 'href="/discussions"' not in home  # onglet Discussions retiré
        # L'ancienne adresse (CasaOS, appli Android) mène au tableau de bord ; l'icône est servie
        res = client.get("/discussions", follow_redirects=False)
        assert res.status_code == 307 and res.headers["location"] == "/"
        assert client.get("/static/icon.png").headers["content-type"] == "image/png"
        assert "Physique" in home  # interro repérée dans l'emploi du temps, pour les deux enfants
        assert home.count("📝 Interros") == 2
        assert home.count('data-view="veille"') == 4 and home.count('data-view="demain"') == 4  # boutons + vues

        page = client.get("/enfant/college").text
        assert 'class="on"' in page and "Le conseil de classe aura lieu jeudi à 17h." in page
        assert "circulaire.pdf" in page and "Photo de classe" in page and "Rentrée" not in page
        assert "Message par message" in page
        # Espace enfant : sections colorées, devoirs groupés, notes, horaires, cours
        for s in ("msg", "hw", "gr", "tt", "co", "obs"):
            assert f'id="p-{s}"' in page
        assert "Pour demain" in page and "Lire le chapitre 3" in page and "Interro</span>" in page
        assert "15<small>/20</small>" in page and "classe 11,5" in page
        assert "Travail à faire" in page and "Cours par matière" in page
        # Observation en rouge, sur la page de l'enfant et en tuile sur le tableau de bord ; pas les absences
        assert "Oubli de matériel" in page and "Pas de calculatrice" in page and "Absence" not in page
        assert home.count("tile obs") == 2 and "M. Dupont" in home
        # Observation cochée lue dans Pronote : plus en rouge ni sur l'accueil, mais dans « Déjà lues »
        assert "Exercices non faits" not in home and "Déjà lues" in page and "Exercices non faits" in page
        # Marquée lue dans l'appli : elle quitte l'accueil
        from app import daily as daily_mod
        snap = service.store.snapshot()["children"]["college"]
        o1 = next(o for o in daily_mod.observations(snap) if o["id"] == "O1")["key"]
        assert o1.split(":")[1] in home
        res = client.post(f"/observations/college/{o1}/lue?back=/", follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/"
        home2 = client.get("/").text
        assert home2.count("tile obs") == 1
        # Pronote change ses identifiants à chaque connexion : la marque « lue » doit tenir
        moved = {**snap, "observations": [{**o, "id": "autre-" + o["id"]} for o in snap["observations"]]}
        assert [o["key"] for o in daily_mod.observations(moved)] == [o["key"] for o in daily_mod.observations(snap)]
        assert client.post("/observations/inconnu/O1/lue").status_code == 404
        assert client.get("/enfant/inconnu").status_code == 404
        pj = settings.data_dir / "pieces-jointes" / "college" / "i1"
        pj.mkdir(parents=True)
        (pj / "a.pdf").write_bytes(b"%PDF")
        assert client.get("/pj/college/i1/a.pdf").content == b"%PDF"
        assert client.get("/pj/college/..%2F..%2Fsnapshot.json/x").status_code == 404

        assert "Messages du jour (2)" in client.get("/summary").text


def test_information_content_from_list(tmp_path):
    from types import SimpleNamespace as NS

    raw = {"N": "42", "listeQuestions": {"V": [{"texte": {"V": "<div>Bonjour,</div><div>Vous trouverez le&nbsp;<b>compte rendu</b>.</div>"},
                                                "listePiecesJointes": {"V": [{"L": "CR conseil.pdf", "N": "7", "G": 1}]}}]}}

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def iter_content(self, n): yield b"%PDF-1.4 test"

    class Info:  # contenu de détail illisible, comme chez Matthieu
        id, title, author, read, survey, category = "42", "Compte rendu", "M. L", False, False, "Divers"
        start_date = creation_date = dt.datetime.combine(dt.date.today(), dt.time(9))
        @property
        def content(self): raise KeyError("detailsActualite")
        @property
        def attachments(self): raise KeyError("detailsActualite")

    class Client:
        communication = NS(root_site="https://x", encryption=NS(aes_encrypt=lambda b: b"\x01"),
                           session=NS(get=lambda url, **kw: Resp()))
        attributes = {"h": "1"}
        def information_and_surveys(self): return [Info()]
        def post(self, name, *a, **k):
            assert name == "PageActualites"
            return {"dataSec": {"data": {"listeModesAff": [{"listeActualites": {"V": [raw]}}]}}}

    [info] = fetcher.fetch_informations(Client(), dt.date.today(), 14, 40, files_dir=tmp_path / "pj")
    assert info["content"] == "Bonjour,\nVous trouverez le compte rendu."
    assert info["attachments"][0]["name"] == "CR conseil.pdf" and info["attachments"][0]["local"] == "42/CR conseil.pdf"
    assert (tmp_path / "pj" / "42" / "CR conseil.pdf").read_bytes().startswith(b"%PDF")


def test_default_views():
    from app import daily

    at = lambda h: dt.datetime(2026, 12, 16, h, 30)
    assert daily.default_views(at(7)) == {"messages": "veille", "horaires": "jour"}
    assert daily.default_views(at(12)) == {"messages": "jour", "horaires": "jour"}
    assert daily.default_views(at(19)) == {"messages": "jour", "horaires": "demain"}
    assert daily.default_views(at(23)) == {"messages": "jour", "horaires": "demain"}


def test_find_dates():
    from app.agenda import find_dates

    text = ("Merci de rendre le coupon réponse avant le vendredi 19 décembre. "
            "Réunion parents-professeurs le 8 janvier à 18h30. Sortie le 12/01. Rentrée le 2 septembre.")
    dates = find_dates(text, dt.date(2026, 12, 17))
    assert dates[0] == {**dates[0], "date": "2026-12-19", "deadline": True}
    assert {"date": "2027-01-08", "time": "18:30"}.items() <= dates[1].items()
    assert [d["date"] for d in dates][2:] == ["2027-01-12", "2027-09-02"]

    

def test_messages_read_and_agenda(settings, monkeypatch):
    from app import agenda

    today = dt.date.today()
    app = create_app(settings, client_factory=lambda c: FakeClient(today), start_scheduler=False)
    service = app.state.service
    service.ask = lambda prompt, cfg, system="": "## En bref\nRien."
    with TestClient(app) as client:
        service.refresh(background=False)
        home = client.get("/").text
        assert "Conseil de classe" in home and "⏰ avant le" in home  # date de réponse repérée
        page = client.get("/enfant/college").text
        assert "✓ Lu" in page and "Créer un rendez-vous" in page and "réponse attendue avant le" in page

        from app import daily as daily_mod
        data = service.store.snapshot()["children"]["college"]
        k = next(m["key"] for m in daily_mod.received_messages(data) if m["title"] == "Conseil de classe")
        assert "i1" not in k  # clé tirée du contenu, pas de l'identifiant Pronote (qui change à chaque session)
        # ✓ Lu : le message quitte l'accueil, reste en gris dans l'espace de l'enfant
        res = client.post(f"/messages/college/lu?key={k}&back=/", follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/"
        home = client.get("/").text
        assert home.count("Conseil de classe") == 1 and "déjà lu" in home  # lycée seulement
        page = client.get("/enfant/college").text
        assert "↺ Remettre en non lu" in page
        client.post(f"/messages/college/lu?key={k}&undo=1")
        assert "↺ Remettre en non lu" not in client.get("/enfant/college").text

        # Famille
        assert client.post("/api/famille", json=[{"name": "Paul", "email": "pas-un-mail"}]).status_code == 400
        res = client.post("/api/famille", json=[{"name": "Anne", "email": "anne@example.org"},
                                                 {"name": "Paul", "email": "paul@example.org", "invite": False},
                                                 {"name": "", "email": ""}])
        assert [m["name"] for m in res.json()["members"]] == ["Anne", "Paul"]

        # Formulaire pré-rempli : date de réponse, rappels, invités par défaut
        form = client.get(f"/agenda/nouveau?child=college&key={k}").text
        coupon = (today + dt.timedelta(days=5)).isoformat()
        assert f'value="{coupon}"' in form and "Réponse attendue : Conseil de classe" in form
        assert 'value="10080" checked' in form and 'value="1440" checked' in form
        assert 'value="anne@example.org" checked' in form and 'value="paul@example.org" >' in form

        # Pas encore relié : lien Google Agenda pré-rempli
        body = {"title": "Lucas – coupon", "date": coupon, "time": "", "duration": "60", "description": "x",
                "guests": ["anne@example.org", "intrus@example.org"], "reminders": ["10080", "1440"]}
        res = client.post(f"/agenda/nouveau?child=college&key={k}", data=body).text
        assert "calendar.google.com/calendar/render?action=TEMPLATE" in res and "anne%40example.org" in res
        assert "intrus" not in res.split("calendar/render")[1].split('"')[0]

        # Relié : le script reçoit l'événement avec rappels et invités connus seulement
        assert client.post("/api/agenda", json={"url": "https://exemple.com/x"}).status_code == 400
        client.post("/api/agenda", json={"url": "https://script.google.com/macros/s/abc/exec"})
        sent = []
        monkeypatch.setattr(agenda, "create_event", lambda cfg, ev: sent.append((cfg, ev)) or {"ok": True})
        res = client.post(f"/agenda/nouveau?child=college&key={k}&back=/enfant/college", data={**body, "time": "18:30"}).text
        assert "C'est dans ton agenda ✓" in res and "1 semaine avant et 1 jour avant" in res
        cfg, ev = sent[0]
        assert cfg["url"].endswith("/exec") and len(cfg["secret"]) > 10
        assert ev["guests"] == ["anne@example.org"] and ev["reminders"] == [10080, 1440]
        assert ev["all_day"] is False and ev["start"].startswith(coupon + "T18:30") and ev["end"][11:16] == "19:30"
        page = client.get("/enfant/college").text
        assert "📅 dans l'agenda" in page

        # Réglages : sections, script avec le code secret
        st = client.get("/settings").text
        for sec in ("enfants", "pronote", "famille", "agenda", "claude", "code"):
            assert f'id="{sec}"' in st
        assert cfg["secret"] in st and "anne@example.org" in st and "relié ✓" in st
        assert cfg["secret"] in client.get("/agenda/script.gs").text


def test_agenda_script_call(monkeypatch):
    from app import agenda

    class Res:
        def __init__(self, data, status=200, url="https://script.googleusercontent.com/echo"):
            self.data, self.status_code, self.url = data, status, url

        def json(self):
            if self.data is None:
                raise ValueError
            return self.data

    calls = []
    monkeypatch.setattr(agenda.requests, "post", lambda url, data, headers, timeout: calls.append(data) or Res({"ok": True, "calendar": "Matthieu"}))
    assert agenda.ping({"url": "https://script.google.com/macros/s/a/exec", "secret": "s3"}) == "Matthieu"
    assert '"secret": "s3"' in calls[0]
    monkeypatch.setattr(agenda.requests, "post", lambda *a, **k: Res({"ok": False, "error": "Code secret incorrect"}))
    with pytest.raises(agenda.AgendaError, match="secret"):
        agenda.ping({"url": "https://script.google.com/x", "secret": "s"})
    monkeypatch.setattr(agenda.requests, "post", lambda *a, **k: Res(None, 200, "https://accounts.google.com/login"))
    with pytest.raises(agenda.AgendaError, match="Tout le monde"):
        agenda.ping({"url": "https://script.google.com/x", "secret": "s"})
    with pytest.raises(agenda.AgendaError, match="pas encore relié"):
        agenda.ping({"secret": "s"})


def test_profile_parent_or_child(settings):
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False)
    with TestClient(app) as client:
        client.cookies.clear()
        app.state.service.refresh(background=False)
        # Premier lancement : on demande qui utilise l'appli
        res = client.get("/enfant/lycee?x=1", follow_redirects=False)
        assert res.status_code == 303 and res.headers["location"] == "/profil?next=/enfant/lycee%3Fx%3D1"
        page = client.get("/profil").text
        assert "Qui utilise l'appli ?" in page and 'value="parent"' in page and 'value="college"' in page
        assert client.get("/static/style.css").status_code == 200 and client.get("/health").status_code == 200

        # Enfant : sa page simple, gardée par cookie ; le reste le ramène chez lui
        res = client.post("/profil", data={"who": "college"}, follow_redirects=False)
        assert res.headers["location"] == "/eleve/college" and "max-age=315360000" in res.headers["set-cookie"].lower()
        page = client.get("/eleve/college").text
        assert "Planning" in page and 'id="p-hw"' in page and 'id="p-co"' in page and 'id="p-tt"' in page
        assert 'id="p-msg"' not in page and 'id="p-gr"' not in page and "Réglages" not in page
        for path in ("/", "/settings", "/enfant/lycee", "/eleve/lycee"):
            res = client.get(path, follow_redirects=False)
            assert res.status_code == 303 and res.headers["location"] == "/eleve/college", path

        # Repasser en parent : code parent demandé s'il existe
        client.post("/api/parent-code", json={"code": "1234"})
        assert "Code parent" in client.get("/profil").text
        assert "Code parent incorrect" in client.post("/profil", data={"who": "parent", "code": "0000"}).text
        res = client.post("/profil", data={"who": "parent", "code": "1234"}, follow_redirects=False)
        assert res.headers["location"] == "/"
        assert client.get("/", follow_redirects=False).status_code == 200


def test_read_also_in_pronote(settings):
    from app import daily as daily_mod
    from tests import fakes

    fakes.MARKED.clear()
    app = create_app(settings, client_factory=lambda c: FakeClient(dt.date.today()), start_scheduler=False,
                     background=False)
    service = app.state.service
    service.ask = lambda prompt, cfg, system="": "## En bref\nRien."
    with TestClient(app) as client:
        service.refresh(background=False)
        data = service.store.snapshot()["children"]["college"]
        keys = {m["title"]: m["key"] for m in daily_mod.received_messages(data)}
        client.post(f"/messages/college/lu?key={keys['Conseil de classe']}")
        client.post(f"/messages/college/lu?key={keys['Sortie au musée']}")
        assert ("info", "i1", True) in fakes.MARKED and ("discussion", "d1", True) in fakes.MARKED
        # Déjà lu dans Pronote (mis à jour localement) : pas de nouvel envoi
        data = service.store.snapshot()["children"]["college"]
        assert not any(m["unread"] for m in daily_mod.received_messages(data) if m["title"] == "Conseil de classe")
        n = len(fakes.MARKED)
        client.post(f"/messages/college/lu?key={keys['Conseil de classe']}")
        assert len(fakes.MARKED) == n
        # Pas de marquage pour l'autre enfant (lycée) tant qu'il n'a rien coché
        assert service.push_reads(settings.children[0]) == 0


def test_config_created_when_missing(tmp_path, monkeypatch):
    """Sans config.yaml, l'appli en crée un (dans data/ si l'emplacement prévu n'est pas modifiable)."""
    from app.config import load_settings

    monkeypatch.setenv("PRONOTE_DATA_DIR", str(tmp_path / "data"))
    readonly = tmp_path / "config"
    readonly.mkdir()  # Docker crée un dossier à la place d'un fichier absent
    settings = load_settings(readonly / "config.yaml")
    assert [c.id for c in settings.children] == ["enfant1"]
    assert settings.children[0].pronote_url == ""
    created = (readonly / "config.yaml").is_file() or (tmp_path / "data" / "config.yaml").is_file()
    assert created
    # Deuxième démarrage : le fichier créé est relu
    assert [c.id for c in load_settings(readonly / "config.yaml").children] == ["enfant1"]


def test_config_without_children_gets_placeholder(tmp_path, monkeypatch):
    from app.config import load_settings

    monkeypatch.setenv("PRONOTE_DATA_DIR", str(tmp_path))
    cfg = tmp_path / "config.yaml"
    cfg.write_text("refresh_minutes: 15\n", encoding="utf-8")
    settings = load_settings(cfg)
    assert settings.refresh_minutes == 15
    assert [c.id for c in settings.children] == ["enfant1"]


def test_missing_pronote_url_gives_clear_error():
    import pytest
    from app import fetcher
    from app.config import Child

    with pytest.raises(RuntimeError, match="Réglages"):
        fetcher.make_client(Child(id="enfant1", display_name="Enfant 1", pronote_url="", ent=None))
