"""Le robot : lit Telegram (✅ ❌), envoie les nouvelles vidéos, programme les vidéos validées via Buffer.

Un « épisode prêt » = deux fichiers dans episodes/ : EP001.mp4 et EP001.json (déposés par le PC dans la release
« videos », copiés ici par `python -m robot recuperer`)
    {"id": "EP001", "titre": "...", "legende": "...", "youtube_description": "...",
     "hashtags": ["#crossoverarena", "#shorts"], "test": false}
Un épisode avec "test": true part en BROUILLON dans Buffer : rien n'est publié.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import traceback
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import RACINE, Secrets, charger_config
from .etat import BROUILLON, ENVOYE, EXPIRE, PROGRAMME, PUBLIE, REFUSE, VALIDE, Etat
from . import planning
from .hebergement import ErreurHebergement, HebergeurGitHub
from .publieurs import ErreurPublication, Publication, creer_publieurs
from .telegram_bot import BotTelegram, echapper

log = logging.getLogger(__name__)
MAX_YOUTUBE_JOUR = 2                    # limite Buffer (offre gratuite) : 2 Shorts YouTube par jour et par chaîne
STOCK_ALERTE = 4                         # créneaux vides (sur 7 jours) sans vidéo prête -> alerte Telegram
STORY_APRES = timedelta(hours=1)       # story Instagram « NEW REEL » après le Reel
RESEAUX = ("instagram", "tiktok")        # leur couverture est une image de la vidéo
NOMS = {"tiktok": "TikTok", "youtube": "YouTube", "instagram": "Instagram"}
META = ("id", "titre", "legende", "youtube_description", "hashtags", "miniature_s", "sondage", "test", "genre")
# Offre gratuite : 10 posts en attente par réseau. Sur Instagram, 32 h à 4 vidéos par jour = 7 vidéos au plus + 2 stories.
# 01/01 : 2 jours suffisaient à remplir la file avec la 4e vidéo.
# 30/12 : avec 4 jours de combats et leurs stories, la file était pleine et l'énigme du jour n'est pas sortie.
FENETRE_ENIGMES = FENETRE_BUFFER = timedelta(hours=32)
FENETRE_STORY = timedelta(hours=24)
ABANDON_APRES = 3                    # refus définitifs de Buffer avant d'abandonner un réseau pour un épisode
# 21/11 (Chahine) : sur toutes les vidéos, demander bien en évidence quel combat les spectateurs veulent voir
APPEL = ("━━━━━━━━━━━━━━━\n"
         "🎯 YOUR TURN: which battle do you want to see next?\n"
         "👇 Write your matchup in the comments (like Charizard vs Gyarados). I pick the next battles from your ideas!\n"
         "━━━━━━━━━━━━━━━")


def avec_appel(texte: str) -> str:
    """Ajoute l'appel « quel combat voulez-vous ? » avant les liens / hashtags (une seule fois)."""
    if not texte or "YOUR TURN" in texte:
        return texte
    lignes = texte.split("\n")
    for i, ligne in enumerate(lignes):                   # avant « 📲 suivez-nous » ou, sinon, avant les hashtags
        if i > 0 and (ligne.startswith("📲") or ligne.startswith("#")):
            debut = "\n".join(lignes[:i]).rstrip()
            return debut + "\n\n" + APPEL + "\n\n" + "\n".join(lignes[i:])
    return texte.rstrip() + "\n\n" + APPEL


