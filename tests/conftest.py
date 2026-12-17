import pytest
from starlette.testclient import TestClient

_init = TestClient.__init__


@pytest.fixture(autouse=True)
def parent_profile(monkeypatch):
    """Par défaut, les tests naviguent en profil « parent » (choix du premier lancement déjà fait)."""
    def init(self, *args, **kwargs):
        _init(self, *args, **kwargs)
        self.cookies.set("profil", "parent")
    monkeypatch.setattr(TestClient, "__init__", init)
