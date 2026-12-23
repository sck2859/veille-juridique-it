"""
Veille Juridique IT — script d'automatisation.

Architecture :
1. On va chercher les derniers articles sur des flux RSS juridiques, classés par catégorie.
2. Pour chaque nouvel article (pas déjà connu), on demande à Gemini de rédiger
   une fiche d'analyse structurée (JSON strict), au format Source/Rubrique/
   Analyse juridique/Impact opérationnel.
3. On stocke ces fiches dans articles.json (base cumulative, jamais écrasée).
4. On régénère index.html à partir de articles.json et de deux modèles,
   modele.html (la page) et modele-fiche.html (une fiche). Pas d'IA sur la
   mise en page -> stable, pas de risque de casser le design.
   Les couleurs sont dans style.css, la recherche dans recherche.js.

Pour recréer index.html après avoir modifié un modèle, sans appeler Gemini :
    python script.py --page

Pour tester les flux sans appeler Gemini ni modifier le site :
    python script.py --verifier-flux
Un flux en erreur est signalé puis ignoré, il ne bloque pas la mise à jour.
"""

import os
import re
import sys
import json
import time
from datetime import datetime, timedelta, timezone
from html import escape
from itertools import groupby
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------
# CONFIGURATION
# --------------------------------------------------------------------------

ARTICLES_FILE = "articles.json"
OUTPUT_FILE = "index.html"
PAGE_TEMPLATE_FILE = "modele.html"
CARD_TEMPLATE_FILE = "modele-fiche.html"
IGNORED_FILE = "ignores.json"   # articles déjà jugés hors sujet, pour ne pas les redemander
MAX_ARTICLES_STORED = 5000      # taille max de l'historique conservé dans articles.json
MAX_ARTICLES_SHOWN = 400        # nb de fiches affichées dans index.html (page rapide)
MAX_NEW_PER_CATEGORY = 3        # max de nouvelles fiches PAR catégorie et par matinée
QUOTA_HOURS = 18                # durée sur laquelle ce maximum est compté (plusieurs passages)
MAX_AGE_DAYS = 365              # on ignore les articles plus anciens
MAX_ENTRIES_PER_FEED = 8        # nb d'entrées récentes regardées par flux
SECONDS_BETWEEN_CALLS = 5       # Gemini gratuit : 15 demandes par minute au maximum
FEED_RETRY_WAIT = 10            # attente avant de relire un flux qui a coupé la connexion
RETRY_WAITS = [30, 60]          # attentes avant de réessayer si Gemini est saturé
MAX_FAILURES_IN_A_ROW = 3       # Gemini en panne : on arrête, le passage suivant reprendra

# Morceaux d'adresse à écarter (appels à projets et événements de la Commission)
EXCLUDED_IN_LINK = ["/funding/", "/events/"]

# Chaque flux a une rubrique par défaut. Gemini peut classer la fiche dans une
# autre rubrique de cette liste (ex. un article de Next sur l'AI Act).
CATEGORIES = {
    "Droit de l'IT & Numérique": [
        "https://next.ink/feed/",
        "https://www.legalis.net/feed/",
        "https://www.dalloz-actualite.fr/taxonomy/term/13539/feed.xml",  # IP/IT
    ],
    "Cybersécurité": [
        "https://www.cert.ssi.gouv.fr/avis/feed/",
        "https://www.cert.ssi.gouv.fr/alerte/feed/",
    ],
    "Droit des contrats": [
        "https://www.village-justice.com/articles/spip.php?page=backend",
    ],
    "AI Act & Intelligence artificielle": [
        "https://artificialintelligenceact.eu/feed/",
        "https://digital-strategy.ec.europa.eu/fr/taxonomy/term/119/feed",
    ],
    "Droit des Affaires & Sociétés (SA)": [
        "https://www.dalloz-actualite.fr/taxonomy/term/329/feed.xml",  # Affaires
        "https://larevue.squirepattonboggs.com/feed/",
    ],
    "Fiscalité & Facturation Électronique": [
        "https://bofip.impots.gouv.fr/bofip/ext/rss/actus-rss.xml?maxR=10&maxJ=14",
    ],
    "Droit Européen & Compliance (RGPD / AI Act)": [
        "https://www.cnil.fr/fr/rss.xml",
        "https://www.edpb.europa.eu/feed/news_en",
    ],
    "Propriété Intellectuelle (industrielle & intellectuelle)": [
        "https://www.inpi.fr/rss.xml",
    ],
}