class Orchestrateur:
    def __init__(self, config=None, secrets=None, etat=None, essai=False, session=None, maintenant=None,
                 dossier_episodes=None):
        self.conf = config or charger_config()
        self.secrets = secrets or Secrets.depuis_env()
        self.etat = etat or Etat()
        self.essai = essai
        self.session = session
        self.maintenant = maintenant or (lambda: datetime.now(timezone.utc))
        self.dossier = Path(dossier_episodes) if dossier_episodes else RACINE / "episodes"
        self._bot = self._publieurs = self._heberg = self._reseaux = self._dates = None

    # ------------------------------------------------------------------ outils
    @property
    def bot(self) -> BotTelegram:
        if not self._bot:
            self._bot = BotTelegram(self.secrets.telegram_token, self.secrets.telegram_chat_id, self.session)
        return self._bot

    @property
    def publieurs(self):
        if not self._publieurs:
            self._publieurs = creer_publieurs(self.conf, self.secrets, essai=self.essai, etat=self.etat,
                                              session=self.session)
        return self._publieurs

    @property
    def hebergeur(self) -> HebergeurGitHub:
        if not self._heberg:
            h = self.conf["publication"]["hebergement"]
            depot = h.get("depot") or self.secrets.github_depot
            self._heberg = HebergeurGitHub(depot, self.secrets.github_token, h.get("tag_release", "videos"),
                                           self.session)
        return self._heberg

    def alerter(self, cle: str, message: str) -> None:
        derniere = self.etat.donnees["alertes"].get(cle)
        if derniere:
            ecart = self.maintenant() - datetime.fromisoformat(derniere)
            if ecart < timedelta(hours=self.conf["alertes"]["repetition_heures"]):
                return
        try:
            self.bot.envoyer_message("⚠️ <b>Problème</b>\n" + echapper(self.secrets.masquer(message)))
            self.etat.donnees["alertes"][cle] = self.maintenant().isoformat()
        except Exception:  # noqa: BLE001
            log.error("Impossible d'envoyer l'alerte Telegram : %s", self.secrets.masquer(traceback.format_exc()))

    def episodes_prets(self) -> list[dict]:
        liste = []
        for fj in sorted(self.dossier.glob("*.json")):
            try:
                ep = json.loads(fj.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            ep.setdefault("id", fj.stem)
            video = fj.with_suffix(".mp4")
            if video.exists():
                ep["_fichier"] = video
                liste.append(ep)
        return liste

    def legende(self, ep: dict) -> str:
        tags = " ".join(ep.get("hashtags", []))
        return self.appel(ep, f"{ep.get('legende', '')}\n\n{tags}".strip())

    @staticmethod
    def appel(ep: dict, texte: str) -> str:
        """« Quel combat veux-tu voir ? » n'a rien à faire sous une énigme."""
        return texte if planning.genre(ep) in planning.HEURES else avec_appel(texte)

    # ------------------------------------------------------------------ Telegram
    def adresse_relais(self) -> str | None:
        """Adresse du réceptionniste Cloudflare (écrite par le workflow « Installer le réceptionniste »)."""
        f = RACINE / "etat" / "relais.json"
        try:
            return json.loads(f.read_text(encoding="utf-8")).get("url") if f.exists() else None
        except (OSError, ValueError):
            return None

    def lire_relais(self, url: str) -> list:
        """Clics gardés par le réceptionniste. Ceux du passage précédent (déjà sauvegardés) sont confirmés d'abord."""
        import requests
        from .reseau import requete
        cle = hashlib.sha256(f"{self.secrets.telegram_token}:robot".encode()).hexdigest()[:48]
        session = self.session or requests.Session()
        entetes = {"X-Cle": cle}
        a_confirmer = self.etat.donnees.get("relais_a_confirmer") or []
        if a_confirmer:
            requete(session, "POST", url + "/ack", json={"ids": a_confirmer}, headers=entetes, etiquette="Réceptionniste ack")
        maj = requete(session, "GET", url + "/clics", headers=entetes, etiquette="Réceptionniste").json().get("result", [])
        self.etat.donnees["relais_a_confirmer"] = [m["update_id"] for m in maj if "update_id" in m]
        self.etat.donnees["diag_telegram"] = {"mode": "réceptionniste", "clics_recus": len(maj)}
        return [e for e in (self.bot._interpreter(m) for m in maj) if e]

    def lire_telegram(self) -> None:
        relais = self.adresse_relais()
        if relais:
            for e in self.lire_relais(relais):
                try:
                    self.traiter(e)
                except Exception:  # noqa: BLE001
                    log.error("Clic non traité (%s %s) : %s", e.action, e.cle, self.secrets.masquer(traceback.format_exc()))
            return
        avant = self.etat.donnees["offset"]
        info = {}
        try:                                  # diagnostic : un autre service branché sur le même bot vole les clics
            info = self.bot.appel("getWebhookInfo")
            info = info if isinstance(info, dict) else {}
        except Exception as exc:  # noqa: BLE001
            log.warning("getWebhookInfo impossible : %s", exc)
        evts, offset = self.bot.lire_tout(avant)
        self.etat.donnees["offset"] = offset            # envoyé à Telegram seulement au passage suivant (voir lire_tout)
        diag = {"bot": self.bot.moi(), "webhook": info.get("url", ""),             # sans l'heure : pas de sauvegarde inutile
                "en_attente_avant": info.get("pending_update_count"), "maj_lues": offset - avant if offset > avant else 0,
                "evenements": len(evts)}
        self.etat.donnees["diag_telegram"] = diag
        log.warning("Diagnostic Telegram : %s", diag)
        if diag["webhook"]:
            self.alerter("webhook", f"Un autre service est branché sur ton bot {diag['bot']} (webhook) et reçoit tes ✅/❌ à la place "
                         "du robot : " + (diag["webhook"].split("/")[2] if "//" in diag["webhook"] else diag["webhook"]))
        elif (diag["en_attente_avant"] or 0) > 0 and diag["maj_lues"] == 0:
            self.alerter("voleur", f"Un AUTRE programme lit ton bot {diag['bot']} et prend tes ✅/❌ avant le robot. "
                         "Solution sûre : crée un nouveau bot dans @BotFather (/newbot) et mets son jeton dans le secret "
                         "GITHUB TELEGRAM_BOT_TOKEN. En attendant, tu peux répondre /ok EP005 ou /non EP005.")
        for e in evts:
            try:                                        # un clic qui plante ne fait plus perdre les suivants
                self.traiter(e)
            except Exception:  # noqa: BLE001
                log.error("Clic non traité (%s %s) : %s", e.action, e.cle, self.secrets.masquer(traceback.format_exc()))

    def traiter(self, e) -> None:
        if e.type == "commande":
            self.commande(e.action)
            return
        fiche = self.etat.episodes.get(e.cle)
        repondre = (lambda t: self.bot.repondre_bouton(e.callback_id, t)) if e.callback_id else \
            (lambda t: self.bot.envoyer_message(f"{t} — {echapper(e.cle)}"))
        if not fiche:
            repondre("Épisode inconnu")
            return
        if fiche["statut"] != ENVOYE:
            if fiche["statut"] != (VALIDE if e.action == "valider" else REFUSE):
                repondre(f"Déjà traité ({fiche['statut']})")
            return
        if e.action == "valider":
            fiche["statut"] = VALIDE
            fiche["valide_le"] = self.maintenant().isoformat()
            repondre("✅ Validé")
            self.marquer(fiche, e.cle, "✅ VALIDÉ")
        else:
            fiche["statut"] = REFUSE
            texte = ("❌ REFUSÉ" if e.action == "refuser" else "🔁 À REFAIRE") + " — une nouvelle vidéo arrive pour ce créneau"
            repondre(texte)
            self.marquer(fiche, e.cle, texte)

    def marquer(self, fiche: dict, cle: str, etiquette: str) -> None:
        try:
            self.bot.editer_legende(fiche["message_id"], f"{etiquette} — {echapper(fiche.get('titre', cle))}")
        except Exception:  # noqa: BLE001
            log.warning("Légende Telegram non modifiée pour %s", cle)

    def commande(self, action: str) -> None:
        if action == "pause":
            self.etat.donnees["pause"] = True
            self.bot.envoyer_message("⏸ Publications en pause. /reprendre pour relancer.")
        elif action == "reprendre":
            self.etat.donnees["pause"] = False
            self.bot.envoyer_message("▶️ Publications relancées.")
        else:
            self.bot.envoyer_message(self.texte_statut())

    def texte_statut(self) -> str:
        n: dict[str, int] = {}
        for f in self.etat.episodes.values():
            n[f["statut"]] = n.get(f["statut"], 0) + 1
        lignes = [f"<b>{echapper(self.conf['identite']['nom_compte'])}</b>"]
        lignes.append("⏸ EN PAUSE" if self.etat.donnees["pause"] else "▶️ en marche")
        lignes += [f"• {s} : {c}" for s, c in sorted(n.items())] or ["• aucun épisode pour l'instant"]
        return "\n".join(lignes)

    def envoyer_nouveaux(self) -> None:
        """Le soir (dès 19 h), une vidéo par créneau libre du lendemain ; la nuit, les vidéos refusées sont remplacées.
        Les épisodes de test (brouillons) ne prennent pas de créneau."""
        cad = self.conf["cadence"]
        jour, libres = planning.places_libres(self.etat.episodes, self.maintenant(), cad)
        nouveaux = [e for e in self.episodes_prets() if e["id"] not in self.etat.episodes and not e.get("test")]
        a_envoyer = [e for e in nouveaux if planning.genre(e) == "combat"]
        libres_de = {g: planning.places_libres(self.etat.episodes, self.maintenant(), planning.cadence_de(cad, g))[1] for g in planning.HEURES}
        for g, heures in libres_de.items():
            n = min(len(heures), sum(planning.genre(e) == g and not e.get("deja_valide") for e in nouveaux))
            if n:
                self.bot.envoyer_message(f"🧩 <b>{n} {planning.NOMS_GENRES[g]} à valider</b>, une par jour à partir de {planning.en_clair(heures[0], cad)}. "
                                         "✅ = publiée à son heure, ❌ = remplacée.")
        if cad.get("jours_avance") and len(libres) >= STOCK_ALERTE and not a_envoyer:
            # règle de Chahine : toujours 7 jours d'avance. Des créneaux vides et rien de prêt = la fabrique ne livre plus
            self.alerter("stock-bas", f"Stock bas : {len(libres)} créneau(x) sans vidéo sur les {cad['jours_avance']} "
                         f"prochains jours, et aucune vidéo prête. La fabrique ne livre plus (PC éteint ? tâche Windows "
                         f"en panne ?). Premier créneau vide : {planning.en_clair(libres[0], cad)}.")
        if cad.get("jours_avance") and libres and a_envoyer:
            n = min(len(libres), len(a_envoyer))
            self.bot.envoyer_message(
                f"🗓️ <b>{n} vidéo(s) à valider</b> : {planning.en_clair(libres[0], cad)}"
                + (f" → {planning.en_clair(libres[n - 1], cad)}" if n > 1 else "")
                + f".\nIl reste {len(libres)} créneau(x) libre(s) sur les {cad['jours_avance']} prochains jours ; "
                "les suivantes arrivent dans la foulée. ✅ = publiée à son heure, ❌ = remplacée.")
        attente = sum(1 for f in self.etat.episodes.values() if f["statut"] == ENVOYE)
        place = self.conf["validation"]["max_en_attente"] - attente
        for ep in self.episodes_prets():
            if ep["id"] in self.etat.episodes:
                continue
            if ep.get("test"):
                if place <= 0:
                    continue
                prevu = None
            elif planning.genre(ep) in libres_de:
                if not libres_de[planning.genre(ep)]:
                    continue
                prevu = libres_de[planning.genre(ep)].pop(0)
            elif libres:
                prevu = libres.pop(0)
            else:
                continue
            if prevu and jour and not cad.get("jours_avance") and self.etat.donnees.get("annonce") != jour.isoformat():
                self.etat.donnees["annonce"] = jour.isoformat()
                self.bot.envoyer_message(
                    f"🌙 <b>Vidéos de {planning.JOURS[jour.weekday()]} {jour:%d/%m}</b>\n"
                    f"Valide-les quand tu veux ce soir ou cette nuit (✅ ou ❌). Chacune sera publiée à son heure ; "
                    f"une vidéo refusée est remplacée dans l'heure.")
            ep["_prevu"] = prevu
            avert = "⚠️ <b>TEST</b> : s'il est validé, il part en BROUILLON dans Buffer (rien n'est publié).\n\n" if ep.get("test") else ""
            legende = f"{avert}🎬 <b>{echapper(ep['id'])} — {echapper(ep.get('titre', ''))}</b>\n\n{echapper(self.legende(ep))}"
            vignette = ep["_fichier"].with_suffix(".jpg")
            mid = self.bot.envoyer_video(ep["_fichier"], legende, ep["id"], miniature=vignette)
            fiche = {"statut": ENVOYE, "message_id": mid, "titre": ep.get("titre", ""), "test": bool(ep.get("test")),
                     "envoye_le": self.maintenant().isoformat(), "programme": {},
                     "meta": {k: ep[k] for k in META if k in ep}}
            if prevu:
                fiche["creneau_prevu"] = prevu.astimezone(timezone.utc).isoformat()
            if ep.get("deja_valide") and not ep.get("test"):   # vidéo que Chahine a déjà validée sur le PC (les 10 « Trouve les 5 » du 31/12)
                fiche.update(statut=VALIDE, valide_le=self.maintenant().isoformat())
            self.etat.episodes[ep["id"]] = fiche          # enregistré AVANT la suite : jamais renvoyé en double
            if fiche["statut"] == VALIDE:
                self.marquer(fiche, ep["id"], "✅ DÉJÀ VALIDÉ")
            place -= 1
            for envoi in (lambda: self.bot.envoyer_message(self.fiche(ep), reponse_a=mid),
                          lambda: self.bot.envoyer_photo(ep["_fichier"].with_name(ep["id"] + "_couverture.jpg"),
                                                         f"🖼️ Miniature de {echapper(ep['id'])}", reponse_a=mid)):
                try:
                    envoi()
                except Exception:  # noqa: BLE001
                    log.warning("Complément Telegram de %s non envoyé", ep["id"])
            try:                                        # la vidéo est déposée maintenant : elle ne sera plus refabriquée
                # déjà déposée par le PC : réutilisée telle quelle (même taille), sinon déposée maintenant
                fiche["video_url"] = self.hebergeur.deposer(ep["_fichier"], nom=f"{ep['id']}.mp4", remplacer=False)["url"]
            except Exception as exc:  # noqa: BLE001
                log.warning("Hébergement anticipé de %s impossible (%s) : il sera refait à la validation", ep["id"], exc)
            self.etat.sauvegarder()

    def fiche(self, ep: dict) -> str:
        """Tout ce qui partira sur les réseaux, pour valider en un coup d'œil."""
        if ep.get("test") or not ep.get("_prevu"):
            quand = "aucune (test : brouillon Buffer seulement)"
        else:
            quand = planning.en_clair(ep["_prevu"], self.conf["cadence"]) + " (heure de Paris) — tu as 48 h pour valider (après l’heure, elle part au créneau libre suivant)"
        s = ep.get("sondage") or {}
        lignes = [f"📋 <b>{echapper(ep['id'])}</b> — statut : en attente de ton ✅ ou ❌",
                  f"📅 Publication prévue : {echapper(quand)}",
                  "📱 Réseaux : " + ", ".join(NOMS[p] for p in self.conf["publication"]["plateformes"]),
                  f"🎬 Titre YouTube : {echapper(ep.get('titre', ''))}"]
        if s:
            lignes.append(f"🗳️ Sondage (en commentaires) : {echapper(s.get('question', ''))} " + " / ".join(s.get("choix", [])))
            lignes.append(f"💬 1er commentaire Instagram : {echapper(s.get('commentaire', ''))}")
        if ep.get("miniature_s") is not None:
            lignes.append(f"🖼️ Miniature : image à {ep['miniature_s']} s (envoyée juste en dessous)")
        return "\n".join(lignes)

    def gerer_delais(self) -> None:
        v = self.conf["validation"]
        for cle, f in self.etat.episodes.items():
            if f["statut"] != ENVOYE:
                continue
            age = self.maintenant() - datetime.fromisoformat(f["envoye_le"])
            if age > timedelta(hours=v["delai_heures"]):
                f["statut"] = EXPIRE
                self.marquer(f, cle, "⌛ EXPIRÉ (aucune réponse en 48 h, non publié)")
            elif f.get("creneau_prevu") and self.maintenant() > datetime.fromisoformat(f["creneau_prevu"]):
                # règle de Chahine (24/11) : une vidéo attend sa validation 48 h, même si son créneau est passé.
                # Elle libère ce créneau ; validée plus tard, elle part au prochain créneau libre (publier_episode).
                f["creneau_prevu"] = None
                limite = datetime.fromisoformat(f["envoye_le"]) + timedelta(hours=v["delai_heures"])
                self.bot.envoyer_message(
                    f"⏳ {echapper(cle)} n'a pas été validé à temps pour son heure. Il attend encore ta réponse jusqu'au "
                    f"{planning.en_clair(limite, self.conf['cadence'])} : ✅ = publié au prochain créneau libre.",
                    reponse_a=f["message_id"])
            elif age > timedelta(hours=v["rappel_heures"]) and not f.get("rappel"):
                f["rappel"] = True
                self.bot.envoyer_message(f"⏰ {echapper(cle)} attend ta réponse (✅ ou ❌).", reponse_a=f["message_id"])

    # ------------------------------------------------------------------ publication
    def prochain_creneau(self, genre: str = "combat") -> datetime:
        return self.creneaux_libres(1, genre=genre)[0]

    def creneaux_libres(self, n: int, apres: datetime | None = None, genre: str = "combat") -> list[datetime]:
        """Les n prochains créneaux libres (12 h / 20 h par défaut, voir config.yaml), à partir de maintenant + marge."""
        out: list[datetime] = []
        tz = ZoneInfo(self.conf["cadence"]["fuseau"])
        now = self.maintenant().astimezone(tz)
        memes = [f for f in self.etat.episodes.values() if planning.genre(f) == genre]   # chaque genre a ses heures et son compte
        pris = {f.get("creneau") or f.get("creneau_prevu") for f in memes if f["statut"] in planning.ACTIFS}
        pris |= {f["relance_yt"] for f in memes if f.get("relance_yt")}   # Short YouTube relancé
        marge = timedelta(minutes=self.conf["cadence"]["marge_minutes"])
        cadence = planning.cadence_de(self.conf["cadence"], genre)
        par_jour = {}                                   # Buffer refuse plus de 2 Shorts YouTube par jour
        for x in pris:
            if x:
                j = datetime.fromisoformat(x).astimezone(tz).date()
                par_jour[j] = par_jour.get(j, 0) + 1
        for d in range(90):
            for dt in planning.creneaux_du_jour(now.date() + timedelta(days=d), cadence):
                if (dt >= max(now + marge, apres or now) and dt.astimezone(timezone.utc).isoformat() not in pris
                        and par_jour.get(dt.date(), 0) < MAX_YOUTUBE_JOUR):
                    par_jour[dt.date()] = par_jour.get(dt.date(), 0) + 1
                    out.append(dt)
                    if len(out) == n:
                        return out
        raise RuntimeError("aucun créneau libre dans les 90 prochains jours")

    def publier_valides(self) -> None:
        if self.etat.donnees["pause"]:
            return
        if self.etat.donnees.get("correctif_instagram") != 1:     # une seule fois : refus dus à l'option payante (27/10)
            for f in self.etat.episodes.values():
                f.get("refus", {}).pop("instagram", None)
                if f.get("abandon", {}).pop("instagram", None) and f["statut"] == PROGRAMME \
                        and "instagram" not in f.get("programme", {}):
                    f["statut"] = VALIDE
            self.etat.donnees["correctif_instagram"] = 1
        prets = {e["id"]: e for e in self.episodes_prets()}
        for cle, f in sorted(self.etat.episodes.items()):
            if f["statut"] != VALIDE:
                continue
            prevu = f.get("creneau") or f.get("creneau_prevu")
            if prevu and datetime.fromisoformat(prevu) > self.maintenant() + (FENETRE_ENIGMES if planning.genre(f) in planning.HEURES else FENETRE_BUFFER):
                continue                                # validé, mis en réserve : confié à Buffer plus tard
            ep = prets.get(cle) or (dict(f["meta"], id=cle) if f.get("meta") and f.get("video_url") else None)
            if not ep:
                self.alerter(f"absent-{cle}", f"{cle} validé mais sa vidéo n'est pas encore prête (elle sera refaite).")
                continue
            try:
                self.publier_episode(cle, f, ep)
            finally:
                self.etat.sauvegarder()                 # chaque réseau programmé est noté tout de suite
        for cle, f in sorted(self.etat.episodes.items()):     # stories : après les vidéos, qui passent d'abord dans la file Buffer
            if f["statut"] == PROGRAMME and not f.get("test") and f.get("creneau") and f.get("meta")                     and not f.get("story") and datetime.fromisoformat(f["creneau"]) > self.maintenant():
                self.programmer_story(cle, f, dict(f["meta"], id=cle), datetime.fromisoformat(f["creneau"]))
                self.etat.sauvegarder()

    def publication(self, cle: str, f: dict, ep: dict, plateforme: str, date: datetime) -> Publication:
        tags = ep.get("hashtags", [])
        texte = self.legende(ep)
        if plateforme == "youtube":
            texte = self.appel(ep, f"{ep.get('youtube_description') or ep.get('legende', '')}\n\n{' '.join(tags)}".strip())
        reseaux = self.version_reseaux(cle, ep) if plateforme in RESEAUX else None
        return Publication(cle=f"{cle}-{plateforme}", episode_id=cle, plateforme=plateforme, date=date, texte=texte,
                           titre=(ep.get("titre") or cle)[:100], hashtags=tags, video_url=reseaux or f["video_url"],
                           contenu_ia=bool(self.conf["publication"]["contenu_ia"]), brouillon=bool(f.get("test")),
                           miniature_ms=1 if reseaux else int(float(ep.get("miniature_s", 1.5)) * 1000),   # 1 et pas 0 : toujours la 1re image
                           premier_commentaire=(ep.get("sondage") or {}).get("commentaire", ""))

    @property
    def miniature_au_debut(self) -> bool:
        """01/01 (Chahine) : plus de miniature dans la vidéo, elle cassait la boucle (config.yaml > publication.miniature_au_debut)."""
        return bool(self.conf["publication"].get("miniature_au_debut", True))

    def version_reseaux(self, cle: str, ep: dict) -> str | None:
        """Énigme : adresse de {cle}_reseaux.mp4 (la miniature néon en toute 1re image, 1/60 s), pour Instagram et TikTok.
        Ils ne prennent qu'une image de la vidéo comme couverture. YouTube garde {cle}.mp4, sans cette image (31/12, Chahine)."""
        if planning.genre(ep) not in planning.HEURES or not self.miniature_au_debut:
            return None
        if self._reseaux is None:
            try:
                self._reseaux = {a["name"]: a["browser_download_url"] for a in self.hebergeur.lister()
                                 if a["name"].endswith("_reseaux.mp4") and a.get("state", "uploaded") == "uploaded"}
            except Exception as exc:  # noqa: BLE001  (une énigme sans miniature vaut mieux que pas d'énigme)
                log.warning("Versions Instagram/TikTok : liste des fichiers indisponible (%s)", exc)
                return None
        return self._reseaux.get(f"{cle}_reseaux.mp4")

    def corrigee(self, cle: str) -> bool:
        """La vidéo corrigée est-elle arrivée du PC ? (config.yaml > publication.corrigees_depuis). Sinon le post garde l'ancienne version."""
        depuis = self.conf["publication"].get("corrigees_depuis")
        if not depuis:
            return True
        if self._dates is None:
            try:
                self._dates = {a["name"]: a.get("created_at") for a in self.hebergeur.lister() if a.get("state", "uploaded") == "uploaded"}
            except Exception as exc:  # noqa: BLE001  (on réessaiera au prochain passage)
                log.warning("Vidéos corrigées : liste des fichiers indisponible (%s)", exc)
                return False
        le = self._dates.get(f"{cle}.mp4")
        return bool(le) and datetime.fromisoformat(le.replace("Z", "+00:00")) >= datetime.fromisoformat(depuis)

    def remplacer_enigmes(self) -> None:
        """Posts déjà confiés à Buffer avec la mauvaise version de la vidéo (sans la miniature quand on la veut, ou avec quand Chahine
        n'en veut plus) : le post est refait, même heure, même texte."""
        for cle, f in sorted(self.etat.episodes.items()):
            if self.etat.donnees["pause"] or f["statut"] not in (PROGRAMME, VALIDE) or f.get("test") or not f.get("meta") or not f.get("creneau"):
                continue
            date, ep = datetime.fromisoformat(f["creneau"]), dict(f["meta"], id=cle)
            if date < self.maintenant() + timedelta(minutes=30):
                continue
            voulue = bool(self.version_reseaux(cle, ep))
            if not voulue and (self.miniature_au_debut or not self.corrigee(cle)):
                continue
            for plateforme in RESEAUX:
                post = f["programme"].get(plateforme) or {}
                heure = re.search(r"programmé pour (\S+)", post.get("message", ""))
                if not post.get("id") or bool(post.get("reseaux")) == voulue or not heure \
                        or datetime.fromisoformat(heure[1].replace("Z", "+00:00")) != date:
                    continue                            # absent, déjà bon, ou déjà sorti à une ancienne heure (jamais deux fois)
                pub = self.publieurs[plateforme]
                try:
                    pub.supprimer(post["id"])
                    f["programme"].pop(plateforme)
                    f["statut"] = VALIDE                # si la suite échoue, l'étape « publication » le refera
                    self.etat.sauvegarder()
                    res = pub.programmer(self.publication(cle, f, ep, plateforme, date))
                    f["programme"][plateforme] = {"id": res.id_distant, "message": res.message, **({"reseaux": True} if voulue else {})}
                    log.info("%s : version %s miniature sur %s", cle, "avec" if voulue else "sans", plateforme)
                except ErreurPublication as exc:
                    self.alerter(f"reseaux-{cle}-{plateforme}", f"{cle} : vidéo pas encore remplacée sur {NOMS[plateforme]} : {exc}")
                if all(p in f["programme"] or f.get("abandon", {}).get(p) for p in self.conf["publication"]["plateformes"]):
                    f["statut"] = PROGRAMME
                self.etat.sauvegarder()

    def publier_episode(self, cle: str, f: dict, ep: dict) -> None:
        test = bool(f.get("test"))
        if not f.get("video_url"):
            try:
                f["video_url"] = self.hebergeur.deposer(ep["_fichier"], nom=f"{cle}.mp4", remplacer=False)["url"]
            except ErreurHebergement as exc:
                self.alerter(f"heberg-{cle}", f"Hébergement de {cle} impossible : {exc}")
                return
        if not f.get("creneau") and not test:
            marge = timedelta(minutes=self.conf["cadence"]["marge_minutes"])
            prevu = f.get("creneau_prevu")
            if prevu and datetime.fromisoformat(prevu) >= self.maintenant() + marge:
                f["creneau"] = prevu
            else:
                f["creneau"] = self.prochain_creneau(planning.genre(f)).astimezone(timezone.utc).isoformat()
                if prevu:
                    self.alerter(f"decale-{cle}", f"{cle} validé trop près de son heure : décalé au "
                                 + planning.en_clair(datetime.fromisoformat(f["creneau"]), self.conf["cadence"]))
        if f.get("creneau") and not test and datetime.fromisoformat(f["creneau"]) < self.maintenant() + timedelta(minutes=10):
            ancien = f["creneau"]                       # créneau raté (Buffer en panne...) : prochain créneau libre, pas « maintenant »
            f["creneau"] = None
            f["creneau"] = self.prochain_creneau(planning.genre(f)).astimezone(timezone.utc).isoformat()
            self.alerter(f"rate-{cle}", f"{cle} n'a pas pu partir à {planning.en_clair(datetime.fromisoformat(ancien), self.conf['cadence'])}"
                         f" : reprogrammé au {planning.en_clair(datetime.fromisoformat(f['creneau']), self.conf['cadence'])}.")
        date = datetime.fromisoformat(f["creneau"]) if f.get("creneau") else self.maintenant()
        for plateforme in self.conf["publication"]["plateformes"]:
            if plateforme in f["programme"] or f.get("abandon", {}).get(plateforme):
                continue
            pub = self.publieurs[plateforme]
            p = self.publication(cle, f, ep, plateforme, date)
            try:
                place = pub.places_disponibles(plateforme) if not test else None
            except ErreurPublication as exc:
                log.warning("File Buffer illisible (%s) : %s attend le prochain passage, pas de doublon", exc, cle)
                continue
            if place == 0:
                self.alerter(f"file-{plateforme}", f"File Buffer pleine sur {NOMS[plateforme]} : {cle} attend une place.")
                continue
            try:
                res = pub.programmer(p)
            except ErreurPublication as exc:
                log.warning("Refus Buffer %s %s : %s", cle, plateforme, self.secrets.masquer(str(exc)))
                n = f.setdefault("refus", {}).get(plateforme, 0) + (0 if exc.temporaire else 1)
                f["refus"][plateforme] = n
                if n >= ABANDON_APRES:                  # erreur définitive répétée : on arrête de gaspiller le quota Buffer
                    f.setdefault("abandon", {})[plateforme] = True
                    self.alerter(f"abandon-{cle}-{plateforme}", f"{cle} : abandon sur {NOMS[plateforme]} après {n} refus de Buffer : {exc}")
                else:
                    self.alerter(f"pub-{cle}-{plateforme}", f"{cle} sur {NOMS[plateforme]} : {exc}")
                continue
            f["programme"][plateforme] = {"id": res.id_distant, "message": res.message}
            if p.video_url != f["video_url"]:
                f["programme"][plateforme]["reseaux"] = True
            self.etat.sauvegarder()
        self.programmer_story(cle, f, ep, date)
        if all(p in f["programme"] or f.get("abandon", {}).get(p) for p in self.conf["publication"]["plateformes"]):
            f["statut"] = BROUILLON if test else PROGRAMME
            lignes = [f"• {NOMS[p]} : {echapper(r['message'])}" for p, r in f["programme"].items()]
            tete = "📝 Brouillons créés dans Buffer (test, rien de publié)" if test else "📅 Programmé"
            self.bot.envoyer_message(f"{tete} — <b>{echapper(cle)}</b>\n" + "\n".join(lignes), reponse_a=f["message_id"])

    def programmer_story(self, cle: str, f: dict, ep: dict, date: datetime) -> None:
        """Story Instagram « NEW REEL » 1 h après le Reel : vidéo {cle}_story.mp4 fabriquée par le PC
        (modèle du profil + Reel qui joue dans le cadre). Sans lien cliquable : l'API ne le permet pas."""
        if "instagram" not in f["programme"] or f.get("story") or f.get("story_abandon"):
            return
        if date > self.maintenant() + FENETRE_STORY:
            return                                      # plus tard : une story ne prend jamais la place d'une vidéo
        nom = f"{cle}_story.mp4"
        try:
            asset = next((a for a in self.hebergeur.lister() if a["name"] == nom), None)
        except Exception as exc:  # noqa: BLE001  (la story ne doit jamais bloquer le Reel)
            log.warning("Story %s : liste des fichiers indisponible (%s)", cle, exc)
            return
        if not asset:
            return                                      # vidéo d'avant les stories : rien à faire
        try:
            if not f.get("test") and self.publieurs["instagram"].places_disponibles("instagram") == 0:
                return                                  # file pleine : nouvel essai au prochain passage, sans compter un refus
        except ErreurPublication as exc:
            log.warning("File Buffer illisible (%s) : story %s au prochain passage", exc, cle)
            return
        p = self.publication(cle, f, ep, "instagram", date + STORY_APRES)
        p.cle, p.texte, p.video_url, p.story = f"{cle}-story", "New reel 🔥", asset["browser_download_url"], True
        try:
            res = self.publieurs["instagram"].programmer(p)
        except ErreurPublication as exc:
            n = f.get("story_refus", 0) + 1
            f["story_refus"] = n
            if n >= ABANDON_APRES:
                f["story_abandon"] = True
            self.alerter(f"story-{cle}", f"{cle} : story Instagram refusée par Buffer : {exc}")
            return
        f["story"] = {"id": res.id_distant, "message": res.message}

    def replanifier(self) -> None:
        """Les créneaux de config.yaml ont changé : les vidéos déjà confiées à Buffer passent sur les nouveaux horaires.
        Chaque post Buffer est supprimé puis recréé par l'étape « publication » ; un Short YouTube relancé repart au
        prochain créneau libre via l'étape « miniatures YouTube ». Une seule fois par changement d'horaires."""
        voulus = sorted(self.conf["cadence"]["creneaux"])
        if self.etat.donnees.get("creneaux_appliques") == voulus:
            return
        if self.etat.donnees.get("creneaux_appliques") is None and not self.etat.episodes:
            self.etat.donnees["creneaux_appliques"] = voulus
            return
        tz = ZoneInfo(self.conf["cadence"]["fuseau"])
        limite = self.maintenant() + timedelta(hours=float(self.conf["cadence"].get("avance_min_heures", 3)))
        bon = lambda iso: datetime.fromisoformat(iso).astimezone(tz).strftime("%H:%M") in voulus
        deplaces, echecs = [], []

        def retirer(cle, plateformes, f):
            for p in plateformes:
                pid = (f["programme"].get(p) or {}).get("id")
                if pid:
                    self.publieurs[p].supprimer(pid)
                    f["programme"].pop(p)

        for cle, f in sorted(self.etat.episodes.items()):
            if f.get("test") or planning.genre(f) in planning.HEURES:     # les énigmes ne suivent pas les heures des combats
                continue
            try:
                if f["statut"] == PROGRAMME and f.get("creneau") and datetime.fromisoformat(f["creneau"]) > limite                         and not bon(f["creneau"]):
                    retirer(cle, list(f["programme"]), f)
                    if (f.get("story") or {}).get("id"):
                        self.publieurs["instagram"].supprimer(f["story"]["id"])
                    f.pop("story", None)
                    f["statut"] = VALIDE
                    f["creneau"] = f["creneau_prevu"] = None
                    deplaces.append(cle)
                elif f.get("relance_yt") and datetime.fromisoformat(f["relance_yt"]) > limite and not bon(f["relance_yt"]):
                    retirer(cle, ["youtube"], f)
                    f["programme"]["youtube"] = {"id": "", "message": "replanifié"}
                    f.pop("relance_yt")
                    f["relances_yt"] = max(0, f.get("relances_yt", 1) - 1)
                    deplaces.append(f"{cle} (YouTube)")
            except ErreurPublication as exc:
                echecs.append(f"{cle} : {exc}")
            self.etat.sauvegarder()
        # créneaux attribués dans l'ordre : les vidéos les plus anciennes d'abord
        a_placer = [c for c in deplaces if "(" not in c]
        for cle, dt in zip(a_placer, self.creneaux_libres(len(a_placer), limite) if a_placer else []):
            self.etat.episodes[cle]["creneau"] = self.etat.episodes[cle]["creneau_prevu"] = dt.astimezone(timezone.utc).isoformat()
        if not echecs:
            self.etat.donnees["creneaux_appliques"] = voulus
        if deplaces or echecs:
            lignes = [f"• {echapper(c)} → {planning.en_clair(datetime.fromisoformat(self.etat.episodes[c]['creneau']), self.conf['cadence'])}"
                      for c in a_placer]
            lignes += [f"• {echapper(c)} → prochain créneau libre" for c in deplaces if "(" in c]
            lignes += [f"⚠️ {echapper(e)}" for e in echecs]
            self.bot.envoyer_message("🕘 <b>Nouveaux horaires appliqués</b> (" + " et ".join(voulus) + ")\n" + "\n".join(lignes))

    def appliquer_essai(self) -> None:
        """Essai d'horaires (config.yaml > cadence.essai) : une seule fois, les vidéos en réserve prennent les nouvelles places.
        Combats : ceux dont l'heure n'existe plus passent après. « Trouve les 5 » : resserrées dans l'ordre.
        Une vidéo entièrement programmée, ou déjà chez YouTube, ne bouge jamais (elle sortirait deux fois)."""
        cadence = self.conf["cadence"]
        e = cadence.get("essai")
        if not e or self.etat.donnees.get("essai_applique") == e["du"]:
            return
        tz = ZoneInfo(cadence["fuseau"])
        debut = datetime.combine(datetime.fromisoformat(e["du"]).date(), time(0, 0), tz)
        sur_youtube = ((self.etat.donnees.get("chaines_youtube") or {}).get("crossover") or {}).get("videos") or {}
        lignes = []
        for genre in ("combat", "trouve5"):
            cad, bouge = planning.cadence_de(cadence, genre), []
            for cle, f in self.etat.episodes.items():
                iso = f.get("creneau") or f.get("creneau_prevu")
                if (planning.genre(f) != genre or f["statut"] not in (VALIDE, ENVOYE) or f.get("test")
                        or cle in sur_youtube or not iso):
                    continue
                dt = datetime.fromisoformat(iso).astimezone(tz)
                if dt >= debut and (genre == "trouve5" or dt not in planning.creneaux_du_jour(dt.date(), cad)):
                    try:
                        for p in list(f.get("programme") or {}):        # confiée en partie (EP196, TikTok) : retirée de Buffer d'abord
                            self.publieurs[p].supprimer(f["programme"][p]["id"])
                            f["programme"].pop(p)
                    except ErreurPublication as exc:
                        lignes.append(f"⚠️ {echapper(cle)} garde son heure : {echapper(str(exc))}")
                        continue
                    bouge.append((dt, cle, f))
            bouge.sort(key=lambda x: x[:2])
            for _, _, f in bouge:
                f["creneau"] = f["creneau_prevu"] = None
            for (_, cle, f), dt in zip(bouge, self.creneaux_libres(len(bouge), debut, genre) if bouge else []):
                f["creneau_prevu"] = dt.astimezone(timezone.utc).isoformat()
                lignes.append(f"• {echapper(cle)} → {planning.en_clair(dt, cadence)}")
        self.etat.donnees["essai_applique"] = e["du"]
        self.etat.sauvegarder()
        self.bot.envoyer_message(f"🧪 <b>Essai du {e['du']} au {e['au']}</b> : une énigme de map remplace le combat de 2 h.\n" + "\n".join(lignes))

    def echecs_fabrication(self) -> None:
        """Le générateur tourne avant le robot : s'il a échoué, Chahine doit le savoir (sinon rien n'arrive, sans explication)."""
        fichier = RACINE / "etat" / "echecs_fabrication.json"
        if not fichier.exists():
            return
        for e in json.loads(fichier.read_text(encoding="utf-8")):
            self.alerter(f"fab-{e['episode']}", f"La vidéo {e['episode']} n'a pas pu être fabriquée : {e['erreur']}")

    def miniatures_youtube(self) -> None:
        from .youtube import MiniaturesYouTube
        MiniaturesYouTube(self).cycle()

    def chaines_youtube(self) -> None:
        from .chaines_youtube import cycle
        cycle(self)

    def sorties(self) -> None:
        from .sortie import controler
        controler(self)

    def menage(self) -> None:
        jours = self.conf["publication"]["hebergement"]["conserver_jours"]
        for cle, f in self.etat.episodes.items():
            if f["statut"] == PROGRAMME and f.get("creneau"):
                if self.maintenant() > datetime.fromisoformat(f["creneau"]) + timedelta(hours=2):
                    f["statut"] = PUBLIE
            if f["statut"] in (PUBLIE, BROUILLON, REFUSE, EXPIRE) and f.get("video_url") and not f.get("nettoye"):
                ref = datetime.fromisoformat(f["creneau"]) if f.get("creneau") else datetime.fromisoformat(f["envoye_le"])
                if self.maintenant() > ref + timedelta(days=jours):
                    try:
                        self.hebergeur.supprimer_nom(f"{cle}.mp4"); f["nettoye"] = True
                        for annexe in (f"{cle}.json", f"{cle}.jpg", f"{cle}_couverture.jpg", f"{cle}_story.mp4", f"{cle}_reseaux.mp4"):   # fichiers du PC
                            self.hebergeur.supprimer_nom(annexe)
                    except ErreurHebergement as exc:
                        log.warning("Nettoyage de %s impossible : %s", cle, exc)

    # ------------------------------------------------------------------ cycle
    def _etape(self, nom: str, fonction) -> None:
        try:
            fonction()
        except Exception as exc:  # noqa: BLE001
            log.error("Étape « %s » en échec : %s", nom, self.secrets.masquer(traceback.format_exc()))
            self.alerter(f"etape-{nom}", f"Étape « {nom} » : {exc.__class__.__name__} : {exc}")

    def cycle(self) -> None:
        manquants = self.secrets.manquants()
        if manquants:
            raise SystemExit("Secrets manquants : " + ", ".join(manquants))
        for nom, fn in (("fabrication", self.echecs_fabrication), ("Telegram", self.lire_telegram), ("délais", self.gerer_delais),
                        ("nouveaux horaires", self.replanifier), ("essai d'horaires", self.appliquer_essai),
                        ("envoi des nouvelles vidéos", self.envoyer_nouveaux),
                        ("miniatures des énigmes", self.remplacer_enigmes), ("publication", self.publier_valides), ("miniatures YouTube", self.miniatures_youtube),
                        ("2e Short YouTube des 4 chaînes", self.chaines_youtube),
                        ("sorties Instagram et TikTok", self.sorties), ("ménage", self.menage)):
            self._etape(nom, fn)
        self.etat.sauvegarder()
