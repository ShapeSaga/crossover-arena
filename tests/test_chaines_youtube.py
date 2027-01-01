"""2e Short du jour sur les 4 chaînes. FAUX serveurs (Telegram, réceptionniste, Google, GitHub) : aucune vraie clé."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from robot import chaines_youtube, reseau
from robot.config import Secrets, charger_config
from robot.etat import Etat
from robot.orchestrateur import Orchestrateur

reseau.dormir = lambda s: None
RELAIS = "https://relais.test"
T0 = datetime(2026, 12, 27, 7, 0, tzinfo=timezone.utc)
SOIR = "2026-12-27T19:00:00+00:00"


class Rep:
    def __init__(self, donnees, statut=200, contenu=None, entetes=None):
        self._d, self.status_code, self.headers = donnees, statut, entetes or {}
        self.text = json.dumps(donnees); self.ok = statut < 400
        self.content = contenu if contenu is not None else self.text.encode()

    def json(self):
        return self._d


def fiche(creneau=SOIR, **k):
    return {"statut": "programme", "creneau": creneau, "programme": {"tiktok": {"id": "1"}}, "abandon": {"youtube": True},
            "video_url": "https://github.com/x/releases/download/videos/E.mp4", "envoye_le": creneau, "message_id": 1, "titre": "T",
            "meta": {"titre": "The Duck", "legende": "L", "hashtags": ["#shorts"]}, **k}


class Faux:
    def __init__(self):
        self.headers, self.kv, self.messages, self.ouvertures, self.envois, self.poses = {}, {}, [], [], [], []
        self.titre, self.refus, self.coupure, self.en_ligne = {}, False, False, []
        self.gardees = {"VIEUX"}
        self.visible, self.sans_droit, self.demandes = False, False, 0
        self.depots = {d: {"EP001": fiche()} for d in ("shape-saga", "swamp-replay", "kevin-got-cooked")}

    def request(self, methode, url, **kw):
        if "api.telegram.org" in url:
            self.messages.append(kw.get("json") or kw.get("data"))
            return Rep({"ok": True, "result": {"message_id": 1}})
        if url.startswith(RELAIS):
            chemin, _, c = url[len(RELAIS):].partition("?c=")
            if methode == "GET":
                return Rep({"code": self.kv.get("code" + c), "refresh": self.kv.get("refresh" + c)})
            if chemin == "/youtube/jeton":
                self.kv["refresh" + c] = kw["json"]["refresh"]
            else:
                self.kv.pop({"/youtube/code-lu": "code", "/youtube/oubli": "refresh"}[chemin] + c, None)
            return Rep({"ok": True})
        if url == "https://oauth2.googleapis.com/token":
            qui = (kw["data"].get("code") or kw["data"].get("refresh_token")).split("-")[1]
            return Rep({"refresh_token": f"RTsecret-{qui}", "access_token": f"ATsecret-{qui}"})
        if "raw.githubusercontent.com" in url:
            depot = url.split("/")[4]
            if url.endswith("config.yaml"):
                return Rep({}, contenu=b"publication: {contenu_ia: false, buffer: {youtube_categorie: '20'}}")
            return Rep({"episodes": self.depots[depot]})
        if url.endswith("youtube/v3/channels"):
            qui = kw["headers"]["Authorization"].split("-")[1]
            if kw["params"]["part"] == "contentDetails":
                return Rep({"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU-" + qui}}}]})
            return Rep({"items": [{"snippet": {"title": self.titre.get(qui, {"shape": "Shape Saga", "swamp": "SwampReplay", "kevin": "kevingotcooked", "cross": "Crossover Arena"}[qui])}}]})
        if url.endswith("youtube/v3/videos") and methode == "GET":
            return Rep({"items": [{"id": x} for x in kw["params"]["id"].split(",") if x in self.gardees]})
        if url.endswith("youtube/v3/playlistItems"):
            return Rep({"items": [{"snippet": {"title": a, "publishedAt": b, "resourceId": {"videoId": (*r, "DEJA")[2]}}} for r in self.en_ligne for a, b in [r[:2]]]})
        if "releases/download" in url:
            return Rep({}, contenu=b"mp4")
        if "i.ytimg.com" in url:
            return Rep({}, 200 if self.visible else 404)
        if "thumbnails/set" in url:
            self.demandes += 1
            if self.sans_droit:
                return Rep({"error": "The authenticated user doesn't have permissions to upload and set custom video thumbnails."}, 403)
            self.poses.append(kw["params"]["videoId"]); return Rep({})
        if "upload/youtube/v3/videos" in url:
            if self.refus:
                return Rep({"error": "quota"}, 403)
            self.ouvertures.append((kw["headers"]["Authorization"].split("-")[1], kw["json"]))
            return Rep({}, entetes={"Location": "https://envoi.test/1"})
        if url == "https://envoi.test/1":
            self.envois.append(self.ouvertures[-1][0])
            return Rep({"error": "x"}, 500) if self.coupure else Rep({"id": f"V{len(self.envois)}", "status": self.ouvertures[-1][1]["status"]})
        raise AssertionError(f"appel inattendu : {methode} {url}")


@pytest.fixture
def monde(tmp_path, monkeypatch):
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid"); monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "GOCSPX-secret")
    monkeypatch.setattr(Orchestrateur, "adresse_relais", lambda self: RELAIS)
    monkeypatch.setattr(chaines_youtube, "extraire", lambda video, seconde: b"image a %.1f" % seconde)
    s, t = Faux(), [T0]
    o = Orchestrateur(config=charger_config(), secrets=Secrets("tok", "42", "buf", "ghp", "ShapeSaga/crossover-arena"),
                      etat=Etat(tmp_path / "etat.json"), session=s, maintenant=lambda: t[0], dossier_episodes=tmp_path)
    s.kv["refresh"] = "RTsecret-cross"
    return o, s, t


def test_un_message_trois_boutons_puis_chaque_chaine_recoit_sa_video(monde):
    o, s, _ = monde
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert len(s.messages) == 1 and len(s.messages[0]["reply_markup"]["inline_keyboard"]) == 3 and not s.envois
    liens = [b[0]["url"] for b in s.messages[0]["reply_markup"]["inline_keyboard"]]
    assert [x.rsplit("state=", 1)[1].split(".")[1] for x in liens] == ["shape", "swamp", "kevin"]
    for c in ("shape", "swamp", "kevin"):
        s.kv["code" + c] = f"CODE-{c}"
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape", "swamp", "kevin"]                              # une fois chacune, sur la bonne chaîne
    st = s.ouvertures[0][1]
    assert st["status"]["publishAt"] == "2026-12-27T19:00:00Z" and st["status"]["privacyStatus"] == "private"
    assert st["snippet"]["description"].endswith("#shorts") and st["snippet"]["categoryId"] == "20"
    assert "secret" not in json.dumps(o.etat.donnees) + json.dumps(s.messages)


def test_mauvaise_chaine_refusee(monde):
    o, s, _ = monde
    s.kv["codeshape"], s.titre["shape"] = "CODE-shape", "Crossover Arena"
    chaines_youtube.cycle(o)
    assert "refreshshape" not in s.kv and not s.envois and "Crossover Arena" in s.messages[0]["text"]


def test_crossover_utilise_l_autorisation_deja_donnee(monde):
    o, s, _ = monde
    s.depots = {k: {} for k in s.depots}
    o.etat.episodes.update(EP1=fiche(), EP2=fiche(youtube_direct="public"), EP3=fiche(abandon=None),
                           EP4=fiche((T0 + timedelta(days=3)).isoformat()), EP5=fiche((T0 - timedelta(hours=49)).isoformat()),
                           EP6=fiche((T0 - timedelta(hours=1)).isoformat()), EP7=fiche(statut="envoye"))
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["cross", "cross"] and s.poses == ["V1", "V2"]
    assert s.ouvertures[0][1]["status"]["privacyStatus"] == "public" and "publishAt" not in s.ouvertures[0][1]["status"]
    assert set(o.etat.donnees["chaines_youtube"]["crossover"]["videos"]) == {"EP1", "EP6"}


def test_refus_trois_essais_coupure_jamais_renvoyee(monde):
    o, s, _ = monde
    s.kv["refreshshape"], s.refus = "RTsecret-shape", True
    o.etat.donnees["chaines_youtube"] = {"shape": {"autorise_le": T0.isoformat()}}
    for _i in range(5):
        chaines_youtube.cycle(o)
    v = o.etat.donnees["chaines_youtube"]["shape"]["videos"]["EP001"]
    assert v["essais"] == 3 and v["statut"].startswith("échec") and not s.envois
    v.clear(); s.refus, s.coupure = False, True
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape"]


def test_un_depot_en_panne_ne_bloque_pas_les_autres(monde):
    o, s, _ = monde
    s.kv.update(refreshswamp="RTsecret-swamp"); del s.depots["shape-saga"]
    o.etat.donnees["chaines_youtube"] = {"swamp": {"autorise_le": T0.isoformat()}}
    chaines_youtube.cycle(o)
    assert s.envois == ["swamp"]


@pytest.mark.parametrize("deja", [False, True])
def test_jeton_d_une_autre_chaine_jamais_utilise(monde, deja):
    """26/12 : l'ancien réceptionniste ignorait « ?c= » et rendait le jeton de Crossover pour toutes les chaînes."""
    o, s, _ = monde
    for c in ("shape", "swamp", "kevin"):
        s.kv["refresh" + c] = "RTsecret-cross"
        if deja:
            o.etat.donnees.setdefault("chaines_youtube", {})[c] = {"autorise_le": T0.isoformat()}
    chaines_youtube.cycle(o)
    assert not s.envois


