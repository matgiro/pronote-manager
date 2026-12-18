"""Faux client Pronote pour les tests (aucun accès réseau)."""

MARKED: list = []  # éléments marqués lus dans le faux Pronote
import datetime as dt
from types import SimpleNamespace as NS


PDF = b"%PDF-1.4 faux pdf de test"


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
            NS(name="Trimestre 1", id="P1", start=dt.datetime(t.year - 1, 9, 1), end=dt.datetime(t.year + 1, 1, 1), grades=[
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
            NS(date=nxt + dt.timedelta(days=5), subject=subj("Mathématiques"),
               description="Interro sur les suites (chapitre 4)", done=False,
               files=[NS(type=1, name="fiche-suites.pdf", data=PDF)]),
        ]

    def lessons(self, start, end):
        from app.summary import next_school_day
        nxt = next_school_day(self.today)
        at = lambda h: dt.datetime.combine(nxt, dt.time(h))
        mk = lambda h, s, num=0, canceled=False, status=None, test=False: NS(
            id=f"L{h}{s}", start=at(h), end=at(h + 1), subject=subj(s), teacher_name="M. X",
            classroom="B12", canceled=canceled, status=status, num=num, test=test)
        return [mk(8, "Maths"), mk(9, "SVT", num=0), mk(9, "Physique", num=1, test=True),
                mk(10, "EPS", canceled=True, status="Prof. absent")]

    def get_week(self, date):
        return 1

    def post(self, function, *args, **kwargs):
        if function == "PagePresence":
            d = (self.today - dt.timedelta(days=1)).strftime("%d/%m/%Y")
            return {"dataSec": {"data": {"listeAbsences": {"V": [
                {"N": "O1", "G": 46, "L": "Oubli de matériel", "date": {"_T": 7, "V": d + " 10:00:00"},
                 "commentaire": "Pas de calculatrice", "matiere": {"V": {"L": "MATHEMATIQUES"}},
                 "demandeur": {"V": {"L": "M. Dupont"}}},
                {"N": "O2", "G": 46, "L": "Travail non fait", "date": {"_T": 7, "V": d + " 11:00:00"}, "estLue": True,
                 "commentaire": "Exercices non faits", "matiere": {"V": {"L": "ANGLAIS"}}},
                {"N": "A1", "G": 13, "L": "Absence", "date": {"_T": 7, "V": d + " 08:00:00"}},
            ]}}}}
        raise RuntimeError("pas de cahier de textes dans le faux client")

    def information_and_surveys(self, date_from=None, date_to=None, only_unread=False):
        t = dt.datetime.combine(self.today, dt.time(8, 15))
        mk = lambda i, title, days, text, read=False: NS(
            id=i, title=title, author="Principal adjoint", read=read, survey=False, category="Information",
            start_date=t - dt.timedelta(days=days), creation_date=t - dt.timedelta(days=days), content=text,
            attachments=[NS(name="circulaire.pdf", url="https://exemple/circulaire.pdf")] if i == "i1" else [],
            mark_as_read=lambda status: MARKED.append(("info", i, status)))
        coupon = self.today + dt.timedelta(days=5)
        return [mk("i1", "Conseil de classe", 0, "Le conseil de classe aura lieu jeudi à 17h. "
                   f"Merci de rendre le coupon réponse avant le {coupon:%d/%m}."),
                mk("i2", "Photo de classe", 3, "Les photos sont disponibles.", read=True),
                mk("i3", "Rentrée", 60, "Bonne rentrée")]

    def discussions(self, only_unread=False):
        t = dt.datetime.combine(self.today, dt.time(9, 30))
        msg = lambda author, days, text: NS(author=author, created=t - dt.timedelta(days=days), content=text)
        mark = lambda d: (lambda read: MARKED.append(("discussion", d, read)))
        return [
            NS(id="d1", mark_as=mark("d1"), subject="Sortie au musée", creator="Mme Martin", unread=2, closed=False, labels=[],
               messages=[msg("Mme Martin", 2, "Bonjour,\n\nSortie le 18/12, autorisation à signer avant vendredi."),
                         msg(None, 1, "Merci, c'est noté."), msg("Mme Martin", 0, "Prévoir 5 € et un pique-nique.")]),
            NS(id="d2", subject="", creator=None, unread=0, closed=False, labels=[],
               messages=[msg(None, 3, "Question sur les devoirs")]),
            NS(id="d3", subject="Vieux message", creator="M. X", unread=0, closed=True, labels=[],
               messages=[msg("M. X", 90, "Rentrée")]),
            NS(id="d4", subject="Brouillon", creator=None, unread=0, closed=False, labels=["Drafts"],
               messages=[msg(None, 0, "brouillon")]),
        ]
