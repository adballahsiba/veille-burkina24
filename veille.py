#!/usr/bin/env python3
"""
Veille Burkina24
Collecte (RSS + Facebook officiel) -> exclusions -> dédoublonnage -> classement
-> brouillons IA en français (200 mots max, style Burkina24) -> interface web + alertes.

  python veille.py tester              # vérifie chaque source
  python veille.py run [--sans-ia]     # un passage
  python veille.py boucle --minutes 10 # en continu
"""
import argparse, base64, difflib, hashlib, html, json, logging, os, re, sqlite3, time, unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import feedparser, requests, yaml

BASE = Path(__file__).parent
DB_PATH = Path(os.getenv("VEILLE_DB", BASE / "veille.db"))
OUT_DIR = Path(os.getenv("VEILLE_OUT", BASE / "sortie"))
PAGE_PASSWORD = os.getenv("PAGE_PASSWORD")
PAGE_URL = os.getenv("PAGE_URL", "")
TG_TOKEN, TG_CHAT = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
FB_TOKEN = os.getenv("FB_ACCESS_TOKEN")
MODELE = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept": "application/rss+xml, application/xml, text/xml, text/html;q=0.8, */*;q=0.5", "Accept-Language": "fr,en;q=0.8"}
MIN_MOTS, MAX_MOTS = 300, 450

THEMES = ["Politique", "Sécurité", "Diplomatie", "Économie", "Justice", "Santé", "Société",
          "Éducation", "Environnement", "Sport", "Culture", "Science & Tech"]
NIVEAUX = ["urgent", "haute", "moyenne", "faible"]

MOTS_THEMES = {
    "Politique": ["gouvernement", "president", "ministre", "election", "parlement", "assemblee", "decret",
                  "conseil des ministres", "transition", "opposition", "government", "minister", "parliament", "vote"],
    "Sécurité": ["attaque", "attentat", "terroris", "militaire", "armee", "gendarmerie", "police", "securite",
                 "soldat", "djihadiste", "jihadist", "attack", "army", "military", "security", "killed", "guerre", "war", "conflit"],
    "Diplomatie": ["ambassadeur", "diplomat", "sommet", "cooperation", "accord", "traite", "aes", "cedeao", "ecowas",
                   "onu", "union africaine", "summit", "treaty", "sanction", "visite officielle", "relations bilaterales"],
    "Économie": ["economie", "budget", "inflation", "croissance", "banque", "marche", "petrole", "mine", "minier",
                 "economy", "trade", "bank", "gdp", "oil", "investment", "fmi", "imf", "coton", "or noir"],
    "Justice": ["tribunal", "justice", "proces", "condamne", "juge", "court", "trial", "sentenced", "arrest"],
    "Santé": ["sante", "hopital", "epidemie", "paludisme", "vaccin", "ebola", "cholera", "health", "hospital", "outbreak"],
    "Éducation": ["ecole", "universite", "examen", "bepc", "baccalaureat", "enseignant", "eleve", "education", "school", "university"],
    "Environnement": ["climat", "inondation", "secheresse", "pluie", "environnement", "climate", "flood", "drought", "pollution"],
    "Sport": ["football", "match", "etalons", "sport", "olympi", "championnat", "coupe d afrique", "league", "tournament"],
    "Culture": ["festival", "fespaco", "musique", "film", "cinema", "artiste", "culture", "concert", "music"],
    "Science & Tech": ["technologie", "numerique", "intelligence artificielle", "internet", "satellite", "science", "cyber", "artificial intelligence"],
}

log = logging.getLogger("veille")

STYLE_BURKINA24 = f"""Tu es journaliste web à Burkina24 (Burkina Faso). Tu rédiges une brève à partir
d'informations de sources identifiées, pour un journaliste qui validera le texte.

LANGUE : la source peut être en anglais, espagnol, etc. Rédige TOUJOURS en français.

STYLE BURKINA24 : clair, direct, factuel, accessible. Phrases courtes, voix active, ton sobre et neutre.

STRUCTURE (ARTICLE COMPLET) :
- Titre : 8 à 14 mots, informatif, sans point d'exclamation ni clickbait.
- Chapô : 2 phrases (30 à 45 mots) qui donnent l'essentiel : qui, quoi, où, quand, pourquoi.
- Corps : {MIN_MOTS} mots MINIMUM (cible 320 à 400, maximum {MAX_MOTS}), en 6 à 9 paragraphes courts séparés par une ligne vide :
  l'essentiel d'abord, puis les détails, le contexte donné par la source, les réactions, la suite attendue.
- CITATIONS : intègre 1 à 3 citations directes entre guillemets « » UNIQUEMENT si elles figurent mot pour mot dans le texte fourni,
  chacune attribuée (« a déclaré X, ministre de… »). Si la source est dans une autre langue, traduis fidèlement la citation et ajoute (traduction).
  N'invente JAMAIS une citation : s'il n'y en a pas, n'en mets pas.
- Ne rédige pas de ligne « Source » : l'interface l'ajoute.
- Attribue toujours l'information (« selon la Gendarmerie nationale », « d'après Al Jazeera »). Média d'État étranger ou partie à un conflit : attribution claire.
- LONGUEUR HONNÊTE : si le texte fourni est trop pauvre pour atteindre {MIN_MOTS} mots sans rien inventer, rédige plus court, ne comble JAMAIS avec des
  faits imaginés ou du remplissage, et explique-le dans "alerte".

RÈGLES STRICTES :
- N'ajoute AUCUN fait, chiffre, nom, date ou citation absent du texte fourni.
- Reformule entièrement : ne recopie pas de phrases de la source (hors citations courtes entre « »).
- Sujets sensibles (sécurité, armée, bilans de victimes, accusations) : ton neutre, attribution explicite, "verifier": true.

CLASSEMENT :
- "theme" : un seul parmi {json.dumps(THEMES, ensure_ascii=False)}
- "niveau" : "urgent" = événement grave ou majeur, récent, à fort impact immédiat (attaque, coup de force, décès d'un chef d'État,
  catastrophe, alerte sanitaire, décision majeure du gouvernement ou communiqué officiel important concernant le Burkina/AES) ;
  "haute" = importante pour le public burkinabè ou la sous-région (AES, Sahel, CEDEAO, diplomatie, économie majeure) ;
  "moyenne" = utile mais sans urgence ; "faible" = peu pertinent pour l'audience de Burkina24.
- Les infos internationales qui concernent l'Afrique, le Sahel ou l'Afrique de l'Ouest sont au moins « haute ».
- "pertinence" : entier de 1 à 5 (intérêt pour le public burkinabè).

Réponds UNIQUEMENT en JSON : {{"titre": "...", "chapo": "...", "texte": "...", "theme": "...",
"niveau": "...", "pertinence": 3, "alerte": "" ou message court, "verifier": true/false}}"""


# ------------------------------------------------------------------ base
def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("""CREATE TABLE IF NOT EXISTS items(
        id TEXT PRIMARY KEY, source TEXT, categorie TEXT, continent TEXT, titre TEXT, lien TEXT,
        resume TEXT, publie TEXT, collecte TEXT, score REAL, mentions INTEGER DEFAULT 1,
        theme TEXT, niveau TEXT, brouillon TEXT, redige_le TEXT, titre_fr TEXT, resume_fr TEXT, prio INTEGER)""")
    con.execute("CREATE TABLE IF NOT EXISTS logos(url TEXT PRIMARY KEY)")
    con.execute("CREATE TABLE IF NOT EXISTS etat(nom TEXT PRIMARY KEY, categorie TEXT, continent TEXT, statut TEXT, recus INTEGER, message TEXT, maj TEXT)")
    cols = {r["name"] for r in con.execute("PRAGMA table_info(items)")}
    for c in ("continent", "theme", "niveau", "redige_le", "titre_fr", "resume_fr", "prio", "image"):
        if c not in cols:
            con.execute(f"ALTER TABLE items ADD COLUMN {c} TEXT")
    return con


# ------------------------------------------------------------------ outils
def nettoyer(txt):
    txt = re.sub(r"<[^>]+>", " ", txt or "")
    return re.sub(r"\s+", " ", html.unescape(txt)).strip()


def norm(t):
    t = unicodedata.normalize("NFD", (t or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9 ]", " ", t)


def contient(texte_norm, mot):
    m = norm(mot).strip()
    if not m:
        return False
    return re.search(r"\b" + re.escape(m) + (r"\b" if len(m) <= 4 else ""), texte_norm) is not None


def to_iso(struct):
    if struct:
        return datetime(*struct[:6], tzinfo=timezone.utc).isoformat()
    return datetime.now(timezone.utc).isoformat()


def est_exclu(url, exclusions):
    """Domaine exact, sous-domaine, ou suffixe si l'entrée commence par un point."""
    hote = (urlparse(url or "").hostname or "").lower()
    for d in exclusions:
        d = d.lower()
        if d.startswith("."):
            if hote.endswith(d):
                return True
        elif hote == d or hote.endswith("." + d):
            return True
    return False


# ------------------------------------------------------------------ collecte
LOGO_RE = re.compile(r"logo|favicon|sprite|placeholder|avatar|no[-_]?image|blank\.|spacer|pixel\.|/icons?/|icon[-_.]|\.svg|\.ico|"
                     r"default[-_.](image|thumb|og|share|social|img)|(og|share|image)[-_]default|fallback", re.I)
IMG_RE = re.compile(r"<img[^>]+src=[\"']([^\"']+)[\"']", re.I)


def url_image(u, base=""):
    """Adresse d'image propre : absolue et en https (la page du tableau de bord est en https)."""
    from urllib.parse import urljoin
    u = (u or "").strip()
    if not u or u.startswith("data:"):
        return ""
    u = urljoin(base, u) if base else u
    if u.startswith("//"):
        u = "https:" + u
    u = "https://" + u[7:] if u.startswith("http://") else u
    return "" if LOGO_RE.search(u) else u


def image_entree(e, base):
    """Image d'un élément RSS : media:content, media:thumbnail, pièce jointe, ou première <img> du texte."""
    for lst in (e.get("media_content"), e.get("media_thumbnail")):
        for m in lst or []:
            if m.get("url") and m.get("medium") in (None, "image") and "video" not in (m.get("type") or ""):
                return url_image(m["url"], base)
    for l in list(e.get("enclosures", [])) + list(e.get("links", [])):
        if "image" in (l.get("type") or "") and (l.get("href") or l.get("url")):
            return url_image(l.get("href") or l.get("url"), base)
    contenu = " ".join([e.get("summary", "") or ""] + [c.get("value", "") for c in e.get("content", [])])
    m = IMG_RE.search(contenu)
    return url_image(m.group(1), base) if m else ""




def image_ok(con, url):
    """Refuse les images vides, les logos/icônes (d'après le nom du fichier) et celles déjà repérées comme logo d'un site."""
    if not url or url == "-" or LOGO_RE.search(url):
        return False
    return con.execute("SELECT 1 FROM logos WHERE url=?", (url,)).fetchone() is None


def nettoyer_logos(con):
    """Une même image reprise par 3 articles ou plus d'une même source = logo ou image par défaut : on la retire partout."""
    for r in con.execute("SELECT image FROM items WHERE image NOT IN ('', '-') GROUP BY source, image HAVING COUNT(*) >= 3").fetchall():
        con.execute("INSERT OR IGNORE INTO logos(url) VALUES(?)", (r["image"],))
    con.execute("UPDATE items SET image='-' WHERE image IN (SELECT url FROM logos)")
    con.commit()


def metas_image(page):
    """Images candidates d'une page, par ordre de confiance : og:image, twitter:image, puis image JSON-LD."""
    cands = []
    for motif in (r'<meta[^>]+(?:property|name)=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)',
                  r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
                  r'<meta[^>]+(?:property|name)=["\']twitter:image(?::src)?["\'][^>]+content=["\']([^"\']+)',
                  r'"image"\s*:\s*"(https?:[^"]+)"', r'"image"\s*:\s*\[\s*"(https?:[^"]+)"',
                  r'"image"\s*:\s*\{[^}]*?"url"\s*:\s*"(https?:[^"]+)"'):
        cands += re.findall(motif, page, re.I)
    return cands


def nettoyer_images(con):
    """Un logo déjà stocké est remis à zéro (on cherchera une meilleure image), puis on écarte les images répétées sur 3 infos d'une même source."""
    for r in con.execute("SELECT id, image FROM items WHERE image NOT IN ('', '-')").fetchall():
        if LOGO_RE.search(r["image"]):
            con.execute("UPDATE items SET image='' WHERE id=?", (r["id"],))
    con.commit()
    nettoyer_logos(con)


def completer_images(con, maxi=25):
    """Pour les infos importantes sans image : lit la page source et prend l'image principale. '-' = introuvable, ne plus réessayer."""
    nettoyer_images(con)
    debut = time.time()
    for r in con.execute("SELECT id, lien FROM items WHERE image IS NULL OR image='' ORDER BY score DESC LIMIT ?", (maxi,)).fetchall():
        if time.time() - debut > 90:
            break
        img = ""
        try:
            if (r["lien"] or "").startswith("http") and "facebook.com" not in r["lien"]:
                page = requests.get(r["lien"], headers=UA, timeout=8).text[:300000]
                for c in metas_image(page):
                    img = url_image(html.unescape(c), r["lien"])
                    if img and image_ok(con, img):
                        break
                    img = ""
        except Exception:
            pass
        con.execute("UPDATE items SET image=? WHERE id=?", (img or "-", r["id"]))
    con.commit()
    nettoyer_images(con)


def decouvrir_flux(page):
    """Cherche le flux RSS d'un site : balise <link rel="alternate"> de la page d'accueil, puis emplacements usuels."""
    from urllib.parse import urljoin, urlparse
    trouves = []
    try:
        t = requests.get(page, headers=UA, timeout=15).text[:300000]
        for m in re.finditer(r'<link[^>]+type=["\']application/(?:rss|atom)\+xml["\'][^>]*>', t, re.I):
            h = re.search(r'href=["\']([^"\']+)', m.group(0))
            if h:
                trouves.append(urljoin(page, html.unescape(h.group(1))))
    except Exception:
        pass
    base = "{0.scheme}://{0.netloc}".format(urlparse(page))
    trouves += [base + c for c in ("/feed", "/feed/", "/rss", "/rss/", "/rss.xml", "/index.xml", "/xml/syndication.rss", "/spip.php?page=backend")]
    return list(dict.fromkeys(trouves))


def collecter_rss(src):
    candidats = [src["url"]] + (decouvrir_flux(src["url"]) if src.get("decouvrir") else [])
    derniere = None
    for u in candidats:
        try:
            r = requests.get(u, headers=UA, timeout=20)
            r.raise_for_status()
            entrees = feedparser.parse(r.content).entries[:40]
        except Exception as e:
            derniere = e
            continue
        if not entrees:
            continue
        if u != src["url"]:
            log.info("Flux trouvé pour %s : %s", src["nom"], u)
        for e in entrees:
            yield {
                "source": src["nom"], "categorie": src["categorie"], "continent": src.get("continent", ""),
                "poids": src.get("poids", 1), "titre": nettoyer(e.get("title")), "lien": e.get("link", ""),
                "resume": nettoyer(e.get("summary") or e.get("description")), "image": image_entree(e, e.get("link", "")),
                "publie": to_iso(e.get("published_parsed") or e.get("updated_parsed")),
            }
        return
    raise derniere or RuntimeError("aucun flux RSS trouvé (renseignez l'adresse exacte du flux dans sources.yaml)")


def collecter_facebook(src):
    """API Graph officielle (FB_ACCESS_TOKEN requis, voir README)."""
    if not FB_TOKEN:
        log.warning("FB_ACCESS_TOKEN absent : %s ignoré", src["nom"]); return
    if "COMPLÉTER" in str(src.get("page_id", "COMPLÉTER")):
        return
    r = requests.get(f"https://graph.facebook.com/v21.0/{src['page_id']}/posts", timeout=20, params={
        "fields": "message,created_time,permalink_url,full_picture", "limit": 20, "access_token": FB_TOKEN})
    r.raise_for_status()
    for p in r.json().get("data", []):
        msg = nettoyer(p.get("message"))
        if msg:
            yield {"source": src["nom"], "categorie": src["categorie"], "continent": src.get("continent", ""),
                   "poids": src.get("poids", 1), "titre": (msg[:110] + "…") if len(msg) > 110 else msg,
                   "lien": p.get("permalink_url", ""), "resume": msg, "image": url_image(p.get("full_picture", "")),
                   "publie": datetime.fromisoformat(p["created_time"].replace("+0000", "+00:00")).isoformat()}


def collecter_telegram(src):
    """Canal Telegram PUBLIC d'une institution : lit la page de prévisualisation t.me/s/<canal> (gratuit, sans API)."""
    r = requests.get(f"https://t.me/s/{src['canal']}", headers=UA, timeout=20)
    r.raise_for_status()
    for bloc in r.text.split("tgme_widget_message_wrap")[1:][-20:]:
        m, d = re.search(r'js-message_text[^>]*>(.*?)</div>', bloc, re.S), re.search(r'tgme_widget_message_date" href="([^"]+)"><time datetime="([^"]+)"', bloc)
        msg = nettoyer(m.group(1)) if m else ""
        if msg and d:
            yield {"source": src["nom"], "categorie": src["categorie"], "continent": src.get("continent", ""),
                   "poids": src.get("poids", 1), "titre": (msg[:110] + "…") if len(msg) > 110 else msg,
                   "lien": d.group(1), "resume": msg, "image": url_image((re.search(r"background-image:url\('([^']+)'\)", bloc) or [None, ""])[1]), "publie": datetime.fromisoformat(d.group(2)).astimezone(timezone.utc).isoformat()}


COLLECTEURS = {"rss": collecter_rss, "facebook": collecter_facebook, "telegram": collecter_telegram}


# ------------------------------------------------------------------ classement (heuristique)
def deviner_theme(texte):
    t = norm(texte)
    meilleur, n = "Société", 0
    for th, mots in MOTS_THEMES.items():
        c = sum(1 for m in mots if contient(t, m))
        if c > n:
            meilleur, n = th, c
    return meilleur


def est_prioritaire(it, cfg):
    """Info INTERNATIONALE qui touche les sujets que Burkina24 veut mettre en avant (liste `priorite_internationale`)."""
    if it["categorie"] != "international":
        return False
    texte = norm(it["titre"] + " " + it["resume"][:400])
    return any(contient(texte, m) for m in cfg.get("priorite_internationale", []))


def calculer_score(it, cfg):
    texte = norm(it["titre"] + " " + it["resume"])
    s = it["poids"] * 10 + sum(8 for m in cfg["mots_prioritaires"] if contient(texte, m))
    age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(it["publie"])).total_seconds() / 3600
    s += max(0, 24 - age_h)
    if it["categorie"] == "institution":
        s += 10
    if est_prioritaire(it, cfg):
        s += 25
    return round(s, 1)


def deviner_niveau(it, score, cfg):
    titre = norm(it["titre"])
    urgent = any(contient(titre, m) for m in cfg.get("mots_urgents", []))
    local = any(contient(norm(it["titre"] + " " + it["resume"][:300]), m) for m in cfg.get("mots_locaux", []))
    if urgent and (local or it["categorie"] == "institution"):
        return "urgent"
    if urgent or (local and score >= 55) or score >= 80:
        return "haute"
    if est_prioritaire(it, cfg):
        return "haute"
    return "moyenne" if score >= 40 else "faible"


def enregistrer(con, items, cfg):
    p = cfg["parametres"]
    limite = datetime.now(timezone.utc) - timedelta(hours=p["fenetre_heures"])
    recents = [dict(r) for r in con.execute("SELECT id, titre FROM items WHERE publie > ?", (limite.isoformat(),))]
    nouveaux = 0
    for it in sorted(items, key=lambda x: x["publie"]):
        if datetime.fromisoformat(it["publie"]) < limite or not it["titre"]:
            continue
        iid = hashlib.sha1((it["lien"] or it["titre"]).encode()).hexdigest()[:16]
        if con.execute("SELECT 1 FROM items WHERE id=?", (iid,)).fetchone():
            continue
        doublon = next((r for r in recents if difflib.SequenceMatcher(
            None, norm(r["titre"]), norm(it["titre"])).ratio() >= p["seuil_similarite_titres"]), None)
        if doublon:
            con.execute("UPDATE items SET mentions = mentions + 1, score = score + 6 WHERE id=?", (doublon["id"],))
            continue
        score = calculer_score(it, cfg)
        con.execute("""INSERT INTO items(id,source,categorie,continent,titre,lien,resume,publie,collecte,score,theme,niveau,prio,image)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (iid, it["source"], it["categorie"], it["continent"], it["titre"], it["lien"], it["resume"],
                     it["publie"], datetime.now(timezone.utc).isoformat(), score,
                     deviner_theme(it["titre"] + " " + it["resume"]), deviner_niveau(it, score, cfg),
                     1 if est_prioritaire(it, cfg) else 0, (it.get("image", "") if image_ok(con, it.get("image", "")) else "")))
        recents.append({"id": iid, "titre": it["titre"]})
        nouveaux += 1
    con.commit()
    return nouveaux


# ------------------------------------------------------------------ rédaction IA
def limiter_mots(chapo, texte, maxi=MAX_MOTS):
    """Garantit chapô + corps <= maxi mots, en coupant à la fin d'une phrase. Renvoie (chapo, texte, coupe)."""
    budget = maxi - len(chapo.split())
    if len(texte.split()) <= budget:
        return chapo, texte, False
    paragraphes, n = [], 0
    for para in re.split(r"\n\s*\n", texte):
        gardees = []
        for ph in re.split(r"(?<=[.!?…])\s+", para.strip()):
            k = len(ph.split())
            if n + k > budget:
                break
            gardees.append(ph); n += k
        if gardees:
            paragraphes.append(" ".join(gardees))
        if len(gardees) < len(re.split(r"(?<=[.!?…])\s+", para.strip())):
            break
    return chapo, "\n\n".join(paragraphes), True


def appeler_ia(contenu, systeme=None, modele=None):
    """Gemini (gratuit via Google AI Studio) si GEMINI_API_KEY, sinon Claude si ANTHROPIC_API_KEY."""
    cle = os.getenv("GEMINI_API_KEY")
    if cle:
        p = charger_cfg().get("parametres", {})
        modeles = [modele or os.getenv("GEMINI_MODEL") or p.get("modele_ia", "gemini-flash-latest"),
                   os.getenv("GEMINI_MODEL_SECOURS") or p.get("modele_secours", "gemini-flash-lite-latest")]
        corps = {"systemInstruction": {"parts": [{"text": systeme or STYLE_BURKINA24}]},
                 "contents": [{"role": "user", "parts": [{"text": contenu}]}],
                 "generationConfig": {"temperature": 0.3, "maxOutputTokens": 4000, "responseMimeType": "application/json"}}
        for essai in range(4):
            modele = modeles[0] if essai < 2 else modeles[1]     # modèle de secours si le premier est surchargé
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{modele}:generateContent",
                              headers={"x-goog-api-key": cle}, json=corps, timeout=90)
            if r.status_code in (429, 500, 502, 503, 504):       # quota ou serveur surchargé : on patiente
                time.sleep(10 * (essai + 1)); continue
            r.raise_for_status()
            time.sleep(float(os.getenv("IA_PAUSE") or p.get("pause_ia", 7)))        # reste sous la limite de requêtes/minute
            return r.json()["candidates"][0]["content"]["parts"][0]["text"]
        raise RuntimeError("Gemini indisponible ou quota atteint")
    import anthropic
    rep = anthropic.Anthropic().messages.create(model=MODELE, max_tokens=2500, system=systeme or STYLE_BURKINA24,
                                                messages=[{"role": "user", "content": contenu}])
    return rep.content[0].text


def extraire_article(url):
    """Texte complet de la page source (au-delà de l'extrait RSS). Chaîne vide si impossible (site payant, bloqué…)."""
    if not (url or "").startswith("http") or "facebook.com" in url:
        return ""
    try:
        r = requests.get(url, headers=UA, timeout=15)
        r.raise_for_status()
        try:
            import trafilatura
            t = trafilatura.extract(r.text, include_comments=False, include_tables=False) or ""
        except ImportError:
            t = " ".join(nettoyer(p) for p in re.findall(r"<p[^>]*>(.*?)</p>", r.text, re.S))
        return t[:7000]
    except Exception:
        return ""


def generer_brouillon(client, r):
    texte = r["resume"]
    if len(texte) < 1200:
        plein = extraire_article(r["lien"])
        texte = plein if len(plein) > len(texte) else texte
    contenu = (f"SOURCE : {r['source']} ({r['categorie']}, {r['continent']})\nPUBLIÉ : {r['publie']}\n"
               f"TITRE : {r['titre']}\nTEXTE : {texte[:7000]}\nLIEN : {r['lien']}")
    brut = re.sub(r"^```(?:json)?|```$", "", appeler_ia(contenu).strip(), flags=re.M).strip()
    return json.loads(brut)


def normaliser_brouillon(j, r):
    theme = j.get("theme") if j.get("theme") in THEMES else (r["theme"] or "Société")
    niveau = j.get("niveau") if j.get("niveau") in NIVEAUX else (r["niveau"] or "moyenne")
    if r["prio"] and niveau in ("moyenne", "faible"):
        niveau = "haute"
    try:
        pert = max(1, min(5, int(j.get("pertinence", 3))))
    except (TypeError, ValueError):
        pert = 3
    chapo, texte, coupe = limiter_mots((j.get("chapo") or "").strip(), (j.get("texte") or "").strip())
    alerte = (j.get("alerte") or "").strip()
    if coupe:
        alerte = (alerte + f" Texte raccourci pour respecter {MAX_MOTS} mots.").strip()
    nb = len(chapo.split()) + len(texte.split())
    if nb < MIN_MOTS:
        alerte = (alerte + f" {nb} mots seulement : la source ne permet pas d'atteindre {MIN_MOTS} mots sans rien ajouter. À compléter par le journaliste.").strip()
    return {"titre": (j.get("titre") or r["titre"]).strip(), "chapo": chapo, "texte": texte, "theme": theme,
            "niveau": niveau, "pertinence": pert, "verifier": bool(j.get("verifier")), "alerte": alerte,
            "nb_mots": len(chapo.split()) + len(texte.split())}


def notifier_telegram(b):
    if not (TG_TOKEN and TG_CHAT):
        return
    ico = {"urgent": "🔴", "haute": "🟠", "moyenne": "🔵"}.get(b["niveau"], "⚪")
    msg = f"{ico} {b['niveau'].upper()} · {b['theme']}\n{b['titre']}\n\nBrouillon prêt à valider" + (f" : {PAGE_URL}" if PAGE_URL else "")
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      json={"chat_id": TG_CHAT, "text": msg, "disable_web_page_preview": True}, timeout=15)
    except Exception as e:
        log.warning("Telegram : %s", e)


SYSTEME_TRAD = """Tu es traducteur de presse. Tu reçois une liste JSON [{"id","titre","apercu"}] de textes en anglais.
Renvoie la MÊME liste en JSON, mêmes "id", avec "titre" et "apercu" traduits en français clair et sobre : titres informatifs sans
effet d'accroche, aucun ajout ni commentaire, noms propres inchangés. Réponds UNIQUEMENT avec le JSON."""
MOTS_EN = {"the", "of", "and", "to", "in", "is", "for", "on", "with", "as", "at", "by", "from", "says", "after", "over", "has", "will", "that", "this", "are", "new"}
MOTS_FR = {"le", "la", "les", "des", "du", "de", "et", "en", "un", "une", "pour", "sur", "dans", "au", "aux", "est", "que", "qui", "par"}


def est_anglais(texte):
    mots = re.findall(r"[a-zà-ÿ']+", texte.lower())
    en, fr = sum(m in MOTS_EN for m in mots), sum(m in MOTS_FR for m in mots)
    return en >= 2 and en > fr


def traduire(con):
    """Traduit en français les titres/aperçus anglais (par lots de 30, 60 max par passage). Les textes déjà en français sont marqués tels quels."""
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY")):
        return
    anglais = []
    for r in con.execute("SELECT id, titre, resume, score FROM items WHERE titre_fr IS NULL ORDER BY score DESC"):
        if est_anglais(r["titre"] + " " + r["resume"][:200]):
            anglais.append(r)
        else:
            con.execute("UPDATE items SET titre_fr=?, resume_fr=? WHERE id=?", (r["titre"], r["resume"][:400], r["id"]))
    con.commit()
    for i in range(0, min(len(anglais), 60), 30):
        lot = anglais[i:i + 30]
        try:
            entree = json.dumps([{"id": r["id"], "titre": r["titre"], "apercu": r["resume"][:220]} for r in lot], ensure_ascii=False)
            brut = re.sub(r"^```(?:json)?|```$", "", appeler_ia(entree, SYSTEME_TRAD, charger_cfg()["parametres"].get("modele_traduction")).strip(), flags=re.M).strip()
            for t in json.loads(brut):
                con.execute("UPDATE items SET titre_fr=?, resume_fr=? WHERE id=? AND titre_fr IS NULL", (t["titre"], t.get("apercu", ""), t["id"]))
            con.commit()
        except Exception as e:
            log.warning("Traduction échouée : %s", e); break


def rediger(con, cfg):
    if not (os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY")):
        log.warning("Aucune clé IA (GEMINI_API_KEY) : rédaction sautée"); return
    client = None
    p = cfg["parametres"]
    seuil_notif = NIVEAUX.index(p.get("notif_min_niveau", "haute"))
    lignes = con.execute("SELECT * FROM items WHERE brouillon IS NULL AND score >= ? ORDER BY score DESC LIMIT ?",
                         (p["seuil_brouillon"], p["max_brouillons_par_passage"])).fetchall()
    echecs = redigés = 0
    log.info("%d infos en file de rédaction (max %d par passage)", len(lignes), p["max_brouillons_par_passage"])
    for r in lignes:
        try:
            b = normaliser_brouillon(generer_brouillon(client, r), r)
            echecs = 0
        except Exception as e:
            log.warning("Rédaction échouée pour « %s » : %s", r["titre"][:50], e)
            echecs += 1
            if echecs >= 3:
                log.warning("3 échecs de suite : arrêt de la rédaction pour ce passage. Relancez dans quelques minutes.")
                break
            continue
        score = r["score"] + (b["pertinence"] - 3) * 10 + {"urgent": 30, "haute": 15}.get(b["niveau"], 0)
        con.execute("UPDATE items SET brouillon=?, theme=?, niveau=?, score=?, redige_le=? WHERE id=?",
                    (json.dumps(b, ensure_ascii=False), b["theme"], b["niveau"], score,
                     datetime.now(timezone.utc).isoformat(), r["id"]))
        con.commit()
        redigés += 1
        if NIVEAUX.index(b["niveau"]) <= seuil_notif:
            notifier_telegram(b)
    log.info("%d brouillons rédigés pendant ce passage", redigés)


# ------------------------------------------------------------------ export + interface web
def chiffrer_json(obj, mot_de_passe):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv = os.urandom(16), os.urandom(12)
    cle = PBKDF2HMAC(hashes.SHA256(), 32, salt, 200_000).derive(mot_de_passe.encode())
    ct = AESGCM(cle).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode(), None)
    b = lambda x: base64.b64encode(x).decode()
    return {"enc": 1, "salt": b(salt), "iv": b(iv), "ct": b(ct)}


def exporter(con):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    lignes, vus = [], {}
    for r in con.execute("SELECT * FROM items ORDER BY publie DESC"):     # 30 plus récentes PAR source : chaque média est représenté
        vus[r["source"]] = vus.get(r["source"], 0) + 1
        if r["brouillon"] or vus[r["source"]] <= 30:
            lignes.append(r)
    arts = []
    for r in lignes[:900]:
        d = {k: r[k] for k in ("id", "source", "categorie", "continent", "titre", "lien", "publie", "score",
                               "mentions", "theme", "niveau", "redige_le", "titre_fr", "resume_fr", "prio", "image")}
        d["resume"] = r["resume"][:400]
        d["image"] = "" if d["image"] == "-" else (d["image"] or "")
        d["brouillon"] = json.loads(r["brouillon"]) if r["brouillon"] else None
        arts.append(d)
    payload = {"genere": datetime.now(timezone.utc).isoformat(), "themes": THEMES, "articles": arts, "seuil": charger_cfg()["parametres"]["seuil_brouillon"], "proxy": charger_cfg()["parametres"].get("proxy_images", True),
               "sources": [dict(e, affiches=vus.get(e["nom"], 0)) for e in con.execute("SELECT * FROM etat ORDER BY categorie, nom")]}
    donnees = chiffrer_json(payload, PAGE_PASSWORD) if PAGE_PASSWORD else payload
    (OUT_DIR / "donnees.json").write_text(json.dumps(donnees, ensure_ascii=False), encoding="utf-8")
    gabarit = (BASE / "interface.html").read_text(encoding="utf-8")
    inline = json.dumps(donnees, ensure_ascii=False).replace("</", "<\\/")
    (OUT_DIR / "index.html").write_text(gabarit.replace("/*DONNEES*/null", inline), encoding="utf-8")