# Onglets du site, dans l'ordre d'affichage. Une fiche va dans l'onglet de sa
# rubrique, et aussi dans ceux dont un des "mots" figure dans son titre.
# "sauf" : rubriques pour lesquelles on ne regarde pas les mots (les avis du
# CERT-FR ont presque tous "impacts contractuels" dans leur titre).
ONGLETS = [
    {"id": "numerique", "nom": "Numérique et IT", "rubrique": "Droit de l'IT & Numérique"},
    {"id": "cybersecurite", "nom": "Cybersécurité", "rubrique": "Cybersécurité",
     "mots": r"cyber|NIS ?2|faille|vulnérabilité|incidents? de sécurité"},
    {"id": "contrats", "nom": "Contrats", "rubrique": "Droit des contrats",
     "mots": r"contrat|contractuel|clause", "sauf": ["Cybersécurité"]},
    {"id": "ai-act", "nom": "AI Act et IA", "rubrique": "AI Act & Intelligence artificielle",
     "mots": r"\bIA\b|AI Act|intelligence artificielle"},
    {"id": "affaires", "nom": "Affaires", "rubrique": "Droit des Affaires & Sociétés (SA)",
     "mots": r"antitrust|droit de la concurrence"},
    {"id": "rgpd", "nom": "RGPD et Europe", "rubrique": "Droit Européen & Compliance (RGPD / AI Act)",
     "mots": r"RGPD|CNIL|données personnelles"},
    {"id": "fiscalite", "nom": "Fiscalité", "rubrique": "Fiscalité & Facturation Électronique",
     "mots": r"facturation électronique"},
    {"id": "propriete-intellectuelle", "nom": "Propriété intellectuelle",
     "rubrique": "Propriété Intellectuelle (industrielle & intellectuelle)",
     "mots": r"propriété intellectuelle|copyright|droits? d'auteur|brevet"},
]

PROMPT_TEMPLATE = """Tu es juriste spécialisé en droit des affaires, IP/IT, rattaché à une
direction IT Contract Management dans un groupe industriel (fabricant de câbles,
côté en bourse). Ton lectorat : des gestionnaires de contrats IT (SaaS, Cloud, TMA,
consulting), pas des juristes généralistes.

Voici un article d'actualité juridique brut :
Titre original : {titre}
Source : {source}
Résumé/contenu : {contenu}
Catégorie par défaut : {categorie}

Rédige une fiche d'analyse au format STRICT JSON suivant (rien d'autre que le JSON,
pas de balises markdown) :

{{
  "categorie": "la rubrique la plus adaptée, recopiée à l'identique parmi : {rubriques}",
  "titre": "titre reformulé, clair et professionnel (max 15 mots)",
  "analyse": "3-4 phrases d'analyse juridique factuelle et précise, avec référence
              aux articles de loi/règlement pertinents si identifiables",
  "impact": "2-3 phrases : impact concret pour un gestionnaire de contrats IT
             (clause à ajouter/modifier, point de vigilance dans une négociation
             fournisseur, risque contractuel à anticiper)"
}}

RÈGLES IMPÉRATIVES :
- Ne cite que des textes, juridictions et dates présents dans le contenu fourni ou
  que tu connais avec certitude. N'invente aucune juridiction, aucun numéro d'article.
- Le Règlement (UE) 2024/1689 (AI Act) est DÉJÀ en vigueur : ne l'écris jamais "à venir".
- Rédige toujours en français, même si l'article est en anglais.
- Reste fidèle au contenu : ne présente pas comme juridique un article qui ne l'est pas.

Réponds exactement {{"skip": true}} si l'article correspond à l'un de ces cas :
- simple actualité produit/gadget/high-tech sans enjeu juridique ou contractuel réel ;
- fait divers, affaire pénale ou sujet sans lien avec les contrats IT, la cybersécurité,
  le droit des affaires/sociétés, la fiscalité/facturation électronique, le droit
  européen (RGPD, AI Act, NIS2, Data Act) ou la propriété intellectuelle ;
- article dont tu ne peux tirer aucun point de vigilance contractuel concret.
Mieux vaut ignorer un article que forcer un lien avec les contrats IT.
"""