def test_video_partie_sur_la_mauvaise_chaine_renvoyee_une_fois(monde):
    o, s, _ = monde
    s.kv["refreshshape"] = "RTsecret-shape"
    o.etat.donnees["chaines_youtube"] = {"shape": {"autorise_le": T0.isoformat(), "videos": {"EP001": {"id": "968shVpK8g8", "statut": "private"}}}}
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape"]


def test_short_rate_par_buffer_part_en_direct_une_fois(monde):
    """28/12 : Buffer gratuit ne publie plus les Shorts. Absent 20 min après son heure -> envoi direct ; présent -> rien."""
    o, s, t = monde
    s.kv["refreshshape"] = "RTsecret-shape"
    o.etat.donnees["chaines_youtube"] = {"shape": {"autorise_le": T0.isoformat()}}
    buffer = dict(programme={"youtube": {"id": "b"}}, abandon=None)
    creneau = datetime.fromisoformat(SOIR)
    s.depots = {k: {} for k in s.depots}
    s.depots["shape-saga"] = {"EP001": fiche(**buffer)}
    s.en_ligne = [("The Duck", "2026-12-01T19:00:00Z")]                          # ancien Short au même titre : ne compte pas
    for t[0] in (creneau - timedelta(hours=1), creneau + timedelta(minutes=10)):
        chaines_youtube.cycle(o)
    assert not s.envois                                                         # Buffer a encore sa chance
    t[0] = creneau + timedelta(minutes=30)
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape"] and s.ouvertures[0][1]["status"]["privacyStatus"] == "public"
    s.depots["shape-saga"] = {"EP002": fiche(**buffer), "EP003": fiche((creneau - timedelta(hours=25)).isoformat(), **buffer)}
    s.en_ligne = [("The Duck", "2026-12-27T19:01:00Z")]
    chaines_youtube.cycle(o)
    assert s.envois == ["shape"]
    assert o.etat.donnees["chaines_youtube"]["shape"]["videos"]["EP002"].items() >= {"id": "DEJA", "statut": "sorti par Buffer"}.items()