# ------------------------------------------------------------------ orchestration
def charger_cfg():
    return yaml.safe_load((BASE / "sources.yaml").read_text(encoding="utf-8"))


def noter_etat(con, src, statut, n, msg):
    con.execute("INSERT OR REPLACE INTO etat VALUES(?,?,?,?,?,?,?)", (src["nom"], src["categorie"], src.get("continent", ""),
                statut, n, msg, datetime.now(timezone.utc).isoformat()))
    con.commit()


def passage(sans_ia=False):
    cfg = charger_cfg()
    con = db()
    bloque = lambda u: est_exclu(u, cfg.get("exclusions", []))
    tous = []
    for src in cfg["sources"]:
        if src.get("actif", True) is False:
            continue
        if bloque(src.get("url")):
            log.info("Source exclue : %s", src["nom"]); continue
        if "COMPLÉTER" in str(src.get("page_id", src.get("canal", ""))):
            noter_etat(con, src, "config", 0, "identifiant à renseigner"); continue
        try:
            recus = [i for i in COLLECTEURS[src["type"]](src) if not bloque(i["lien"])]
            tous += recus
            noter_etat(con, src, "ok" if recus else "vide", len(recus), "")
        except Exception as e:
            log.warning("Source %s en échec : %s", src["nom"], e)
            noter_etat(con, src, "erreur", 0, str(e)[:160])
    n = enregistrer(con, tous, cfg)
    con.execute("DELETE FROM items WHERE publie < ?",
                ((datetime.now(timezone.utc) - timedelta(days=cfg["parametres"]["conservation_jours"])).isoformat(),))
    con.commit()
    log.info("%d éléments collectés, %d nouveaux", len(tous), n)
    completer_images(con)
    nettoyer_logos(con)
    log.info("%d infos avec image", con.execute("SELECT COUNT(*) c FROM items WHERE image NOT IN ('', '-')").fetchone()["c"])
    if not sans_ia:
        traduire(con)
        rediger(con, cfg)
    exporter(con)
    log.info("Interface mise à jour : %s", OUT_DIR / "index.html")


