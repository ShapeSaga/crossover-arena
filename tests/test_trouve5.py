"""01/01 : « Trouve les 5 », 4e vidéo du jour à 23 h. Jamais à l'heure d'une énigme ou d'un combat ; déjà validée sur le PC = part sans ✅."""
import json
from datetime import timedelta, timezone

from robot import planning
from robot.etat import ENVOYE, PROGRAMME, VALIDE
from robot.recuperer import places, recuperer
from test_enigmes import CAD, enigme, heure
from test_planning import episodes
from test_recuperer import FauxHebergeur, fiche
from test_semaine import etat_vide, orch, paris


def monde(tmp_path, quand, etat=None):
    o, pub = orch(tmp_path, quand, etat or etat_vide(tmp_path))
    o.conf["cadence"] = {**CAD, "creneaux_trouve5": ["23:00"]}
    return o, pub


def trouve5(dossier, *ids, **plus):
    enigme(dossier, *ids)
    for i in ids:
        f = dossier / f"{i}.json"
        f.write_text(json.dumps({**json.loads(f.read_text(encoding="utf-8")), "genre": "trouve5", **plus}), encoding="utf-8")


def test_quatre_videos_par_jour_chacune_son_heure(tmp_path):
    episodes(tmp_path, "EP010", "EP011")
    enigme(tmp_path, "EP012")
    trouve5(tmp_path, "EP013", "EP014")
    o, _ = monde(tmp_path, paris(26, 9))
    o.envoyer_nouveaux()
    e = o.etat.episodes
    assert [heure(e[c]["creneau_prevu"]) for c in sorted(e)] == ["21:00", "02:00", "18:00", "23:00", "23:00"]
    assert e["EP013"]["creneau_prevu"] != e["EP014"]["creneau_prevu"]
    assert e["EP013"]["statut"] == ENVOYE                        # une nouvelle vidéo attend le ✅ de Chahine
    assert any("« Trouve les 5 » à valider" in m for m in o.bot.messages)


def test_deja_validee_part_le_soir_meme_sans_clic(tmp_path):
    trouve5(tmp_path, "EP013", deja_valide=True)
    o, pub = monde(tmp_path, paris(26, 17))
    o.envoyer_nouveaux()
    f = o.etat.episodes["EP013"]
    assert f["statut"] == VALIDE and heure(f["creneau_prevu"]) == "23:00"
    assert not any("à valider" in m for m in o.bot.messages)
    f["video_url"] = "https://x/v.mp4"
    o.publier_valides()
    assert f["statut"] == PROGRAMME and len(pub.dates) == 3 and {d for d in pub.dates} == {paris(26, 23)}


def test_un_test_n_est_jamais_valide_tout_seul(tmp_path):
    trouve5(tmp_path, "EP013", deja_valide=True, test=True)
    o, _ = monde(tmp_path, paris(26, 17))
    o.envoyer_nouveaux()
    assert o.etat.episodes["EP013"]["statut"] == ENVOYE


def test_recuperer_seulement_s_il_y_a_une_place(tmp_path):
    t = json.dumps({"titre": "?", "legende": "x", "hashtags": [], "genre": "trouve5"}).encode()
    f = {"EP001.mp4": b"1", "EP001.json": t, "EP002.mp4": b"2", "EP002.json": fiche(), "EP003.mp4": b"3", "EP003.json": t}
    assert recuperer(FauxHebergeur(f), etat_vide(tmp_path), 0, 0, dossier=tmp_path / "a", places_enigmes=5) == []
    assert recuperer(FauxHebergeur(f), etat_vide(tmp_path), 0, 0, dossier=tmp_path / "b", places_trouve5=1) == ["EP001"]
    o, _ = monde(tmp_path, paris(26, 9))
    assert places(o)[3] == 8


def test_sans_heure_le_format_s_arrete(tmp_path):
    trouve5(tmp_path, "EP013", deja_valide=True)
    o, _ = monde(tmp_path, paris(26, 9))
    o.conf["cadence"].pop("creneaux_trouve5")
    o.envoyer_nouveaux()
    assert o.etat.episodes == {} and places(o)[3] == 0


def test_pas_d_appel_au_combat(tmp_path):
    o, _ = monde(tmp_path, paris(26, 9))
    ep = {"id": "EP1", "titre": "t", "legende": "a\n\n#b", "youtube_description": "c\n\n#d", "genre": "trouve5"}
    o._reseaux = {"EP1_reseaux.mp4": "https://x/r.mp4"}
    o.conf["publication"]["miniature_au_debut"] = True
    p = {x: o.publication("EP1", {"video_url": "u"}, ep, x, paris(26, 23)) for x in ("tiktok", "instagram", "youtube")}
    assert all("YOUR TURN" not in x.texte for x in p.values())
    assert p["tiktok"].video_url == p["instagram"].video_url == "https://x/r.mp4" and p["youtube"].video_url == "u"


def test_la_file_instagram_ne_deborde_pas(tmp_path):
    """4 vidéos par jour : ce qui est confié à Buffer d'avance, avec les stories, tient dans les 10 places gratuites."""
    from robot.orchestrateur import FENETRE_BUFFER, FENETRE_STORY
    cad = {**CAD, "creneaux_trouve5": ["23:00"]}
    for h in range(24):
        t = paris(26, h).astimezone(timezone.utc)
        dates = [c for g in ("combat", "enigme", "trouve5") for j in range(4)
                 for c in planning.creneaux_du_jour(paris(26, 0).date() + timedelta(days=j), planning.cadence_de(cad, g)) if c > t]
        combats = [c for c in dates if heure(c.isoformat()) in ("02:00", "21:00")]
        assert sum(c <= t + FENETRE_BUFFER for c in dates) + sum(c <= t + FENETRE_STORY for c in combats) <= 9
