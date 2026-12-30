"""Story Instagram « NEW REEL » programmée 1 h après le Reel, si le PC a déposé {cle}_story.mp4."""
from datetime import datetime, timezone

from robot.etat import VALIDE
from test_replanifier import FauxBuffer
from test_youtube import monde  # noqa: F401


class FauxHeberg:
    def __init__(self, noms): self.noms = noms
    def lister(self): return [{"name": n, "browser_download_url": f"https://x/{n}"} for n in self.noms]
    def deposer(self, *a, **k): return {"url": "https://x/v.mp4"}


def preparer(o, t, noms):
    t[0] = datetime(2026, 11, 21, 10, 0, tzinfo=timezone.utc)
    b = FauxBuffer()
    o._publieurs = {p: b for p in ("youtube", "tiktok", "instagram")}
    o._heberg = FauxHeberg(noms)
    o.etat.episodes.clear()
    o.etat.episodes["EP020"] = {"statut": VALIDE, "creneau": "2026-11-21T20:00:00+00:00", "meta": {"titre": "T", "hashtags": []},
                                "message_id": 1, "video_url": "https://x/EP020.mp4", "programme": {}}
    return b


def test_story_une_heure_apres_le_reel(monde):
    o, s, t = monde
    b = preparer(o, t, ["EP020.mp4", "EP020_story.mp4"])
    o.publier_valides()
    stories = [p for p in b.crees if p.story]
    assert len(stories) == 1 and stories[0].plateforme == "instagram"
    assert stories[0].date.isoformat() == "2026-11-21T21:00:00+00:00"
    assert stories[0].video_url == "https://x/EP020_story.mp4"
    assert o.etat.episodes["EP020"]["story"]["id"]
    o.publier_episode("EP020", o.etat.episodes["EP020"], dict(o.etat.episodes["EP020"]["meta"], id="EP020"))
    assert len([p for p in b.crees if p.story]) == 1                    # jamais deux fois


def test_pas_de_story_sans_video_story(monde):
    o, s, t = monde
    b = preparer(o, t, ["EP020.mp4"])
    o.publier_valides()
    assert not [p for p in b.crees if p.story] and "story" not in o.etat.episodes["EP020"]


def test_story_pour_video_deja_programmee(monde):
    from robot.etat import PROGRAMME
    o, s, t = monde
    b = preparer(o, t, ["EP020.mp4", "EP020_story.mp4"])
    f = o.etat.episodes["EP020"]
    f["statut"], f["programme"] = PROGRAMME, {p: {"id": p} for p in ("youtube", "tiktok", "instagram")}
    o.publier_valides()
    assert [p.date.isoformat() for p in b.crees if p.story] == ["2026-11-21T21:00:00+00:00"]
    o.publier_valides()
    assert len(b.crees) == 1


def test_file_pleine_ou_story_lointaine_ne_prend_pas_la_place_d_une_video(monde):
    """30/12 : les stories remplissaient la file Instagram (10 posts) et l'énigme du jour n'est pas sortie."""
    from robot.etat import PROGRAMME
    o, s, t = monde
    b = preparer(o, t, ["EP020.mp4", "EP020_story.mp4"])
    f = o.etat.episodes["EP020"]
    f["statut"], f["programme"] = PROGRAMME, {p: {"id": p} for p in ("youtube", "tiktok", "instagram")}
    b.places_disponibles = lambda p: 0
    for _ in range(4):
        o.publier_valides()
    assert not b.crees and not f.get("story_abandon") and not f.get("story_refus")
    b.places_disponibles = lambda p: 1
    f["creneau"] = "2026-11-22T20:00:00+00:00"                          # dans 34 h : trop tôt
    o.publier_valides()
    assert not b.crees
    t[0] = datetime(2026, 11, 22, 9, 0, tzinfo=timezone.utc)
    o.publier_valides()
    assert [p.story for p in b.crees] == [True]


def test_la_video_passe_avant_les_stories(monde):
    from robot.etat import PROGRAMME
    o, s, t = monde
    b = preparer(o, t, ["EP019_story.mp4"])
    o.etat.episodes["EP019"] = {**o.etat.episodes["EP020"], "statut": PROGRAMME, "programme": {p: {"id": p} for p in ("youtube", "tiktok", "instagram")}}
    b.places_disponibles = lambda p: 1 - sum(x.plateforme == p for x in b.crees)
    o.publier_valides()
    assert [x.episode_id for x in b.crees if x.plateforme == "instagram"] == ["EP020"]