# --------------------------------------------------------------------------
# ÉTAPE 1 — Charger l'historique existant
# --------------------------------------------------------------------------

def load_articles():
    if os.path.exists(ARTICLES_FILE):
        with open(ARTICLES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def load_ignored():
    """Articles déjà écartés par Gemini : {lien: date du refus}."""
    if os.path.exists(IGNORED_FILE):
        with open(IGNORED_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_ignored(ignored):
    # plus vieux que MAX_AGE_DAYS : l'article ne sera de toute façon plus proposé
    limit = (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS + 30)).strftime("%Y-%m-%d")
    ignored = {link: day for link, day in ignored.items() if day >= limit}
    with open(IGNORED_FILE, "w", encoding="utf-8") as f:
        json.dump(ignored, f, ensure_ascii=False, indent=2)


def save_articles(articles):
    with open(ARTICLES_FILE, "w", encoding="utf-8") as f:
        json.dump(articles, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# ÉTAPE 2 — Collecter les nouveaux articles depuis les flux RSS
# --------------------------------------------------------------------------

def entry_date(entry):
    """Date de publication réelle de l'article (sinon date du jour)."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime(*parsed[:6]).strftime("%Y-%m-%d")
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def clean_link(link):
    """Retire les paramètres de suivi (utm_...) pour reconnaître un article déjà vu."""
    parts = urlsplit(link)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.startswith("utm_")]
    return urlunsplit(parts._replace(query=urlencode(query)))


def alternate(lists):
    """Prend un article de chaque source à tour de rôle : aucune n'écrase les autres."""
    result = []
    for i in range(max((len(l) for l in lists), default=0)):
        result.extend(l[i] for l in lists if i < len(l))
    return result


def read_feed(url):
    """Lit un flux, avec un second essai si le site coupe la connexion."""
    import feedparser

    try:
        return feedparser.parse(url)
    except Exception as e:
        print(f"   Connexion coupée ({e}), nouvel essai dans {FEED_RETRY_WAIT} s : {url}")
        time.sleep(FEED_RETRY_WAIT)
        return feedparser.parse(url)


def collect_new_entries(known_links):
    """Parcourt tous les flux et retourne, par catégorie, les entrées pas encore connues."""
    oldest = (datetime.now(timezone.utc) - timedelta(days=MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    known_links = set(known_links)
    by_category = {}
    for categorie, urls in CATEGORIES.items():
        by_source = []
        for url in urls:
            found = []
            try:
                feed = read_feed(url)
                if feed.bozo and not feed.entries:
                    print(f"⚠️  Flux inaccessible ou invalide, ignoré : {url}")
                    continue
                print(f"✅ Flux OK ({len(feed.entries)} entrées) : {url}")
                for entry in feed.entries[:MAX_ENTRIES_PER_FEED]:
                    link = clean_link(entry.get("link", ""))
                    if not link or link in known_links:
                        continue
                    if any(part in link for part in EXCLUDED_IN_LINK):
                        continue
                    if entry_date(entry) < oldest:
                        continue
                    known_links.add(link)  # un même article peut être dans deux flux
                    contenu = entry.get("summary", "") or entry.get("description", "")
                    found.append({
                        "categorie": categorie,
                        "titre": entry.get("title", "Sans titre"),
                        "source": feed.feed.get("title", url),
                        "link": link,
                        "date": entry_date(entry),
                        "contenu": contenu[:1500],  # on tronque, pas besoin de plus
                    })
            except Exception as e:
                print(f"⚠️  Erreur sur le flux {url} : {e}")
                continue
            found.sort(key=lambda e: e["date"], reverse=True)
            by_source.append(found)
        by_category[categorie] = alternate(by_source)
        print(f"   {categorie} : {len(by_category[categorie])} nouvelle(s) entrée(s) détectée(s)")
    return by_category


# --------------------------------------------------------------------------
# ÉTAPE 3 — Générer la fiche d'analyse via Gemini pour chaque nouvel article
# --------------------------------------------------------------------------

class GeminiIndisponible(Exception):
    """Gemini n'a pas répondu, même après plusieurs essais."""


def ask_gemini(client, prompt):
    """Interroge Gemini, en patientant s'il est saturé (erreurs 429 et 503)."""
    from google.genai import errors, types

    for wait in RETRY_WAITS + [None]:
        time.sleep(SECONDS_BETWEEN_CALLS)
        try:
            response = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                ),
            )
            return json.loads(response.text)
        except errors.APIError as e:
            if e.code not in (429, 503):
                raise
            if wait is None:
                raise GeminiIndisponible(e) from e
            print(f"   Gemini saturé (erreur {e.code}), nouvel essai dans {wait} s")
            time.sleep(wait)


def generate_fiche(client, entry):
    """Retourne la fiche, ou None si Gemini juge l'article hors sujet."""
    prompt = PROMPT_TEMPLATE.format(
        titre=entry["titre"],
        source=entry["source"],
        contenu=entry["contenu"] or "(pas de résumé disponible, base-toi sur le titre)",
        categorie=entry["categorie"],
        rubriques=" ; ".join(CATEGORIES),
    )
    data = ask_gemini(client, prompt)
    if data.get("skip"):
        return None
    categorie = data.get("categorie")
    return {
        "categorie": categorie if categorie in CATEGORIES else entry["categorie"],
        "source": entry["source"],
        "link": entry["link"],
        "titre": data["titre"],
        "analyse": data["analyse"],
        "impact": data["impact"],
        "date": entry["date"],
        # pour compter le maximum par matinée, malgré plusieurs passages
        "ajout": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flux": entry["categorie"],
    }


# --------------------------------------------------------------------------
# ÉTAPE 4 — Régénérer index.html à partir de articles.json (pas d'IA ici)
# --------------------------------------------------------------------------

JOURS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
        "septembre", "octobre", "novembre", "décembre"]


def read_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def fill(template, values):
    """Remplace chaque {{mot}} du modèle par sa valeur."""
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m.group(1)], template)


