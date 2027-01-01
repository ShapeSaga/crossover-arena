"""2e Short du jour sur les 4 chaînes YouTube de Chahine, sans Buffer (Buffer gratuit : 1 Short par 24 h et par chaîne).

Ce robot est le seul à avoir les clés Google et il passe toutes les 10 minutes : il sert donc aussi Shape Saga, Swamp Replay
et Kevin Got Cooked. Il lit leur état public (etat/etat.json), prend les vidéos programmées que Buffer n'a pas mises sur YouTube
(« abandon.youtube ») et les envoie jusqu'à 36 h avant, en privé avec une heure de publication : YouTube les publie à l'heure pile.
Liste des chaînes : config.yaml > publication.youtube_chaines. Une autorisation Google par chaîne, demandée sur Telegram,
gardée dans le réceptionniste (KV privée). Une vidéo n'est jamais envoyée deux fois.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

import yaml

from . import planning
from .etat import PROGRAMME, PUBLIE, VALIDE
from .reseau import requete
from .telegram_bot import echapper
from .youtube import FENETRE, REDEMANDER, MiniaturesYouTube

log = logging.getLogger(__name__)
API = "https://www.googleapis.com"
AVANCE = timedelta(hours=36)
RETARD_MAX = timedelta(hours=48)     # robot en panne : les vidéos des 2 derniers jours sont rattrapées
# 28/12/2026 : Buffer gratuit ne publie plus les Shorts tout seul (status.buffer.com). Un Short confié à Buffer et absent de la
# chaîne 20 min après son heure part donc en direct. Si Buffer remarche, il est trouvé sur la chaîne et rien n'est renvoyé.
ATTENTE_BUFFER = timedelta(minutes=20)
RATTRAPAGE_BUFFER = RETARD_MAX
# Surveillance (31/12/2026) : 12 vidéos n'étaient jamais sorties sur YouTube sans que personne ne le voie. Toutes les heures, chaque
# vidéo dont l'heure est passée est cherchée sur la vraie chaîne : envoi coupé et absent = renvoyé, sinon alerte Telegram.
SURVEILLANCE = timedelta(minutes=55)
DELAI_SORTIE = timedelta(minutes=90)
RENVOIS_MAX = 2
ESSAIS_MAX = 3                       # ouvertures d'envoi refusées (aucune vidéo créée) avant d'abandonner
ENVOIS_PAR_PASSAGE = 4
MAUVAISE_CHAINE = ("eniJuhu0L40", "968shVpK8g8", "wVcs9kOld_4")   # 26/12 : envoyées par erreur sur Crossover, à renvoyer sur leur chaîne


def _nu(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (t or "").casefold())


def extraire(video: bytes, seconde: float) -> bytes | None:
    """Une image de la vidéo, en JPEG (YouTube : 2 Mo au plus)."""
    import subprocess
    import tempfile
    from pathlib import Path

    import imageio_ffmpeg
    with tempfile.TemporaryDirectory() as d:
        source, image = Path(d) / "v.mp4", Path(d) / "i.jpg"
        source.write_bytes(video)
        for t in (seconde, 0):                                           # seconde au-delà de la fin : première image
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-y", "-ss", str(t), "-i", str(source), "-frames:v", "1",
                            "-q:v", "3", str(image)], timeout=120, check=False)
            if image.exists() and image.stat().st_size:
                return image.read_bytes()
    return None


class ChaineYouTube(MiniaturesYouTube):
    """Une chaîne. « cle » vide = Crossover Arena, avec l'autorisation déjà donnée pour les miniatures."""

    def __init__(self, orch, reglages: dict):
        super().__init__(orch)
        self.cle, self.nom, self.depot = reglages.get("cle") or "", reglages["nom"], reglages.get("depot") or ""
        self.rattraper = reglages.get("rattraper") or {}                 # {épisode: nouvelle heure} : vidéos jamais sorties
        self.remplacer = reglages.get("remplacer") or {}                 # {épisode: ancienne adresse} : version corrigée à envoyer
        self.miniatures = reglages.get("miniatures") or {}               # {épisode: seconde} choisie à l'œil pour YouTube
        self._episodes: dict | None = None
        self.memo = orch.etat.donnees.setdefault("chaines_youtube", {}).setdefault(self.cle or "crossover", {})
        self.videos = self.memo.setdefault("videos", {})

    # ------------------------------------------------------------------ autorisation (une par chaîne)
    def etat_oauth(self) -> str:
        return super().etat_oauth() + (f".{self.cle}" if self.cle else "")

    def coffre(self, relais: str) -> dict:
        return requete(self.session, "GET", relais + "/youtube/jeton" + (f"?c={self.cle}" if self.cle else ""),
                       headers=self.cle_relais(), etiquette="Réceptionniste YouTube").json()

    def ranger(self, relais: str, chemin: str, corps: dict | None = None) -> None:
        super().ranger(relais, chemin + (f"?c={self.cle}" if self.cle else ""), corps)

    def bonne_chaine(self, jeton: str) -> tuple[bool, str]:
        r = requete(self.session, "GET", f"{API}/youtube/v3/channels", params={"part": "snippet", "mine": "true"},
                    headers={"Authorization": f"Bearer {jeton}"}, etiquette="YouTube chaîne").json()
        s = (r.get("items") or [{}])[0].get("snippet") or {}
        return _nu(self.nom) in (_nu(s.get("title")), _nu(s.get("customUrl"))), s.get("title") or "aucune"

    def acces_chaine(self, relais: str) -> str | None:
        """Jeton d'accès, ou None s'il faut (re)demander l'autorisation."""
        c = self.coffre(relais)
        refresh = c.get("refresh")
        if c.get("code") and self.cle:                                   # nouvel accord donné : il l'emporte
            self._secrets.append(c["code"])
            try:
                refresh = self.echanger(relais, c["code"])
            finally:
                self.ranger(relais, "/youtube/code-lu")                 # un code ne sert qu'une fois
            jeton = self.acces(refresh)
            ok, vue = self.bonne_chaine(jeton) if jeton else (False, "aucune")
            if not ok:                                                   # jamais une vidéo sur la chaîne d'un autre projet
                self.memo["demande_le"] = None
                self.o.bot.envoyer_message(f"❌ Tu as choisi la chaîne « {echapper(vue)} », il fallait <b>{echapper(self.nom)}</b>. "
                                           "Le bouton revient juste après.")
                return None
            self.ranger(relais, "/youtube/jeton", {"refresh": refresh})
            self.memo.update(autorise_le=self.o.maintenant().isoformat(), demande_le=None)
            self.o.bot.envoyer_message(f"✅ <b>{echapper(self.nom)}</b> : YouTube autorisé, 2 vidéos par jour.")
            return jeton
        if not refresh or (self.cle and not self.memo.get("autorise_le")):   # jamais autorisée ici : ce jeton n'est pas le sien
            return None
        self._secrets.append(refresh)
        jeton = self.acces(refresh)
        if jeton is None and self.cle:                                   # autorisation retirée côté Google
            self.ranger(relais, "/youtube/oubli")
            self.memo.update(autorise_le=None, demande_le=None)
        return jeton

    # ------------------------------------------------------------------ vidéos
    def lire(self, fichier: str) -> str:
        return requete(self.session, "GET", f"https://raw.githubusercontent.com/{self.depot}/main/{fichier}",
                       etiquette=f"{self.nom} {fichier}").content.decode("utf-8")

    def episodes(self) -> dict:
        import json
        if self._episodes is None:
            self._episodes = json.loads(self.lire("etat/etat.json"))["episodes"] if self.depot else self.o.etat.episodes
        return self._episodes

    def a_envoyer(self) -> list[tuple[str, dict]]:
        t = self.o.maintenant()
        episodes = {cle: dict(f, creneau=self.rattraper[cle]) if cle in self.rattraper else f for cle, f in self.episodes().items()}
        return [(cle, f) for cle, f in sorted(episodes.items(), key=lambda x: x[1].get("creneau") or "")
                if f.get("statut") in (VALIDE, PROGRAMME, PUBLIE) and not f.get("test") and not f.get("youtube_direct")
                and not ((self.videos.get(cle) or {}).get("statut") and self.videos[cle].get("id") not in MAUVAISE_CHAINE)
                and f.get("creneau") and f.get("video_url") and f.get("meta") and not f.get("nettoye")
                and (-AVANCE <= t - datetime.fromisoformat(f["creneau"]) <= RETARD_MAX if cle in self.rattraper
                     else self.a_l_heure(f, t - datetime.fromisoformat(f["creneau"])))]

    def reprendre_retirees(self, relais: str) -> None:
        """01/01 : vidéos corrigées après leur envoi. Le robot n'a pas le droit d'effacer sur YouTube : Chahine supprime l'ancienne
        (encore privée) ; absente à 2 passages de suite, la nouvelle part à sa place, pour la même heure. Jamais les deux à la fois."""
        t = self.o.maintenant()
        liste = {cle: x for cle, x in self.remplacer.items() if (self.videos.get(cle) or {}).get("id") == x
                 and datetime.fromisoformat(self.videos[cle].get("sortie") or t.isoformat()) > t + timedelta(minutes=30)}
        if not liste:
            return
        jeton = self.acces_chaine(relais)
        if not jeton:
            return
        r = requete(self.session, "GET", f"{API}/youtube/v3/videos", params={"part": "id", "id": ",".join(liste.values())},
                    headers={"Authorization": f"Bearer {jeton}"}, etiquette="YouTube anciennes versions").json()
        if "items" not in r:
            return
        la = {i["id"] for i in r["items"]}
        for cle, ancienne in liste.items():
            v = self.videos[cle]
            v["absente"] = 0 if ancienne in la else v.get("absente", 0) + 1
            if v["absente"] >= 2:
                del self.videos[cle]
                for memo in ("poses_yt", "grille_yt"):
                    self.episodes().get(cle, {}).pop(memo, None)
                log.info("%s %s : ancienne version retirée par Chahine, la nouvelle part", self.nom, cle)

    # ------------------------------------------------------------------ miniatures des autres chaînes
    def couverture(self, cle: str) -> bytes | None:
        """Shape Saga, Swamp, Kevin : image choisie (config.yaml > miniatures), sinon « miniature_s » de la fiche, prise dans la vidéo."""
        if not self.depot:
            return super().couverture(cle)
        f = self.episodes().get(cle) or {}
        if not f.get("video_url"):
            return None
        video = requete(self.session, "GET", f["video_url"], timeout=300, etiquette="Vidéo hébergée").content
        return extraire(video, float(self.miniatures.get(cle, (f.get("meta") or {}).get("miniature_s", 1.5))))

    def entrees_grille(self):
        if not self.depot:
            return super().entrees_grille()
        sortie = []
        for cle, v in sorted(self.videos.items()):
            f = self.episodes().get(cle) or {}
            if v.get("id") and v["id"] not in MAUVAISE_CHAINE and f.get("creneau") and f.get("video_url") and not f.get("nettoye"):
                sortie.append((cle, v, v["id"], datetime.fromisoformat(v.get("sortie") or f["creneau"]), v.get("envoye_le")))
        return sortie

    # ------------------------------------------------------------------ surveillance
    def surveiller(self, jeton: str) -> None:
        """Chaque vidéo dont l'heure est passée est-elle vraiment sur la chaîne, et publique ?"""
        t, h = self.o.maintenant(), {"Authorization": f"Bearer {jeton}"}
        ch = requete(self.session, "GET", f"{API}/youtube/v3/channels", params={"part": "contentDetails", "mine": "true"},
                     headers=h, etiquette="YouTube chaîne").json()
        pl = requete(self.session, "GET", f"{API}/youtube/v3/playlistItems", headers=h, etiquette="YouTube vidéos",
                     params={"part": "snippet,status", "maxResults": 50,
                             "playlistId": ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]}).json()
        vues = {i["snippet"]["resourceId"]["videoId"]: i for i in pl["items"]}
        for cle in [k for k, x in self.videos.items() if x.get("statut") == "retrouvé sur la chaîne" and self.par_buffer(self.episodes().get(k) or {})]:
            del self.videos[cle]                                         # 31/12, 1er passage : EP109 et EP119 (même titre) confondues
        prises = {x.get("id") for x in self.videos.values()} | {f.get("youtube_id") for f in self.episodes().values()}
        for cle, f in sorted(self.episodes().items()):
            v = self.videos.get(cle) or {}
            if f.get("statut") not in (VALIDE, PROGRAMME, PUBLIE) or f.get("test") or not f.get("creneau") or not f.get("meta"):
                continue
            sortie = datetime.fromisoformat(v.get("sortie") or self.rattraper.get(cle) or f["creneau"])
            retard, vid = t - sortie, v.get("id") or f.get("youtube_id")
            if retard > FENETRE:
                continue
            if not vid:                                                  # sortie par Buffer, ou envoi coupé mais bien arrivé
                titre = _nu(f["meta"]["titre"])[:60]
                marge = timedelta(hours=1) if self.par_buffer(f) and not v else AVANCE + timedelta(hours=1)
                ecarts = {x: abs(datetime.fromisoformat(i["snippet"]["publishedAt"].replace("Z", "+00:00")) - sortie)
                          for x, i in vues.items() if x not in prises and _nu(i["snippet"]["title"])[:60] == titre and
                          sortie - marge <= datetime.fromisoformat(i["snippet"]["publishedAt"].replace("Z", "+00:00")) <= sortie + RETARD_MAX}
                vid = min(ecarts, key=ecarts.get, default=None)          # titres répétés : la plus proche de l'heure prévue
                if vid and (v or self.par_buffer(f)):
                    self.videos.setdefault(cle, {}).update(id=vid, statut="retrouvé sur la chaîne" if v else "sorti par Buffer")
                    prises.add(vid)
            if not vid and v.get("statut"):                              # envoi coupé, et la chaîne confirme qu'il n'est pas arrivé
                # sans « debut », YouTube avait refusé l'ouverture (panne, quota) : aucune vidéo créée, on peut toujours réessayer
                if not v.get("debut") or (t - datetime.fromisoformat(v["debut"]) >= SURVEILLANCE and v.get("renvois", 0) < RENVOIS_MAX):
                    self.videos[cle] = {"renvois": v.get("renvois", 0) + 1}
                    log.warning("%s %s : envoi jamais arrivé, il repart", self.nom, cle)
                    continue
            if not DELAI_SORTIE <= retard <= RETARD_MAX:
                continue
            if not vid or vid not in vues:
                self.o.alerter(f"yt-absente-{self.cle}{cle}", f"{self.nom} {cle} n'est pas sorti sur YouTube, à regarder avec Claude.")
            elif (vues[vid].get("status") or {}).get("privacyStatus", "public") != "public":
                self.o.alerter(f"yt-privee-{self.cle}{cle}", f"{self.nom} {cle} est resté privé sur YouTube : https://youtube.com/shorts/{vid}")
        self.memo["surveille_le"] = t.isoformat()

    def suivre(self, relais: str, jeton: str | None = None) -> None:
        """Après les envois : surveillance (1 fois par heure) puis miniatures des 3 autres chaînes."""
        t, der = self.o.maintenant(), self.memo.get("surveille_le")
        due = not der or t - datetime.fromisoformat(der) >= SURVEILLANCE
        grille = bool(self.depot) and any(not v.get("grille_yt") and t <= s + FENETRE for _, v, _, s, _ in self.entrees_grille())
        if not (due or grille) or (self.cle and not self.memo.get("autorise_le")):
            return
        jeton = jeton or self.acces_chaine(relais)
        if not jeton:
            return
        if due:
            self.surveiller(jeton)
        if self.depot:                                                   # Crossover : fait par MiniaturesYouTube.cycle
            self.controler_grille(jeton)

    @staticmethod
    def par_buffer(f: dict) -> bool:
        return "youtube" in (f.get("programme") or {})

    def a_l_heure(self, f: dict, retard: timedelta) -> bool:
        if self.par_buffer(f):
            return ATTENTE_BUFFER <= retard <= RATTRAPAGE_BUFFER
        return bool((f.get("abandon") or {}).get("youtube")) and -AVANCE <= retard <= RETARD_MAX

    def ratees_par_buffer(self, jeton: str, liste: list[tuple[str, dict]]) -> list[tuple[str, dict]]:
        """Retire de la liste les vidéos que Buffer a bien publiées (même titre, sorties autour de leur créneau)."""
        if not any(self.par_buffer(f) for _, f in liste):
            return liste
        h = {"Authorization": f"Bearer {jeton}"}
        ch = requete(self.session, "GET", f"{API}/youtube/v3/channels", params={"part": "contentDetails", "mine": "true"},
                     headers=h, etiquette="YouTube chaîne").json()
        pl = requete(self.session, "GET", f"{API}/youtube/v3/playlistItems", headers=h, etiquette="YouTube vidéos",
                     params={"part": "snippet", "maxResults": 50,
                             "playlistId": ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]}).json()
        reste = []
        for cle, f in liste:
            titre, creneau = _nu(f["meta"]["titre"])[:60], datetime.fromisoformat(f["creneau"])
            vu = self.par_buffer(f) and next(
                (s["resourceId"]["videoId"] for s in (i["snippet"] for i in pl["items"]) if _nu(s["title"])[:60] == titre
                 and datetime.fromisoformat(s["publishedAt"].replace("Z", "+00:00")) >= creneau - timedelta(hours=1)), None)
            if vu:
                self.videos[cle] = {"id": vu, "statut": "sorti par Buffer"}
            else:
                reste.append((cle, f))
        return reste

    def ouvrir(self, jeton: str, f: dict, pub: dict) -> tuple[str, bytes, bool]:
        """Prépare l'envoi (aucune vidéo n'est encore créée). Renvoie (adresse d'envoi, vidéo, programmée ?)."""
        m = f["meta"]
        video = requete(self.session, "GET", f["video_url"], timeout=300, etiquette="Vidéo hébergée").content
        creneau = datetime.fromisoformat(f["creneau"]).astimezone(timezone.utc)
        plus_tard = creneau > self.o.maintenant() + timedelta(minutes=15)
        statut = {"privacyStatus": "private" if plus_tard else "public", "selfDeclaredMadeForKids": False,
                  "containsSyntheticMedia": bool(pub.get("contenu_ia"))}
        if plus_tard:
            statut["publishAt"] = creneau.strftime("%Y-%m-%dT%H:%M:%SZ")
        texte = f"{m.get('youtube_description') or m.get('legende', '')}\n\n{' '.join(m.get('hashtags') or [])}".strip()
        corps = {"snippet": {"title": m["titre"][:100], "description": texte,
                             "categoryId": str((pub.get("buffer") or {}).get("youtube_categorie", "24"))}, "status": statut}
        r = requete(self.session, "POST", f"{API}/upload/youtube/v3/videos",
                    params={"uploadType": "resumable", "part": "snippet,status"}, json=corps,
                    headers={"Authorization": f"Bearer {jeton}", "X-Upload-Content-Type": "video/mp4",
                             "X-Upload-Content-Length": str(len(video))}, etiquette="YouTube ouverture d'envoi")
        return r.headers["Location"], video, plus_tard

    def envoyer_une(self, jeton: str, cle: str, f: dict, pub: dict) -> None:
        def detail(exc):
            return self.masquer(f"{exc} {getattr(exc, 'corps', '')}")[:400]
        v, nom = self.videos.setdefault(cle, {}), f"{self.nom} {cle}"
        try:
            adresse, video, plus_tard = self.ouvrir(jeton, f, pub)
        except Exception as exc:  # noqa: BLE001
            v["essais"] = v.get("essais", 0) + 1
            if v["essais"] >= ESSAIS_MAX:
                v["statut"] = "échec : " + detail(exc)
            log.error("Ouverture %s : %s", nom, detail(exc))
            self.o.alerter(f"yt-ouv-{self.cle}-{cle}", f"{nom} : YouTube refuse l'envoi. {detail(exc)}")
            return
        v.update(statut="en cours", debut=self.o.maintenant().isoformat(), sortie=f["creneau"])
        self.o.etat.sauvegarder()
        try:
            r = requete(self.session, "PUT", adresse, data=video, timeout=600, tentatives=1, etiquette="YouTube envoi",
                        headers={"Authorization": f"Bearer {jeton}", "Content-Type": "video/mp4"}).json()
        except Exception as exc:  # noqa: BLE001  (la vidéo est peut-être arrivée : jamais de nouvel essai seul)
            v["statut"] = "échec : " + detail(exc)
            log.error("Envoi %s : %s", nom, detail(exc))
            self.o.alerter(f"yt-env-{self.cle}-{cle}", f"{nom} : envoi à YouTube interrompu, à vérifier dans YouTube Studio. {detail(exc)}")
            return
        st = r.get("status") or {}
        v.update(id=r["id"], envoye_le=self.o.maintenant().isoformat(), statut=f"{st.get('privacyStatus')} / {st.get('publishAt') or st.get('uploadStatus')}")
        self.o.etat.sauvegarder()
        log.info("Envoi direct %s : %s %s", nom, r["id"], v["statut"])
        if plus_tard and not st.get("publishAt"):
            self.o.alerter(f"yt-prog-{self.cle}-{cle}", f"{nom} : YouTube n'a pas gardé l'heure de publication, la vidéo reste privée.")
        if not self.depot:                                               # Crossover : miniature néon (reposée puis contrôlée par controler_grille)
            try:
                image = self.couverture(cle)
                if image:
                    self.poser(jeton, r["id"], image)
            except Exception as exc:  # noqa: BLE001
                log.warning("Miniature %s : %s", nom, detail(exc))
        quand = "publication " + planning.en_clair(datetime.fromisoformat(f["creneau"]), self.o.conf["cadence"]) if plus_tard else "en ligne"
        self.o.bot.envoyer_message(f"▶️ <b>{echapper(nom)}</b> envoyé à YouTube, {echapper(quand)}\nhttps://youtube.com/shorts/{r['id']}")

    def servir(self, relais: str, place: int) -> tuple[int, bool]:
        """Renvoie (vidéos envoyées, autorisation manquante ?)."""
        self.reprendre_retirees(relais)
        liste = self.a_envoyer()
        if not liste and (self.memo.get("autorise_le") or not self.cle):
            return 0, False
        jeton = self.acces_chaine(relais)
        if not jeton:
            return 0, bool(self.cle)                                     # Crossover est redemandé par les miniatures
        if liste:                                                        # contrôle AVANT CHAQUE envoi (26/12 : 3 vidéos parties sur Crossover)
            ok, vue = self.bonne_chaine(jeton)
            if not ok:
                raise RuntimeError(f"l'autorisation donne la chaîne « {vue} » au lieu de « {self.nom} » : rien n'est envoyé")
            liste = self.ratees_par_buffer(jeton, liste)
        pub = (yaml.safe_load(self.lire("config.yaml"))["publication"] if self.depot else self.o.conf["publication"]) if liste else {}
        for cle, f in liste[:place]:
            self.envoyer_une(jeton, cle, f, pub)
        return len(liste[:place]), False


