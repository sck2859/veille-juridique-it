"""
Veille Juridique IT — script d'automatisation.

Architecture :
1. On va chercher les derniers articles sur des flux RSS juridiques, classés par catégorie.
2. Pour chaque nouvel article (pas déjà connu), on demande à Gemini de rédiger
   une fiche d'analyse structurée (JSON strict), au format Source/Rubrique/
   Analyse juridique/Impact opérationnel.
3. On stocke ces fiches dans articles.json (base cumulative, jamais écrasée).
4. On régénère index.html à partir de articles.json avec du code Python
   classique (pas d'IA sur la mise en page -> stable, pas de risque de
   casser le design).

Pour tester les flux sans appeler Gemini ni modifier le site :
    python script.py --verifier-flux
Un flux en erreur est signalé puis ignoré, il ne bloque pas la mise à jour.
"""

import os
import sys
import json
import time
import feedparser
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# --------------------------------------------------------------------------
# CONFIGURATION
# --------------------------------------------------------------------------

ARTICLES_FILE = "articles.json"
OUTPUT_FILE = "index.html"
IGNORED_FILE = "ignores.json"   # articles déjà jugés hors sujet, pour ne pas les redemander
MAX_ARTICLES_STORED = 5000      # taille max de l'historique conservé dans articles.json
MAX_ARTICLES_SHOWN = 400        # nb de fiches affichées dans index.html (page rapide)
MAX_NEW_PER_CATEGORY = 3        # max de nouvelles fiches PAR catégorie et par jour
QUOTA_RESET_HOUR = 19           # heure UTC où ce maximum repart à zéro, avant les passages de nuit
MAX_AGE_DAYS = 365              # on ignore les articles plus anciens
MAX_ENTRIES_PER_FEED = 8        # nb d'entrées récentes regardées par flux
SECONDS_BETWEEN_CALLS = 5       # Gemini gratuit : 15 demandes par minute au maximum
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
- AI Act : ne confonds pas les pratiques interdites (article 5) et les systèmes à haut
  risque (article 6), qui sont autorisés sous conditions.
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
                feed = feedparser.parse(url)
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
        # pour compter le maximum par jour, malgré plusieurs passages
        "ajout": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flux": entry["categorie"],
    }


# --------------------------------------------------------------------------
# ÉTAPE 4 — Régénérer index.html à partir de articles.json (pas d'IA ici)
# --------------------------------------------------------------------------

CARD_TEMPLATE = """
<div style="background: white; border-left: 5px solid #c5a059; padding: 1.5rem; border-radius: 0 8px 8px 0; box-shadow: 0 4px 6px rgba(0,0,0,0.05); margin-bottom: 1.5rem;">
    <div style="font-size: 0.8rem; color: #718096; margin-bottom: 0.5rem; display: flex; justify-content: space-between;">
        <span>Source : {source}</span>
        <span>{date}</span>
    </div>
    <h3 style="margin: 0 0 0.5rem 0; color: #1a2a3a; font-size: 1.25rem;">{titre}</h3>
    <p style="margin: 0; color: #2d3748;"><b>Analyse juridique :</b> {analyse}</p>
    <div style="background: #f7fafc; border: 1px solid #e2e8f0; padding: 1rem; border-radius: 6px; margin-top: 1rem;">
        <h4 style="margin: 0 0 0.5rem 0; color: #c5a059; font-size: 0.85rem; text-transform: uppercase; letter-spacing: 0.05em;">💼 Impact opérationnel & Pratique Contractuelle</h4>
        <p style="margin: 0; font-size: 0.9rem; color: #4a5568;">{impact}</p>
    </div>
    <p style="margin: 0.8rem 0 0 0; font-size: 0.75rem; color: #a0aec0;">Fiche rédigée par IA à partir du résumé de l'article : à vérifier avec la source avant tout usage.</p>
    <a href="{link}" target="_blank" style="font-size: 0.8rem; color: #c5a059;">Source originale →</a>
</div>
"""

PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<title>Veille Juridique IT, Contrats & IA Act</title>
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<style>
  body {{ font-family: 'Segoe UI', system-ui, sans-serif; margin: 0; background: #f4f6f8; color: #1a2a3a; }}
  header {{ background: #0d1b2a; color: white; padding: 2.5rem 3rem; border-bottom: 4px solid #c5a059; }}
  header .badge {{ background: #1e2d3f; color: #c5a059; padding: 0.3rem 0.8rem; border-radius: 20px; font-size: 0.75rem; font-weight: 600; letter-spacing: 0.05em; }}
  header h1 {{ margin: 0.8rem 0 0.3rem 0; font-size: 2.2rem; }}
  header p {{ color: #a0aec0; margin: 0; }}
  .layout {{ display: flex; max-width: 1400px; margin: 2rem auto; gap: 2rem; padding: 0 2rem; }}
  .sidebar {{ width: 280px; flex-shrink: 0; }}
  .sidebar h2 {{ font-size: 0.9rem; letter-spacing: 0.05em; border-bottom: 2px solid #c5a059; padding-bottom: 0.5rem; }}
  .sidebar a {{ display: block; color: #2d3748; text-decoration: none; padding: 0.4rem 0; font-size: 0.9rem; }}
  .sidebar a:hover {{ color: #c5a059; }}
  main {{ flex: 1; }}
  .category-block {{ margin-bottom: 3rem; }}
  .category-block h2 {{ font-size: 1.4rem; border-bottom: 1px solid #e2e8f0; padding-bottom: 0.8rem; }}
  .last-update {{ color: #718096; font-size: 0.8rem; text-align: right; max-width: 1400px; margin: 0 auto; padding: 0 2rem; }}
</style>
</head>
<body>
<header>
  <span class="badge">DIRECTION JURIDIQUE &amp; CONTRATS IT</span>
  <h1>Veille Juridique IT, Contrats &amp; IA Act</h1>
  <p>Suivi réglementaire, gouvernance de l'IA et sécurisation des contrats informatiques</p>
</header>
<p class="last-update">Dernière mise à jour automatique : {last_update}</p>
<div class="layout">
  <div class="sidebar">
    <h2>PILIERS RÉGLEMENTAIRES IT</h2>
    {sidebar_links}
  </div>
  <main>
    {category_blocks}
  </main>
</div>
</body>
</html>
"""


def render_html(articles):
    articles_sorted = sorted(articles, key=lambda a: a["date"], reverse=True)[:MAX_ARTICLES_SHOWN]
    by_category = {}
    for a in articles_sorted:
        by_category.setdefault(a["categorie"], []).append(a)

    sidebar_links = "\n".join(
        f'<a href="#{cat.replace(" ", "-")}">{cat} ({len(items)})</a>'
        for cat, items in by_category.items()
    )

    category_blocks = ""
    for cat, items in by_category.items():
        cards = "\n".join(CARD_TEMPLATE.format(**item) for item in items)
        category_blocks += f'<div class="category-block" id="{cat.replace(" ", "-")}"><h2>{cat}</h2>{cards}</div>\n'

    html = PAGE_TEMPLATE.format(
        last_update=datetime.now(timezone.utc).strftime("%d/%m/%Y %H:%M UTC"),
        sidebar_links=sidebar_links,
        category_blocks=category_blocks,
    )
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
            feed = feedparser.parse(url)
            if feed.entries:
                latest = max(entry_date(e) for e in feed.entries)
                print(f"  ✅ {len(feed.entries)} entrées, la plus récente du {latest} : {url}")
            else:
                broken += 1
                reason = feed.get("status") or feed.get("bozo_exception") or "aucune entrée"
                print(f"  ⚠️  En erreur ({reason}) : {url}")
    return broken


def quota_start(now):
    """Dernière remise à zéro du maximum de fiches : les passages de nuit sont servis d'abord."""
    start = now.replace(hour=QUOTA_RESET_HOUR, minute=0, second=0, microsecond=0)
    return start if start <= now else start - timedelta(days=1)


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

    since = quota_start(datetime.now(timezone.utc)).isoformat(timespec="seconds")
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
        print(f"   {categorie} : {kept} fiche(s) depuis {since[11:16]} UTC")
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
    main()