def test_instagram_en_attente_ne_bloque_pas_youtube(monde):
    """30/12 : l'énigme restait « valide » faute de place sur Instagram, et YouTube ne partait pas."""
    o, s, _ = monde
    s.depots = {k: {} for k in s.depots}
    o.etat.episodes.update(EP1=fiche(statut="valide"), EP2=fiche(statut="valide", abandon=None))
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["cross"] and set(o.etat.donnees["chaines_youtube"]["crossover"]["videos"]) == {"EP1"}


# ---------------------------------------------------------------------- 31/12 : miniatures des 4 chaînes, vidéos absentes
def seule_shape(monde, **episodes):
    o, s, t = monde
    s.kv["refreshshape"] = "RTsecret-shape"
    s.depots = {k: {} for k in s.depots}
    s.depots["shape-saga"] = episodes
    o.etat.donnees["chaines_youtube"] = {"shape": {"autorise_le": T0.isoformat()}}
    return o, s, t


def test_miniature_des_autres_chaines_posee_puis_controlee(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    chaines_youtube.cycle(o)
    assert s.envois == ["shape"] and not s.poses                                # YouTube traite encore la vidéo
    t[0] += timedelta(minutes=25); chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.poses == ["V1"]
    t[0] = datetime.fromisoformat(SOIR) + timedelta(minutes=25); s.visible = True
    s.en_ligne = [("The Duck", SOIR)]
    chaines_youtube.cycle(o)
    assert o.etat.donnees["chaines_youtube"]["shape"]["videos"]["EP001"]["grille_yt"] is True and s.poses == ["V1"]


def test_chaine_sans_droit_aux_miniatures_une_seule_alerte(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    s.sans_droit = True
    for _ in range(4):
        chaines_youtube.cycle(o); t[0] += timedelta(minutes=25)
    assert len([m for m in s.messages if "numéro de téléphone" in m["text"]]) == 1 and s.demandes == 1
    s.sans_droit = False; t[0] += timedelta(hours=2)
    chaines_youtube.cycle(o)
    assert s.poses == ["V1"] and not o.etat.donnees["miniatures_refusees"]      # numéro validé : ça repart tout seul


def test_deux_videos_au_meme_titre_chacune_son_short(monde):
    b = dict(programme={"youtube": {"id": "b"}}, abandon=None, statut="publie")
    o, s, t = seule_shape(monde, EP109=fiche("2026-12-24T00:00:00+00:00", **b), EP119=fiche("2026-12-25T20:00:00+00:00", **b))
    s.en_ligne = [("The Duck", "2026-12-25T20:03:00Z", "NEUF"), ("The Duck", "2026-12-24T00:03:00Z", "VIEUX")]
    o.etat.donnees["chaines_youtube"]["shape"]["videos"] = {"EP109": {"id": "NEUF", "statut": "retrouvé sur la chaîne"}}
    chaines_youtube.cycle(o)
    v = o.etat.donnees["chaines_youtube"]["shape"]["videos"]
    assert v["EP109"]["id"] == "VIEUX" and v["EP119"]["id"] == "NEUF" and not s.envois


def test_envoi_coupe_repart_seulement_si_absent_de_la_chaine(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    s.coupure = True
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape"]
    s.coupure = False; t[0] += timedelta(hours=1)
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert s.envois == ["shape", "shape"]                                       # la chaîne confirme qu'elle n'y est pas


def test_envoi_coupe_mais_arrive_n_est_pas_renvoye(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    s.coupure = True
    chaines_youtube.cycle(o)
    s.en_ligne = [("The Duck", T0.isoformat())]
    for _ in range(4):
        t[0] += timedelta(hours=1); chaines_youtube.cycle(o)
    assert s.envois == ["shape"] and o.etat.donnees["chaines_youtube"]["shape"]["videos"]["EP001"]["id"] == "DEJA"


def test_robot_en_panne_deux_jours_video_rattrapee(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    t[0] = datetime.fromisoformat(SOIR) + timedelta(hours=40)
    chaines_youtube.cycle(o)
    assert s.envois == ["shape"]


def test_video_disparue_alerte_une_fois(monde):
    o, s, t = seule_shape(monde, EP001=fiche())
    chaines_youtube.cycle(o)
    avant = len(s.messages)
    for h in (2, 3.5, 5):
        t[0] = datetime.fromisoformat(SOIR) + timedelta(hours=h); chaines_youtube.cycle(o)
    assert len([m for m in s.messages[avant:] if "pas sorti sur YouTube" in m["text"]]) == 1 and s.envois == ["shape"]


def test_rattraper_une_ancienne_video_a_l_heure_choisie_une_fois(monde):
    o, s, t = seule_shape(monde, EP001=fiche((T0 - timedelta(days=4)).isoformat(), programme={"youtube": {"id": "b"}}, abandon=None))
    for r in o.conf["publication"]["youtube_chaines"]:
        r["rattraper"] = {"EP001": "2026-12-27T11:00:00+00:00"} if r.get("cle") == "shape" else {}
    for _ in range(3):
        chaines_youtube.cycle(o)
    assert s.envois == ["shape"] and s.ouvertures[0][1]["status"]["publishAt"] == "2026-12-27T11:00:00Z"
    assert not s.poses and s.depots["shape-saga"]["EP001"]["creneau"].startswith("2026-12-2")


def test_version_corrigee_part_seulement_quand_l_ancienne_est_supprimee(monde):
    """01/01 : jamais l'ancienne et la nouvelle ensemble sur la chaîne."""
    o, s, t = monde
    o.conf["publication"]["youtube_chaines"] = [{"nom": "Crossover Arena", "remplacer": {"EP203": "VIEUX"}}]
    o.etat.episodes["EP203"] = fiche(poses_yt={"n": 1})
    o.etat.donnees["chaines_youtube"] = {"crossover": {"videos": {"EP203": {"id": "VIEUX", "statut": "private / x", "sortie": SOIR}}}}
    for _ in range(3):
        chaines_youtube.cycle(o)
    assert not s.envois
    s.gardees = set()
    chaines_youtube.cycle(o)
    assert not s.envois                                                         # une seule absence peut être un raté de YouTube
    chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    v = o.etat.donnees["chaines_youtube"]["crossover"]["videos"]["EP203"]
    assert s.envois == ["cross"] and v["id"] == "V1" and v["sortie"] == SOIR


def test_ancienne_version_deja_publique_on_ne_touche_a_rien(monde):
    o, s, t = monde
    o.conf["publication"]["youtube_chaines"] = [{"nom": "Crossover Arena", "remplacer": {"EP203": "VIEUX"}}]
    o.etat.episodes["EP203"] = fiche()
    o.etat.donnees["chaines_youtube"] = {"crossover": {"videos": {"EP203": {"id": "VIEUX", "statut": "private / x", "sortie": SOIR}}}}
    s.gardees, t[0] = set(), datetime.fromisoformat(SOIR) + timedelta(hours=1)
    chaines_youtube.cycle(o); chaines_youtube.cycle(o); chaines_youtube.cycle(o)
    assert not s.envois


def test_miniature_choisie_a_l_oeil_passe_avant_la_fiche(monde, monkeypatch):
    from robot import chaines_youtube as cy
    vues = []
    monkeypatch.setattr(cy, "extraire", lambda video, s: vues.append(s) or b"i")
    monkeypatch.setattr(cy, "requete", lambda *a, **k: type("R", (), {"content": b"v"})())
    c = cy.ChaineYouTube.__new__(cy.ChaineYouTube)
    c.depot, c.session, c.miniatures = "x/y", None, {"EP1": 12.5}
    c._episodes = {e: {"video_url": "u", "meta": {"miniature_s": 1.0}} for e in ("EP1", "EP2")}
    c.couverture("EP1"), c.couverture("EP2")
    assert vues == [12.5, 1.0]
