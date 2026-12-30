"""30/12 : une énigme par jour à 18 h, en plus des 2 combats. Une énigme ne prend jamais l'heure d'un combat, ni l'inverse."""
import json
from datetime import datetime, timedelta, timezone

from robot import planning
from robot.recuperer import places, recuperer
from test_planning import episodes
from test_recuperer import FauxHebergeur, fiche
from test_semaine import etat_vide, orch, paris

CAD = {"fuseau": "Europe/Paris", "creneaux": ["02:00", "21:00"], "creneaux_enigmes": ["18:00"], "marge_minutes": 30,
       "jours_avance": 7, "avance_min_heures": 3}


def monde(tmp_path, quand, etat=None):
    o, pub = orch(tmp_path, quand, etat or etat_vide(tmp_path))
    o.conf["cadence"] = dict(CAD)
    return o, pub


def enigme(dossier, *ids):
    episodes(dossier, *ids)
    for i in ids:
        f = dossier / f"{i}.json"
        f.write_text(json.dumps({**json.loads(f.read_text(encoding="utf-8")), "genre": "enigme", "legende": "Find it\n\n#pokemon"}), encoding="utf-8")


def heure(iso):
    return datetime.fromisoformat(iso).astimezone(paris(1, 1).tzinfo).strftime("%H:%M")


def test_chacun_son_heure(tmp_path):
    episodes(tmp_path, "EP010", "EP012")
    enigme(tmp_path, "EP011", "EP013")
    o, _ = monde(tmp_path, paris(26, 9))
    o.envoyer_nouveaux()
    e = o.etat.episodes
    assert [heure(e[c]["creneau_prevu"]) for c in ("EP010", "EP012")] == ["21:00", "02:00"]
    assert [heure(e[c]["creneau_prevu"]) for c in ("EP011", "EP013")] == ["18:00", "18:00"]
    assert e["EP011"]["creneau_prevu"] != e["EP013"]["creneau_prevu"]
    assert any("2 énigme(s)" in m for m in o.bot.messages) and any("2 vidéo(s) à valider" in m for m in o.bot.messages)
    assert planning.genre(e["EP011"]) == "enigme" and planning.genre(e["EP010"]) == "combat"


def test_pas_de_place_pour_un_genre_ne_donne_pas_celle_de_l_autre(tmp_path):
    enigme(tmp_path, *[f"EP{n:03d}" for n in range(10, 20)])
    o, _ = monde(tmp_path, paris(26, 9))
    o.envoyer_nouveaux()
    assert len(o.etat.episodes) == 8 and {heure(f["creneau_prevu"]) for f in o.etat.episodes.values()} == {"18:00"}
    assert places(o)[0] == 15 and places(o)[2] == 0          # les 15 heures de combat restent libres


def test_validee_trop_tard_ou_ratee_repart_a_18_h(tmp_path):
    for creneau in ({"creneau_prevu": None}, {"creneau": paris(25, 18).astimezone(timezone.utc).isoformat()}):
        etat = etat_vide(tmp_path)
        etat.episodes["EP020"] = {"statut": "valide", "message_id": 1, "titre": "x", "test": False, "programme": {}, "video_url": "https://x/v.mp4",
                                  "envoye_le": paris(25, 9).isoformat(), "meta": {"titre": "x", "legende": "y", "genre": "enigme"}, **creneau}
        o, pub = monde(tmp_path, paris(26, 9), etat)
        o.publier_valides()
        assert datetime.fromisoformat(etat.episodes["EP020"]["creneau"]) == paris(26, 18) and len(pub.dates) == 3


def test_trois_videos_par_jour_les_combats_gardent_leurs_deux_places(tmp_path):
    etat = etat_vide(tmp_path)
    for n, j in enumerate((26, 27)):
        etat.episodes[f"EP03{n}"] = {"statut": "programme", "creneau": paris(j, 18).astimezone(timezone.utc).isoformat(), "meta": {"genre": "enigme"}}
    o, _ = monde(tmp_path, paris(26, 0, 30), etat)
    assert o.creneaux_libres(4) == [paris(26, 2), paris(26, 21), paris(27, 2), paris(27, 21)]
    assert o.prochain_creneau("enigme") == paris(28, 18)


def test_pas_d_appel_au_combat_sous_une_enigme(tmp_path):
    o, _ = monde(tmp_path, paris(26, 9))
    for g, attendu in (("enigme", False), ("combat", True)):
        ep = {"id": "EP1", "titre": "t", "legende": "a\n\n#b", "youtube_description": "c\n\n#d", "genre": g}
        for p in ("tiktok", "youtube"):
            assert ("YOUR TURN" in o.publication("EP1", {"video_url": "u"}, ep, p, paris(26, 18)).texte) is attendu


def test_enigme_confiee_a_buffer_deux_jours_avant(tmp_path):
    etat = etat_vide(tmp_path)
    for cle, j in (("EP040", 27), ("EP041", 29)):
        etat.episodes[cle] = {"statut": "valide", "message_id": 1, "titre": "x", "test": False, "programme": {}, "video_url": "https://x/v.mp4",
                              "envoye_le": paris(26, 8).isoformat(), "creneau_prevu": paris(j, 18).astimezone(timezone.utc).isoformat(),
                              "meta": {"titre": "x", "legende": "y", "genre": "enigme"}}
    o, _ = monde(tmp_path, paris(26, 9), etat)
    o.publier_valides()
    assert etat.episodes["EP040"]["statut"] == "programme" and etat.episodes["EP041"]["statut"] == "valide"


def test_nouvelles_heures_de_combat_ne_deplacent_pas_les_enigmes(tmp_path):
    etat = etat_vide(tmp_path)
    creneau = (paris(26, 9) + timedelta(hours=9)).astimezone(timezone.utc).isoformat()
    etat.episodes["EP050"] = {"statut": "programme", "creneau": creneau, "programme": {"tiktok": {"id": "a"}}, "meta": {"genre": "enigme"}}
    etat.donnees["creneaux_appliques"] = ["12:00"]
    o, _ = monde(tmp_path, paris(26, 9), etat)
    o.replanifier()
    assert etat.episodes["EP050"]["creneau"] == creneau and etat.episodes["EP050"]["statut"] == "programme"


def test_recuperer_une_enigme_seulement_s_il_y_a_une_place_d_enigme(tmp_path):
    e = json.dumps({"titre": "?", "legende": "x", "hashtags": [], "genre": "enigme"}).encode()
    f = {"EP001.mp4": b"v1", "EP001.json": e, "EP002.mp4": b"v2", "EP002.json": fiche(), "EP003.mp4": b"v3", "EP003.json": e}
    assert recuperer(FauxHebergeur(f), etat_vide(tmp_path), 5, 0, dossier=tmp_path / "a") == ["EP002"]
    assert recuperer(FauxHebergeur(f), etat_vide(tmp_path), 0, 0, dossier=tmp_path / "b", places_enigmes=1) == ["EP001"]
    assert recuperer(FauxHebergeur(f), etat_vide(tmp_path), 1, 0, dossier=tmp_path / "c", places_enigmes=5) == ["EP001", "EP002", "EP003"]


def test_sans_heure_d_enigme_rien_ne_part(tmp_path):
    enigme(tmp_path, "EP010")
    o, _ = monde(tmp_path, paris(26, 9))
    o.conf["cadence"]["creneaux_enigmes"] = []
    o.envoyer_nouveaux()
    assert o.etat.episodes == {} and places(o)[2] == 0
