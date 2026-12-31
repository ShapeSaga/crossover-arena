"""31/12 : la miniature d'un Short envoyé en direct doit vraiment être dans la grille des Shorts (EP134, 138, 179, 201 ne l'avaient pas)."""
from datetime import datetime, timedelta, timezone

from robot.etat import PROGRAMME, PUBLIE
from robot.youtube import POSES_MAX, MiniaturesYouTube
from test_youtube import Rep, monde  # noqa: F401

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)


def preparer(monde, creneau, **plus):
    o, s, t = monde
    t[0], s.visible, s.poses, s.vues = T0, False, [], 0
    o.etat.episodes.clear()
    f = o.etat.episodes["EP050"] = {"statut": PUBLIE, "creneau": creneau.isoformat(), "message_id": 1, "programme": {}, **plus}
    o.etat.donnees["chaines_youtube"] = {"crossover": {"videos": {"EP050": {"id": "VID42"}}}}
    normal = s.request

    def request(methode, url, **kw):
        if "i.ytimg.com" in url:
            assert url.endswith("/VID42/sardefault.jpg")
            s.vues += 1
            return Rep({}, 200 if s.visible else 404)
        return normal(methode, url, **kw)
    s.request = request
    return o, s, t, f, MiniaturesYouTube(o)


def test_reposee_jusqu_a_ce_qu_elle_soit_visible(monde):
    o, s, t, f, m = preparer(monde, T0 - timedelta(hours=2))
    m.controler_grille("AT"); m.controler_grille("AT")
    assert len(s.poses) == 1                                            # YouTube a 20 min pour traiter
    t[0] += timedelta(minutes=25); m.controler_grille("AT")
    assert len(s.poses) == 2
    s.visible = True; t[0] += timedelta(minutes=25); m.controler_grille("AT")
    assert f["grille_yt"] is True and len(s.poses) == 2
    vues = s.vues; m.controler_grille("AT")
    assert s.vues == vues                                               # plus jamais contrôlée


def test_avant_la_sortie_une_seule_pose_apres_le_traitement(monde):
    o, s, t, f, m = preparer(monde, T0 + timedelta(hours=5), statut=PROGRAMME)
    o.etat.donnees["chaines_youtube"]["crossover"]["videos"]["EP050"]["envoye_le"] = T0.isoformat()
    m.controler_grille("AT")
    assert not s.poses                                                  # vient d'être envoyée
    for _ in range(3):
        t[0] += timedelta(minutes=30); m.controler_grille("AT")
    assert len(s.poses) == 1 and s.vues == 0
    t[0] = T0 + timedelta(hours=5, minutes=5); s.visible = True; m.controler_grille("AT")
    assert f["grille_yt"] is True


def test_alerte_si_rien_n_y_fait_et_videos_anciennes_laissees(monde):
    o, s, t, f, m = preparer(monde, T0 - timedelta(hours=2))
    avant = len(s.messages)
    for _ in range(POSES_MAX + 3):
        m.controler_grille("AT"); t[0] += timedelta(minutes=25)
    assert len(s.poses) == POSES_MAX and len(s.messages) == avant + 1
    o, s, t, f, m = preparer(monde, T0 - timedelta(days=12))
    m.controler_grille("AT")
    assert not s.poses and s.vues == 0


def test_video_effacee_ne_bloque_pas_les_autres(monde):
    o, s, t, f, m = preparer(monde, T0 - timedelta(hours=2))
    o.etat.episodes["EP049"] = dict(f, youtube_id="VID42", poses_yt={"n": 0})
    bon, n = s.request, [0]

    def request(methode, url, **kw):
        if "thumbnails/set" in url:
            n[0] += 1
            if n[0] == 1:
                return Rep({"error": "videoNotFound"}, 404)
        return bon(methode, url, **kw)
    s.request = request
    m.controler_grille("AT")
    assert s.poses == ["VID42"]
