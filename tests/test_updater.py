import datetime as dt
import io
import zipfile

import pytest

from app import updater as up


class Res:
    def __init__(self, data=None, content=b""):
        self.data, self.content = data, content

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


def github_zip(sha):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(f"pronote-manager-{sha}/app/main.py", "print('nouveau')")
        z.writestr(f"pronote-manager-{sha}/app/VERSION", "$Format:%H$")
        z.writestr(f"pronote-manager-{sha}/deploy/casaos-start.sh", "echo ok")
    return buf.getvalue()


@pytest.fixture
def casaos(tmp_path, monkeypatch):
    root = tmp_path / "pm"
    (root / "app").mkdir(parents=True)
    (root / "pronote-manager.zip").write_bytes(b"ancien")
    sha = "abcdef1234567890"

    def get(url, **kw):
        if "/compare/" in url:
            return Res({"status": "behind" if "older" in url else "ahead"})
        if "api.github.com" in url:
            return Res({"sha": sha, "commit": {"message": "Nouvelle fonction\n\ndétails", "committer": {"date": "2026-12-17T16:00:00Z"}}})
        assert url.endswith("/zip/" + sha)
        return Res(content=github_zip(sha))

    monkeypatch.setattr(up.requests, "get", get)
    monkeypatch.setattr(up, "installed_version", lambda: "0000000old")
    return root, sha


def test_check_and_install(casaos, tmp_path):
    root, sha = casaos
    u = up.Updater(tmp_path / "data", root=root)
    assert u.available
    info = u.check()
    assert info["new"] and info["latest_short"] == "abcdef1" and info["latest_message"] == "Nouvelle fonction"
    u.install(restart=False)
    zips = list(root.glob("pronote-manager*.zip"))
    assert [z.name for z in zips] == ["pronote-manager-abcdef1.zip"]  # l'ancien zip est retiré
    z = zipfile.ZipFile(zips[0])
    assert "pronote-manager/app/main.py" in z.namelist() and "pronote-manager/deploy/casaos-start.sh" in z.namelist()
    assert z.read("pronote-manager/app/VERSION").decode().strip() == sha


def test_night_auto_install(casaos, tmp_path, monkeypatch):
    root, sha = casaos
    u = up.Updater(tmp_path / "data", root=root)
    done = []
    monkeypatch.setattr(u, "install", lambda: done.append(1))
    u.tick(dt.datetime(2026, 12, 17, 14, 17))  # l'après-midi : on vérifie seulement
    assert not done and u.public()["new"]
    u.tick(dt.datetime(2026, 12, 18, 3, 17))
    assert done == [1]
    u.set_auto(False)
    u.tick(dt.datetime(2026, 12, 18, 4, 17))
    assert done == [1]


def test_not_casaos(tmp_path):
    u = up.Updater(tmp_path / "data", root=tmp_path / "rien")
    assert not u.available
    with pytest.raises(up.UpdateError):
        u.install(restart=False)


def test_no_downgrade(casaos, tmp_path, monkeypatch):
    """Code installé depuis une branche pas encore fusionnée : GitHub est « derrière », on ne touche à rien."""
    root, sha = casaos
    monkeypatch.setattr(up, "installed_version", lambda: "older-branch-commit")
    u = up.Updater(tmp_path / "data", root=root)
    info = u.check()
    assert not info["new"] and info["relation"] == "behind"
    done = []
    monkeypatch.setattr(u, "install", lambda: done.append(1))
    u.tick(dt.datetime(2026, 12, 18, 3, 17))
    assert not done
