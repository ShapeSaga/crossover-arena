"""02/01 : essai d'une semaine, une énigme de map remplace le combat de 2 h. Retour automatique, aucune vidéo déjà confiée ne bouge."""
from datetime import date, datetime, timedelta, timezone

from robot import planning
from robot.etat import ENVOYE, PROGRAMME, VALIDE
from test_enigmes import CAD
from test_semaine import etat_vide, orch, paris

ESSAI = {"du": "2026-10-28", "au": "2026-11-03", "creneaux": ["21:00"], "creneaux_trouve5": ["02:00", "23:00"]}


def iso(j, h, mois=10):
    return paris(j, h).replace(month=mois).astimezone(timezone.utc).isoformat()


def monde(tmp_path):
    o, pub = orch(tmp_path, paris(26, 9), etat_vide(tmp_path))
    o.conf["cadence"] = {**CAD, "creneaux_trouve5": ["23:00"], "essai": ESSAI}
    return o, pub


def ep(creneau, statut=VALIDE, genre=None, **plus):
    return {"statut": statut, "creneau_prevu": creneau, "programme": {}, "titre": "x", "message_id": 1, "test": False,
            "meta": {"titre": "x", **({"genre": genre} if genre else {})}, **plus}


def heures(jour, g):
    return [c.strftime("%H:%M") for c in planning.creneaux_du_jour(jour, planning.cadence_de({**CAD, "creneaux_trouve5": ["23:00"], "essai": ESSAI}, g))]


def test_heures_pendant_et_apres():
    for j in (date(2026, 10, 27), date(2026, 11, 4)):
        assert heures(j, "combat") == ["02:00", "21:00"] and heures(j, "trouve5") == ["23:00"]
    for j in (date(2026, 10, 28), date(2026, 11, 3)):
        assert heures(j, "combat") == ["21:00"] and heures(j, "trouve5") == ["02:00", "23:00"] and heures(j, "enigme") == ["18:00"]


def test_deplacement_une_seule_fois_et_sans_doublon(tmp_path):
    o, pub = monde(tmp_path)
    e = o.etat.episodes
    e["EP001"] = ep(iso(28, 2))                                                     # combat en réserve : change de place
    e["EP002"] = ep(iso(28, 21))                                                    # heure gardée
    e["EP003"] = ep(iso(29, 2), PROGRAMME)   # chez Buffer : ne bouge pas
    e["EP003"].update(creneau=iso(29, 2), programme={"tiktok": {"id": "b"}})
    e["EP004"] = ep(iso(30, 2))                                                     # déjà chez YouTube : ne bouge pas
    e["EP005"] = ep(iso(31, 2), ENVOYE)                                             # attend le ✅ : change de place, reste à valider
    for n, j in ((6, 27), (7, 28), (8, 29)):
        e[f"EP00{n}"] = ep(iso(j, 23), genre="trouve5")
    o.etat.donnees["chaines_youtube"] = {"crossover": {"videos": {"EP004": {"id": "y", "statut": "private"}}}}
    o.appliquer_essai()
    place = {c: datetime.fromisoformat(f["creneau_prevu"]).astimezone(paris(26, 9).tzinfo) for c, f in e.items()}
    assert place["EP002"] == paris(28, 21) and place["EP003"] == paris(29, 2) and place["EP004"] == paris(30, 2)
    assert place["EP001"] == paris(29, 21) and place["EP005"] == paris(30, 21) and e["EP005"]["statut"] == ENVOYE
    assert [place[c] for c in ("EP006", "EP007", "EP008")] == [paris(27, 23), paris(28, 2), paris(28, 23)]
    assert len(set(place.values())) == len(place)
    avant, n = dict(place), len(o.bot.messages)
    o.appliquer_essai()
    assert len(o.bot.messages) == n and all(datetime.fromisoformat(e[c]["creneau_prevu"]) == avant[c] for c in e)


def test_sans_essai_rien_ne_change(tmp_path):
    o, _ = monde(tmp_path)
    o.conf["cadence"].pop("essai")
    o.etat.episodes["EP001"] = ep(iso(28, 2))
    o.appliquer_essai()
    assert o.etat.episodes["EP001"]["creneau_prevu"] == iso(28, 2)


def test_confiee_en_partie_retiree_de_buffer_ou_laissee(tmp_path):
    from types import SimpleNamespace
    from robot.publieurs.base import ErreurPublication
    o, _ = monde(tmp_path)
    retires = []

    def supprimer(x):
        if x == "panne":
            raise ErreurPublication("non", temporaire=True)
        retires.append(x)
    o._publieurs = {"tiktok": SimpleNamespace(supprimer=supprimer)}
    for c, j, x in (("EP001", 28, "a"), ("EP002", 29, "panne")):
        o.etat.episodes[c] = ep(iso(j, 2))
        o.etat.episodes[c].update(creneau=iso(j, 2), programme={"tiktok": {"id": x}})
    o.appliquer_essai()
    e = o.etat.episodes
    assert retires == ["a"] and e["EP001"]["programme"] == {} and e["EP001"]["creneau"] is None and e["EP001"]["creneau_prevu"] != iso(28, 2)
    assert e["EP002"]["creneau"] == iso(29, 2) and e["EP002"]["programme"]["tiktok"]["id"] == "panne"