def ajouter_manuel(source, lien, texte):
    """Ajoute un post (ex. Facebook d'une institution) copié à la main : classé prioritaire puis rédigé."""
    cfg = charger_cfg(); con = db()
    it = {"source": source, "categorie": "institution", "continent": "Burkina", "poids": 5,
          "titre": (texte[:110] + "…") if len(texte) > 110 else texte,
          "lien": lien or "manuel:" + hashlib.sha1(texte.encode()).hexdigest()[:10],
          "resume": texte, "publie": datetime.now(timezone.utc).isoformat()}
    enregistrer(con, [it], cfg); rediger(con, cfg); exporter(con)


def tester():
    cfg = charger_cfg()
    ok = ko = 0
    for src in cfg["sources"]:
        if src.get("actif", True) is False:
            print(f"INACTIVE {src['nom']}"); continue
        if est_exclu(src.get("url"), cfg.get("exclusions", [])):
            print(f"EXCLUE   {src['nom']}"); continue
        try:
            n = len(list(COLLECTEURS[src["type"]](src)))
            print(f"{'OK      ' if n else 'VIDE    '} {src['nom']:<22} {n} éléments")
            ok += bool(n); ko += not n
        except Exception as e:
            print(f"ERREUR   {src['nom']:<22} {str(e)[:80]}"); ko += 1
    print(f"\n{ok} sources OK, {ko} à corriger dans sources.yaml")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("tester")
    m = sp.add_parser("ajouter"); m.add_argument("--source", required=True); m.add_argument("--lien", default=""); m.add_argument("--texte", required=True)
    a = sp.add_parser("run"); a.add_argument("--sans-ia", action="store_true")
    b = sp.add_parser("boucle"); b.add_argument("--minutes", type=int, default=10); b.add_argument("--sans-ia", action="store_true")
    args = ap.parse_args()
    if args.cmd == "tester":
        tester()
    elif args.cmd == "ajouter":
        ajouter_manuel(args.source, args.lien, args.texte)
    elif args.cmd == "run":
        passage(args.sans_ia)
    else:
        while True:
            passage(args.sans_ia)
            time.sleep(args.minutes * 60)