def french_date(date):
    """2026-12-21 -> Lundi 21 décembre 2026"""
    d = datetime.strptime(date, "%Y-%m-%d")
    day = "1er" if d.day == 1 else d.day
    return f"{JOURS[d.weekday()]} {day} {MOIS[d.month - 1]} {d.year}"


def tabs_of(article):
    """Identifiants des onglets dans lesquels ranger la fiche."""
    tabs = []
    for tab in ONGLETS:
        by_words = (
            "mots" in tab
            and article["categorie"] not in tab.get("sauf", [])
            and re.search(tab["mots"], article["titre"], re.IGNORECASE)
        )
        if article["categorie"] == tab["rubrique"] or by_words:
            tabs.append(tab["id"])
    return tabs


def render_card(template, article):
    # les textes viennent de sites extérieurs et de l'IA : on neutralise tout code HTML
    values = {key: escape(str(value)) for key, value in article.items()}
    if not article["link"].startswith(("https://", "http://")):
        values["link"] = "#"
    values["onglets"] = " ".join(tabs_of(article))
    return fill(template, values)


def render_html(articles):
    shown = sorted(articles, key=lambda a: a["date"], reverse=True)[:MAX_ARTICLES_SHOWN]

    counts = {tab["id"]: 0 for tab in ONGLETS}
    for article in shown:
        for tab_id in tabs_of(article):
            counts[tab_id] += 1
    tabs = [("tout", "Tout", len(shown))]
    tabs += [(tab["id"], tab["nom"], counts[tab["id"]]) for tab in ONGLETS]
    tab_buttons = "\n    ".join(
        f'<button type="button" data-onglet="{tab_id}" aria-pressed="{str(tab_id == "tout").lower()}">'
        f'{escape(name)} <span>{count}</span></button>'
        for tab_id, name, count in tabs
    )

    card_template = read_file(CARD_TEMPLATE_FILE)
    days = ""
    for date, items in groupby(shown, key=lambda a: a["date"]):
        cards = "".join(render_card(card_template, item) for item in items)
        days += f'<section class="jour">\n<h2>{french_date(date)}</h2>\n<div>\n{cards}</div>\n</section>\n'

    sources = sorted({a["source"] for a in shown}, key=str.lower)
    now = datetime.now(ZoneInfo("Europe/Paris"))
    html = fill(read_file(PAGE_TEMPLATE_FILE), {
        "mise_a_jour": now.strftime("%d/%m/%Y à %H:%M"),
        "total": str(len(shown)),
        "onglets": tab_buttons,
        "sources": "\n        ".join(
            f'<option value="{escape(s)}">{escape(s)}</option>' for s in sources),
        "fiches": days,
    })
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(html)


