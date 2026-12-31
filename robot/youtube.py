"""Miniature YouTube posée par le robot (Buffer ne sait pas le faire : il n'envoie que la vidéo).

Autorisation (une seule fois, demandée par le bot Telegram) :
  1. le robot envoie sur Telegram un bouton « 🔐 Autoriser YouTube » (page Google officielle) ;
  2. Chahine clique « Autoriser » ; Google renvoie vers le réceptionniste Cloudflare (/youtube), qui garde le code ;
  3. au passage suivant, le robot échange ce code contre une autorisation durable, gardée dans le réceptionniste
     (base KV privée) : jamais dans le dépôt public, jamais dans les journaux.
Ensuite, après chaque publication YouTube d'une vidéo validée ✅ sur Telegram, le robot retrouve le Short sur la chaîne
et y pose la miniature néon (EPxxx_couverture.jpg, celle envoyée avec la vidéo sur Telegram), puis prévient sur Telegram.

Secrets GitHub : YOUTUBE_CLIENT_ID, YOUTUBE_CLIENT_SECRET (client OAuth « Application Web » du projet Google Cloud).
Sans eux, cette étape ne fait rien.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

from . import planning
from .etat import PROGRAMME, PUBLIE
from .reseau import ErreurHTTP, requete
from .telegram_bot import echapper

log = logging.getLogger(__name__)
PORTEES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly"
REDEMANDER = timedelta(hours=24)     # rappel du bouton d'autorisation tant qu'elle n'est pas donnée
ATTENTE_APRES_CRENEAU = timedelta(minutes=15)
ABANDON_APRES = timedelta(hours=36)  # Short introuvable sur la chaîne après ce délai : on prévient et on arrête
VERIF_APRES = timedelta(hours=2)     # Short toujours absent 2 h après son heure : Buffer a raté, le robot le relance
RELANCES_MAX = 3
# Envoi direct par l'API YouTube : possible en public sans audit Google depuis le 02/11/2026 (Revision History de l'API).
# Une vidéo n'est envoyée qu'une fois : l'état passe à « en cours » AVANT l'envoi ; après un échec, jamais de nouvel essai seul.
# 31/12/2026 : miniature posée juste après un envoi direct (vidéo pas encore traitée) = gardée en 16:9 seulement, la grille des Shorts
# montrait une image du combat (EP134, EP138, EP179, EP201). YouTube ne crée « sardefault.jpg » que si la grille a bien la miniature.
GRILLE = "https://i.ytimg.com/vi/{}/sardefault.jpg"
TRAITEMENT_YT = timedelta(minutes=20)    # laissé à YouTube entre deux poses
POSES_MAX = 8
REESSAI_DROITS = timedelta(hours=2)
POSES_PAR_PASSAGE = 6                    # par chaîne
FENETRE = timedelta(days=9)          # les couvertures restent 10 jours dans la release


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFKC", t or "").casefold()
    return re.sub(r"\s+", " ", t).strip()


class MiniaturesYouTube:
    cle, nom = "", "Crossover Arena"

    def __init__(self, orch):
        self.o = orch
        self.client_id = (os.environ.get("YOUTUBE_CLIENT_ID") or "").strip()
        self.client_secret = (os.environ.get("YOUTUBE_CLIENT_SECRET") or "").strip()
        self.session = orch.session or requests.Session()
        self._secrets = [self.client_secret]

    # ------------------------------------------------------------------ outils
    def masquer(self, texte: str) -> str:
        texte = self.o.secrets.masquer(texte)
        for v in self._secrets:
            if v and len(v) >= 6:
                texte = texte.replace(v, "***")
        return texte

    @property
    def tg(self) -> str:
        return self.o.secrets.telegram_token

    def etat(self) -> dict:
        return self.o.etat.donnees.setdefault("youtube", {})

    def relais(self) -> str | None:
        return self.o.adresse_relais()

    def cle_relais(self) -> dict:
        return {"X-Cle": hashlib.sha256(f"{self.tg}:robot".encode()).hexdigest()[:48]}

    def etat_oauth(self) -> str:
        return hashlib.sha256(f"{self.tg}:youtube".encode()).hexdigest()[:32]

    def lien_autorisation(self, relais: str) -> str:
        return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
            "client_id": self.client_id, "redirect_uri": relais + "/youtube", "response_type": "code",
            "scope": PORTEES, "access_type": "offline", "prompt": "consent", "state": self.etat_oauth()})

    # ------------------------------------------------------------------ autorisation
    def coffre(self, relais: str) -> dict:
        return requete(self.session, "GET", relais + "/youtube/jeton", headers=self.cle_relais(),
                       etiquette="Réceptionniste YouTube").json()

    def ranger(self, relais: str, chemin: str, corps: dict | None = None) -> None:
        requete(self.session, "POST", relais + chemin, json=corps or {}, headers=self.cle_relais(),
                etiquette="Réceptionniste YouTube")

    def echanger(self, relais: str, code: str) -> str:
        r = requete(self.session, "POST", "https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": self.client_id, "client_secret": self.client_secret,
            "redirect_uri": relais + "/youtube", "grant_type": "authorization_code"},
            accepter=(400, 401), etiquette="Google (autorisation)")
        corps = r.json()
        if not corps.get("refresh_token"):
            raise RuntimeError(f"Google a refusé l'autorisation : {corps.get('error_description') or corps.get('error')}")
        self._secrets.append(corps["refresh_token"])
        return corps["refresh_token"]

    def acces(self, refresh: str) -> str | None:
        """Jeton d'accès d'une heure. None si l'autorisation a été retirée (il faudra la redemander)."""
        r = requete(self.session, "POST", "https://oauth2.googleapis.com/token", data={
            "refresh_token": refresh, "client_id": self.client_id, "client_secret": self.client_secret,
            "grant_type": "refresh_token"}, accepter=(400, 401), etiquette="Google (accès)")
        corps = r.json()
        if corps.get("error") == "invalid_grant":
            return None
        if not corps.get("access_token"):
            raise RuntimeError(f"Google : {corps.get('error_description') or corps.get('error')}")
        self._secrets.append(corps["access_token"])
        return corps["access_token"]

    def demander(self, relais: str) -> None:
        e = self.etat()
        der = e.get("demande_le")
        if der and self.o.maintenant() - datetime.fromisoformat(der) < REDEMANDER:
            return
        texte = ("🔐 <b>Autorisation YouTube</b>\n"
                 "Pour que le robot pose lui-même la miniature néon sur chaque Short validé ✅, il faut ton accord une seule fois.\n\n"
                 "1. Touche le bouton ci-dessous (page Google officielle), choisis le compte <b>crossoverarena001</b> / chaîne "
                 "<b>Crossover Arena</b>.\n2. Si Google affiche « appli non validée » : <i>Paramètres avancés</i> → <i>Accéder</i> "
                 "(normal, c'est ton robot à toi).\n3. Touche <b>Autoriser</b>.\n\nLe robot confirme ici au passage suivant.")
        self.o.bot.appel("sendMessage", json_corps={
            "chat_id": self.o.bot.chat_id, "text": texte, "parse_mode": "HTML", "disable_web_page_preview": True,
            "reply_markup": {"inline_keyboard": [[{"text": "🔐 Autoriser YouTube", "url": self.lien_autorisation(relais)}]]}})
        e["demande_le"] = self.o.maintenant().isoformat()

    def autorisation(self, relais: str) -> str | None:
        """Jeton d'accès prêt à servir, ou None (autorisation demandée sur Telegram)."""
        c = self.coffre(relais)
        refresh = c.get("refresh")
        if refresh:
            self._secrets.append(refresh)
        if not refresh and c.get("code"):
            self._secrets.append(c["code"])
            try:
                refresh = self.echanger(relais, c["code"])
            finally:
                self.ranger(relais, "/youtube/code-lu")                 # un code ne sert qu'une fois
            self.ranger(relais, "/youtube/jeton", {"refresh": refresh})
            self.etat().update(autorise_le=self.o.maintenant().isoformat(), demande_le=None)
            self.o.bot.envoyer_message("✅ <b>YouTube autorisé</b> : le robot posera la miniature néon sur chaque Short "
                                       "validé, après sa publication.")
        if not refresh:
            self.demander(relais)
            return None
        jeton = self.acces(refresh)
        if jeton is None:                                                # autorisation retirée côté Google
            self.ranger(relais, "/youtube/oubli")
            self.etat().update(autorise_le=None, demande_le=None)
            self.o.alerter("youtube-retire", "L'autorisation YouTube a été retirée : le robot la redemande.")
            self.demander(relais)
        return jeton

    # ------------------------------------------------------------------ miniatures
    @staticmethod
    def heure_yt(f: dict) -> datetime:
        """Heure prévue sur YouTube : celle de la dernière relance, sinon le créneau."""
        return datetime.fromisoformat(f.get("relance_yt") or f["creneau"])

    def relancer(self, cle: str, f: dict) -> bool:
        """Buffer n'a pas publié le Short : on le reprogramme chez Buffer au prochain créneau libre (même titre, même texte).
        Pas « tout de suite » : Buffer refuse plus de 2 Shorts YouTube par jour, et les créneaux du jour sont déjà pris."""
        directs = ((self.o.etat.donnees.get("chaines_youtube") or {}).get("crossover") or {}).get("videos") or {}
        if directs.get(cle):                    # déjà confiée à l'envoi direct : une relance chez Buffer ferait un doublon
            return False
        n = f.get("relances_yt", 0)
        if n >= RELANCES_MAX or not f.get("video_url") or f.get("nettoye") or not f.get("meta"):
            return False
        from .publieurs import ErreurPublication
        date = self.o.prochain_creneau(planning.genre(f)).astimezone(timezone.utc)
        try:
            res = self.o.publieurs["youtube"].programmer(
                self.o.publication(cle, f, dict(f["meta"], id=cle), "youtube", date))
        except ErreurPublication as exc:
            f["relance_erreur"] = self.masquer(str(exc))[:300]
            log.warning("Relance Buffer %s refusée : %s", cle, f["relance_erreur"])
            self.o.alerter(f"relance-{cle}", f"{cle} absent de YouTube, relance Buffer refusée : {exc}")
            return False
        f["relances_yt"] = n + 1
        f["relance_yt"] = date.isoformat()
        f["programme"]["youtube"] = {"id": res.id_distant, "message": res.message}
        self.o.bot.envoyer_message(f"⚠️ <b>{echapper(cle)}</b> n'est pas sorti sur YouTube (Buffer a raté). "
                                   f"Le robot l'a relancé au prochain créneau libre : {echapper(planning.en_clair(date, self.o.conf['cadence']))} "
                                   f"(essai {n + 1}/{RELANCES_MAX}).")
        return True

    def a_traiter(self) -> list[tuple[str, dict]]:
        maintenant = self.o.maintenant()
        sortie = []
        for cle, f in self.o.etat.episodes.items():
            if f.get("test") or f.get("miniature_yt") or f["statut"] not in (PROGRAMME, PUBLIE):
                continue
            if "youtube" not in (f.get("programme") or {}) or not f.get("creneau"):
                continue
            creneau = self.heure_yt(f)
            if creneau + ATTENTE_APRES_CRENEAU <= maintenant <= creneau + FENETRE:
                sortie.append((cle, f))
        return sortie

    def shorts_recents(self, jeton: str) -> dict[str, str]:
        h = {"Authorization": f"Bearer {jeton}"}
        ch = requete(self.session, "GET", "https://www.googleapis.com/youtube/v3/channels",
                     params={"part": "contentDetails", "mine": "true"}, headers=h, etiquette="YouTube chaîne").json()
        uploads = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        pl = requete(self.session, "GET", "https://www.googleapis.com/youtube/v3/playlistItems",
                     params={"part": "snippet", "playlistId": uploads, "maxResults": 50}, headers=h,
                     etiquette="YouTube vidéos").json()
        return {_norm(it["snippet"]["title"]): it["snippet"]["resourceId"]["videoId"] for it in pl.get("items", [])}

    def couverture(self, cle: str) -> bytes | None:
        h = self.o.conf["publication"]["hebergement"]
        depot = h.get("depot") or self.o.secrets.github_depot
        url = f"https://github.com/{depot}/releases/download/{h.get('tag_release', 'videos')}/{cle}_couverture.jpg"
        r = requete(self.session, "GET", url, accepter=(404,), etiquette="Couverture")
        return r.content if r.status_code == 200 and r.content else None

    def poser(self, jeton: str, video_id: str, image: bytes) -> None:
        requete(self.session, "POST", "https://www.googleapis.com/upload/youtube/v3/thumbnails/set",
                params={"videoId": video_id, "uploadType": "media"}, data=image,
                headers={"Authorization": f"Bearer {jeton}", "Content-Type": "image/jpeg"}, etiquette="YouTube miniature")

    def entrees_grille(self) -> list[tuple[str, dict, str, datetime, str | None]]:
        """(épisode, mémoire du contrôle, adresse du Short, heure de sortie, heure d'envoi) des vidéos à contrôler."""
        directs = ((self.o.etat.donnees.get("chaines_youtube") or {}).get("crossover") or {}).get("videos") or {}
        sortie = []
        for cle, f in sorted(self.o.etat.episodes.items()):
            v = directs.get(cle) or {}
            vid = f.get("youtube_id") or v.get("id")
            if vid and f.get("creneau") and not f.get("test") and not f.get("nettoye"):
                sortie.append((cle, f, vid, datetime.fromisoformat(v["sortie"]) if v.get("sortie") else self.heure_yt(f), v.get("envoye_le")))
        return sortie

    def controler_grille(self, jeton: str) -> None:
        """Chaque Short dont on connaît l'adresse : miniature reposée une fois avant la sortie, puis contrôlée et reposée
        jusqu'à ce qu'elle soit vraiment dans la grille des Shorts."""
        t, poses = self.o.maintenant(), 0
        droits = self.o.etat.donnees.setdefault("miniatures_refusees", {})   # chaîne sans numéro validé : 1 essai toutes les 2 h (quota)
        if droits.get(self.nom) and t < datetime.fromisoformat(droits[self.nom]) + REESSAI_DROITS:
            return
        for cle, f, vid, sortie, envoi in self.entrees_grille():
            if f.get("grille_yt") or t > sortie + FENETRE:
                continue
            memo = f.setdefault("poses_yt", {"n": 0})
            if memo.get("le") and t < datetime.fromisoformat(memo["le"]) + TRAITEMENT_YT:
                continue
            try:
                if t < sortie:                              # encore privée : une seule pose, le contrôle viendra après la sortie
                    if memo["n"] or (envoi and t < datetime.fromisoformat(envoi) + TRAITEMENT_YT):
                        continue
                elif requete(self.session, "GET", GRILLE.format(vid), params={"t": int(t.timestamp())}, accepter=(404,),
                             etiquette="Miniature affichée").status_code == 200:
                    f["grille_yt"] = True
                    log.info("Miniature visible dans la grille des Shorts : %s %s (%s)", self.nom, cle, vid)
                    continue
                if memo["n"] >= POSES_MAX:
                    self.o.alerter(f"yt-grille-{self.cle}{cle}", f"{self.nom} {cle} : la miniature ne s'affiche toujours pas dans la "
                                   f"grille des Shorts. https://youtube.com/shorts/{vid}")
                    continue
                if poses >= POSES_PAR_PASSAGE:
                    break
                poses += 1
                memo.update(n=memo["n"] + 1, le=t.isoformat())
                image = self.couverture(cle)
                if image:
                    self.poser(jeton, vid, image)
                    droits.pop(self.nom, None)
                    log.info("Miniature reposée : %s %s (%s), essai %d", self.nom, cle, vid, memo["n"])
                else:
                    log.warning("Miniature %s %s : couverture introuvable", self.nom, cle)
            except Exception as exc:  # noqa: BLE001  (une vidéo effacée ne bloque pas les autres)
                corps = str(getattr(exc, "corps", ""))
                log.warning("Miniature %s %s : %s", self.nom, cle, self.masquer(f"{exc} {corps}")[:300])
                if "permissions to upload and set custom video thumbnails" in corps:
                    memo["n"] -= 1
                    memo.pop("le", None)
                    droits[self.nom] = t.isoformat()
                    self.o.alerter(f"yt-droits-{self.cle}", f"Miniatures {self.nom} bloquées : dans YouTube Studio de cette chaîne, "
                                   "Paramètres → Chaîne → Accès aux fonctionnalités → valider le numéro de téléphone "
                                   "(ou youtube.com/verify). Le robot réessaie tout seul ensuite.")
                    return

    # ------------------------------------------------------------------ envoi direct (sans Buffer)
    def envoyer(self, jeton: str, f: dict) -> dict:
        """Envoie la vidéo sur la chaîne, en public. Renvoie la ressource vidéo de YouTube (id, status)."""
        m = f["meta"]
        video = requete(self.session, "GET", f["video_url"], timeout=300, etiquette="Vidéo hébergée").content
        corps = {"snippet": {"title": m["titre"][:100], "description": m.get("youtube_description") or m.get("legende", ""),
                             "categoryId": str(self.o.conf["publication"]["buffer"].get("youtube_categorie", "20"))},
                 "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False,
                            "containsSyntheticMedia": bool(self.o.conf["publication"].get("contenu_ia"))}}
        h = {"Authorization": f"Bearer {jeton}"}
        r = requete(self.session, "POST", "https://www.googleapis.com/upload/youtube/v3/videos",
                    params={"uploadType": "resumable", "part": "snippet,status"}, json=corps,
                    headers={**h, "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(len(video))},
                    etiquette="YouTube ouverture d'envoi")
        return requete(self.session, "PUT", r.headers["Location"], data=video, headers={**h, "Content-Type": "video/mp4"},
                       timeout=600, tentatives=1, etiquette="YouTube envoi").json()

    def envois_directs(self, jeton: str) -> None:
        """Vidéos listées dans config.yaml (publication.youtube_direct) : validées et refusées par Buffer sur YouTube."""
        for cle in self.o.conf["publication"].get("youtube_direct") or []:
            f = self.o.etat.episodes.get(cle)
            if (not f or f.get("youtube_direct") or f.get("test") or f["statut"] not in (PROGRAMME, PUBLIE)
                    or "youtube" in (f.get("programme") or {}) or not f.get("video_url") or f.get("nettoye")):
                continue
            f["youtube_direct"] = "en cours"
            self.o.etat.sauvegarder()
            try:
                v = self.envoyer(jeton, f)
            except Exception as exc:  # noqa: BLE001
                f["youtube_direct"] = "échec : " + self.masquer(f"{exc} {getattr(exc, 'corps', '')}")[:400]
                self.o.etat.sauvegarder()
                log.error("Envoi direct %s : %s", cle, f["youtube_direct"])
                self.o.alerter(f"yt-direct-{cle}", f"{cle} : envoi direct sur YouTube refusé. {f['youtube_direct'][:200]}")
                continue
            f["youtube_id"] = v["id"]
            f["poses_yt"] = {"n": 0, "le": self.o.maintenant().isoformat()}     # reposée après le traitement par YouTube
            f["youtube_direct"] = f"{v['status'].get('privacyStatus')} / {v['status'].get('uploadStatus')}"
            self.o.etat.sauvegarder()
            log.info("Envoi direct YouTube : %s (%s) %s", cle, v["id"], f["youtube_direct"])
            image = self.couverture(cle)
            if image:
                self.poser(jeton, v["id"], image)
                f["miniature_yt"] = True
            self.o.bot.envoyer_message(f"▶️ <b>{echapper(cle)}</b> envoyé directement sur YouTube, sans Buffer\n"
                                       f"https://youtube.com/shorts/{v['id']}")

    def cycle(self) -> None:
        if not (self.client_id and self.client_secret):
            return
        relais = self.relais()
        if not relais:
            log.warning("Miniatures YouTube : adresse du réceptionniste inconnue")
            return
        try:
            jeton = self.autorisation(relais)
            if not jeton:
                return
            self.envois_directs(jeton)
            self.controler_grille(jeton)
            liste = self.a_traiter()
            if not liste:
                return
            videos = self.shorts_recents(jeton)
            for cle, f in liste:
                titre = _norm(f.get("titre", ""))[:100]
                vid = videos.get(titre) or next((v for t, v in videos.items() if titre and (t.startswith(titre[:60]))), None)
                if not vid:
                    retard = self.o.maintenant() - self.heure_yt(f)
                    if retard > VERIF_APRES and self.relancer(cle, f):
                        continue
                    if retard > ABANDON_APRES or (retard > VERIF_APRES and f.get("relances_yt", 0) >= RELANCES_MAX):
                        f["miniature_yt"] = "introuvable"
                        self.o.alerter(f"yt-{cle}", f"{cle} : toujours absent de YouTube malgré les relances. "
                                       "À vérifier dans Buffer.")
                    continue
                image = self.couverture(cle)
                if not image:
                    f["miniature_yt"] = "sans couverture"
                    continue
                self.poser(jeton, vid, image)
                f["miniature_yt"] = True
                f["youtube_id"] = vid
                log.info("Miniature YouTube posée : %s (%s)", cle, vid)
                self.o.bot.envoyer_message(f"🖼️ Miniature YouTube posée ✅ — <b>{echapper(cle)}</b>\n"
                                           f"https://youtube.com/shorts/{vid}")
        except ErreurHTTP as exc:
            if "permissions to upload and set custom video thumbnails" in str(getattr(exc, "corps", "")):
                self.o.alerter("yt-droits", "Miniatures YouTube bloquées : la chaîne n'a pas encore les « fonctionnalités "
                               "intermédiaires ». YouTube Studio → Paramètres → Chaîne → Accès aux fonctionnalités → "
                               "Valider votre numéro de téléphone. Le robot réessaie tout seul ensuite.")
                return
            raise RuntimeError(self.masquer(f"{exc} {getattr(exc, 'corps', '')[:300]}")) from None
