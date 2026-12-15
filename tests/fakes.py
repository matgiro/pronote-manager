"""Faux client Pronote pour les tests (aucun accès réseau)."""
import datetime as dt
from types import SimpleNamespace as NS


def subj(name):
    return NS(name=name)


class LockedPeriod:
    name = "Bloquée"

    @property
    def grades(self):
        raise RuntimeError("période non consultable")


class FakeClient:
    def __init__(self, today: dt.date):
        self.today = today
        t = today
        g = lambda i, d, s, v, o, avg: NS(id=i, date=d, subject=subj(s), grade=v, out_of=o,
                                          average=avg, coefficient="1", comment="")
        self.periods = [
            NS(name="Trimestre 1", grades=[
                g("1", t - dt.timedelta(days=1), "Mathématiques", "15", "20", "11,5"),
                g("2", t - dt.timedelta(days=40), "Anglais", "12", "20", None),
            ]),
            NS(name="Semestre 1", grades=[g("1", t - dt.timedelta(days=1), "Mathématiques", "15", "20", "11,5")]),
            LockedPeriod(),
        ]

    def homework(self, start, end):
        nxt = self.today + dt.timedelta(days=1)
        return [
            NS(date=nxt, subject=subj("Français"), description="Lire le chapitre 3", done=False),
            NS(date=nxt, subject=subj("Histoire"), description="Fiche", done=True),
        ]

    def lessons(self, start, end):
        nxt = self.today + dt.timedelta(days=1)
        at = lambda h: dt.datetime.combine(nxt, dt.time(h))
        mk = lambda h, s, num=0, canceled=False, status=None: NS(
            start=at(h), end=at(h + 1), subject=subj(s), teacher_name="M. X", classroom="B12",
            canceled=canceled, status=status, num=num)
        return [mk(8, "Maths"), mk(9, "SVT", num=0), mk(9, "Physique", num=1),
                mk(10, "EPS", canceled=True, status="Prof. absent")]

    def discussions(self, only_unread=False):
        return [NS(unread=2)]