def cycle(orch) -> None:
    chaines = [ChaineYouTube(orch, r) for r in orch.conf["publication"].get("youtube_chaines") or []]
    if not chaines or not (chaines[0].client_id and chaines[0].client_secret):
        return
    relais, place, manquantes = chaines[0].relais(), ENVOIS_PAR_PASSAGE, []
    if not relais:
        return
    for c in chaines:
        try:                                                             # une chaîne en panne ne bloque pas les autres
            n, manque = c.servir(relais, place)
            place -= n
            if not manque:
                c.suivre(relais)
            if manque:
                manquantes.append(c)
        except Exception as exc:  # noqa: BLE001
            texte = c.masquer(f"{exc} {getattr(exc, 'corps', '')}")[:300]
            log.error("YouTube %s : %s", c.nom, texte)
            orch.alerter(f"yt-chaine-{c.cle}", f"YouTube {c.nom} : {texte}")
        orch.etat.sauvegarder()
    if manquantes:                                                       # identifiant (public) de l'appli Google, pour refaire les liens depuis le PC
        requete(chaines[0].session, "POST", relais + "/youtube/jeton?c=client", json={"refresh": chaines[0].client_id},
                headers=chaines[0].cle_relais(), etiquette="Réceptionniste YouTube")
    t = orch.maintenant()
    dues = [c for c in manquantes if not c.memo.get("demande_le") or t - datetime.fromisoformat(c.memo["demande_le"]) >= REDEMANDER]
    if not dues:
        return
    orch.bot.appel("sendMessage", json_corps={
        "chat_id": orch.bot.chat_id, "parse_mode": "HTML", "disable_web_page_preview": True,
        "text": ("🔐 <b>2 vidéos YouTube par jour</b>\nTouche chaque bouton une fois et choisis la chaîne écrite dessus, puis <b>Autoriser</b>.\n"
                 "Si Google affiche « appli non validée » : <i>Paramètres avancés</i> → <i>Accéder</i> (normal, c'est ton robot à toi)."),
        "reply_markup": {"inline_keyboard": [[{"text": f"🔐 {c.nom}", "url": c.lien_autorisation(relais)}] for c in dues]}})
    for c in dues:
        c.memo["demande_le"] = t.isoformat()