# --------------------------------------------------------------------------
# MAIN
# --------------------------------------------------------------------------

def verifier_flux():
    """Affiche l'état de chaque flux. Retourne le nombre de flux en erreur."""
    broken = 0
    for categorie, urls in CATEGORIES.items():
        print(categorie)
        for url in urls:
            try:
                feed = read_feed(url)
            except Exception as e:
                broken += 1
                print(f"  ⚠️  En erreur ({e}) : {url}")
                continue
            if feed.entries:
                latest = max(entry_date(e) for e in feed.entries)
                print(f"  ✅ {len(feed.entries)} entrées, la plus récente du {latest} : {url}")
            else:
                broken += 1
                reason = feed.get("status") or feed.get("bozo_exception") or "aucune entrée"
                print(f"  ⚠️  En erreur ({reason}) : {url}")
    return broken


def main():
    from google import genai

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY n'est pas configurée dans les Secrets GitHub.")

    client = genai.Client(api_key=api_key)

    articles = load_articles()
    ignored = load_ignored()
    known_links = {clean_link(a["link"]) for a in articles} | set(ignored)

    print("Recherche de nouveaux articles sur les flux RSS...")
    by_category = collect_new_entries(known_links)

    since = (datetime.now(timezone.utc) - timedelta(hours=QUOTA_HOURS)).isoformat(timespec="seconds")
    added = 0
    failures = 0  # échecs de Gemini à la suite
    for categorie, entries in by_category.items():
        kept = sum(1 for a in articles if a.get("flux") == categorie and a.get("ajout", "") >= since)
        for entry in entries:
            if kept >= MAX_NEW_PER_CATEGORY or failures >= MAX_FAILURES_IN_A_ROW:
                break
            try:
                fiche = generate_fiche(client, entry)
            except GeminiIndisponible as e:
                failures += 1
                print(f"⚠️  Gemini indisponible pour '{entry['titre']}' : {str(e)[:200]}")
                continue
            except Exception as e:
                print(f"⚠️  Erreur de génération pour '{entry['titre']}' : {e}")
                continue
            failures = 0
            if fiche:
                articles.append(fiche)
                added += 1
                kept += 1
            else:
                ignored[entry["link"]] = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        print(f"   {categorie} : {kept} fiche(s) sur les {QUOTA_HOURS} dernières heures")
    if failures >= MAX_FAILURES_IN_A_ROW:
        print("⚠️  Gemini ne répond plus : les articles restants seront repris au prochain passage.")

    print(f"{added} fiche(s) générée(s) et ajoutée(s).")

    # on garde les plus récents pour éviter que le fichier grossisse indéfiniment
    articles = sorted(articles, key=lambda a: a["date"], reverse=True)[:MAX_ARTICLES_STORED]

    save_articles(articles)
    save_ignored(ignored)
    render_html(articles)
    print("index.html régénéré avec succès.")


if __name__ == "__main__":
    if "--verifier-flux" in sys.argv:
        sys.exit(1 if verifier_flux() else 0)
    if "--page" in sys.argv:
        render_html(load_articles())
        sys.exit()
    main()
