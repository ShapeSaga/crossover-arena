"""31/12 : énigmes sur Instagram et TikTok = {cle}_reseaux.mp4 (miniature néon en 1re image). YouTube garde la boucle sans elle."""
from datetime import datetime, timezone

import pytest

from robot.etat import PROGRAMME, VALIDE
from robot.publieurs.base import ErreurPublication
from robot.publieurs.buffer import PublieurBuffer
from test_story import preparer
from test_youtube import monde  # noqa: F401

HEURE = "2026-11-22T17:00:00.000Z"


def enigme(monde, noms, **plus):
    o, s, t = monde
    b = preparer(o, t, noms)
    o.conf["publication"].update(miniature_au_debut=True, corrigees_depuis=None)
    o._reseaux = None
    f = o.etat.episodes["EP020"]
    f.update(creneau="2026-11-22T17:00:00+00:00", **plus)
    f["meta"].update(genre="enigme", miniature_s=1.0)
    return o, b, f


def posts(heure=HEURE):
    return {p: {"id": f"a-{p}", "message": f"programmé pour {heure}"} for p in ("youtube", "tiktok", "instagram")}


def test_chaque_reseau_a_sa_version(monde):
    o, b, f = enigme(monde, ["EP020.mp4", "EP020_reseaux.mp4"])
    o.publier_valides()
    vus = {p.plateforme: (p.video_url, p.miniature_ms) for p in b.crees}
    assert vus["instagram"] == vus["tiktok"] == ("https://x/EP020_reseaux.mp4", 1)
    assert vus["youtube"] == ("https://x/EP020.mp4", 1000)
    o.remplacer_enigmes()
    assert len(b.crees) == 3 and not b.supprimes


def test_combat_ou_version_absente_comme_avant(monde):
    o, b, f = enigme(monde, ["EP020.mp4"])
    o.publier_valides()
    assert {p.video_url for p in b.crees} == {"https://x/EP020.mp4"}
    o, b, f = enigme(monde, ["EP020.mp4", "EP020_reseaux.mp4"])
    f["meta"]["genre"] = "combat"
    o.publier_valides()
    assert {p.video_url for p in b.crees} == {"https://x/EP020.mp4"}


def test_deja_programmee_remplacee_une_seule_fois(monde):
    o, b, f = enigme(monde, ["EP020.mp4", "EP020_reseaux.mp4"], statut=PROGRAMME, programme=posts())
    o.remplacer_enigmes()
    assert sorted(b.supprimes) == ["a-instagram", "a-tiktok"] and len(b.crees) == 2
    assert all(p.date == datetime(2026, 11, 22, 17, tzinfo=timezone.utc) for p in b.crees)
    assert f["statut"] == PROGRAMME and f["programme"]["youtube"]["id"] == "a-youtube"
    o.remplacer_enigmes()
    assert len(b.crees) == 2


def test_jamais_republier_ce_qui_est_sorti(monde):
    """EP200 : sortie sur TikTok le 30/12, mais son créneau est passé au 07/01 pour les autres réseaux."""
    o, b, f = enigme(monde, ["EP020_reseaux.mp4"], statut=VALIDE, programme=posts("2026-11-20T17:00:00.000Z"))
    o.remplacer_enigmes()
    assert not b.supprimes and not b.crees
    f.update(statut=PROGRAMME, programme=posts("2026-11-21T10:10:00.000Z"), creneau="2026-11-21T10:10:00+00:00")   # dans 10 min
    o.remplacer_enigmes()
    assert not b.supprimes and not b.crees


def test_echecs(monde):
    o, b, f = enigme(monde, ["EP020_reseaux.mp4"], statut=PROGRAMME, programme=posts())
    def rate(*a): raise ErreurPublication("panne", temporaire=True)
    bon, b.programmer = b.programmer, rate
    o.remplacer_enigmes()                                               # supprimé mais pas recréé
    assert f["statut"] == VALIDE and set(f["programme"]) == {"youtube"}
    b.programmer = bon
    o.publier_valides()
    assert f["statut"] == PROGRAMME and {p.video_url for p in b.crees} == {"https://x/EP020_reseaux.mp4"}
    o, b, f = enigme(monde, ["EP020_reseaux.mp4"], statut=PROGRAMME, programme=posts())
    b.supprimer = rate                                                  # pas supprimé : jamais de doublon
    o.remplacer_enigmes()
    assert not b.crees and f["statut"] == PROGRAMME and len(f["programme"]) == 3


def test_post_supprime_oublie_par_l_anti_doublon():
    b = PublieurBuffer.__new__(PublieurBuffer)
    b._file = {"tiktok": [{"id": "x"}, {"id": "y"}]}
    b.gql = lambda *a, **k: {"deletePost": {"__typename": "DeletePostSuccess"}}
    b.supprimer("x")
    assert b._file == {"tiktok": [{"id": "y"}]}


def test_sans_miniature_le_post_deja_programme_est_refait_une_fois(monde):
    """01/01 : Chahine ne veut plus la miniature au début ; les posts déjà chez Buffer passent à la vidéo nue."""
    avec = {p: {**x, "reseaux": True} if p != "youtube" else x for p, x in posts().items()}
    o, b, f = enigme(monde, ["EP020.mp4", "EP020_reseaux.mp4"], statut=PROGRAMME, programme=avec)
    o.conf["publication"]["miniature_au_debut"] = False
    o.remplacer_enigmes()
    assert sorted(b.supprimes) == ["a-instagram", "a-tiktok"]
    assert {(p.video_url, p.miniature_ms) for p in b.crees} == {("https://x/EP020.mp4", 1000)} and len(b.crees) == 2
    assert f["statut"] == PROGRAMME and not any(x.get("reseaux") for x in f["programme"].values())
    o.remplacer_enigmes()
    assert len(b.crees) == 2


def test_sans_miniature_rien_ne_bouge_si_deja_sorti(monde):
    avec = {p: {**x, "reseaux": True} for p, x in posts("2026-11-20T17:00:00.000Z").items()}
    o, b, f = enigme(monde, ["EP020.mp4", "EP020_reseaux.mp4"], statut=PROGRAMME, programme=avec)
    o.conf["publication"]["miniature_au_debut"] = False
    o.remplacer_enigmes()
    assert not b.supprimes and not b.crees


def test_reglage_du_vrai_robot():
    from robot.config import charger_config
    assert charger_config()["publication"]["miniature_au_debut"] is False


def test_sans_miniature_attend_la_video_corrigee(monde):
    avec = {p: {**x, "reseaux": True} for p, x in posts().items()}
    o, b, f = enigme(monde, ["EP020.mp4"], statut=PROGRAMME, programme=avec)
    o.conf["publication"].update(miniature_au_debut=False, corrigees_depuis="2026-11-21T00:00:00+00:00")
    o._dates = {"EP020.mp4": "2026-11-20T00:00:00Z"}
    o.remplacer_enigmes()
    assert not b.supprimes and not b.crees
    o._dates = {"EP020.mp4": "2026-11-21T08:00:00Z"}
    o.remplacer_enigmes()
    assert sorted(b.supprimes) == ["a-instagram", "a-tiktok"] and len(b.crees) == 2
