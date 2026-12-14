"""Scraper du catalogue de formation du Cnam (www.cnam.fr).

Produit deux fichiers JSON :
- ues.json      : toutes les unités d'enseignement (code, intitulé, ECTS, prérequis, compétences…)
- diplomes.json : les diplômes rattachés à ces UE, avec la structure de leur programme
                  (années, parcours alternatifs, UE obligatoires et choix « X ECTS parmi »).

Le site est rendu côté serveur : requests + BeautifulSoup suffisent (pas de navigateur).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import requests
from bs4 import BeautifulSoup, Tag

BASE = "https://www.cnam.fr"
SEARCH_URL = f"{BASE}/search"
UE_PERMALINK = BASE + "/cnam/formation/{code}/0"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) CnamUEScrapper (+https://github.com/lionrayonnant/CnamUEScrapper)"
CODE_UE_STRICT_RE = re.compile(r"\b[A-Z]{3}\d{3}\b")

log = logging.getLogger("cnam")


# --------------------------------------------------------------------------- HTTP

class ErreurReseau(RuntimeError):
    pass


@dataclass
class Client:
    cache_dir: Path | None = Path(".cache")
    delay: float = 1.0
    max_retries: int = 3
    session: requests.Session = field(default_factory=requests.Session)
    _last: float = 0.0
    requetes: int = 0

    def __post_init__(self) -> None:
        self.session.headers["User-Agent"] = USER_AGENT
        if self.cache_dir:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(self, url: str) -> Path | None:
        if not self.cache_dir:
            return None
        return self.cache_dir / (hashlib.sha1(url.encode()).hexdigest() + ".html")

    def get(self, url: str) -> tuple[str, str]:
        """Retourne (url_finale, html). Le cache stocke l'URL finale en première ligne."""
        cache = self._cache_path(url)
        if cache and cache.exists():
            url_finale, _, html = cache.read_text(encoding="utf-8").partition("\n")
            return url_finale, html

        for tentative in range(1, self.max_retries + 1):
            attente = self.delay - (time.monotonic() - self._last)
            if attente > 0:
                time.sleep(attente)
            self._last = time.monotonic()
            try:
                self.requetes += 1
                r = self.session.get(url, timeout=30)
                if r.status_code == 404:
                    return r.url, ""
                r.raise_for_status()
                if cache:
                    cache.write_text(r.url + "\n" + r.text, encoding="utf-8")
                return r.url, r.text
            except requests.RequestException as e:
                log.warning("Échec %s (%d/%d) : %s", url, tentative, self.max_retries, e)
                time.sleep(self.delay * 2 * tentative)
        raise ErreurReseau(f"Impossible de récupérer {url}")


# --------------------------------------------------------------------------- utilitaires

def texte(t: Tag | None) -> str:
    return re.sub(r"\s+", " ", t.get_text(" ", strip=True)).strip() if t else ""


def entier(s: str) -> int | None:
    m = re.search(r"(\d+)", s or "")
    return int(m.group(1)) if m else None


def contenu_section(titre: Tag) -> list[Tag]:
    """Éléments qui suivent un titre jusqu'au prochain titre de niveau égal ou supérieur."""
    niveau = int(titre.name[1])
    elements = []
    for sib in titre.find_next_siblings():
        if sib.name in {"h1", "h2", "h3", "h4"} and int(sib.name[1]) <= niveau:
            break
        elements.append(sib)
    return elements


def section(main: Tag, intitule: str, niveaux=("h3", "h4")) -> list[Tag]:
    for h in main.find_all(niveaux):
        if texte(h).lower() == intitule.lower():
            return contenu_section(h)
    return []


def texte_section(main: Tag, intitule: str) -> str:
    morceaux = []
    for el in section(main, intitule):
        for br in el.find_all("br"):
            br.replace_with("\n")
        t = el.get_text("\n", strip=True) if isinstance(el, Tag) else ""
        if t:
            morceaux.append(t)
    t = "\n".join(morceaux)
    t = re.sub(r"[ \t\xa0]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


def info_libellee(main: Tag, libelle: str) -> str:
    """Valeur d'un couple « Libellé : valeur » (ex. « Département : EPN05 - Informatique »).

    La valeur est cherchée dans le texte qui suit le libellé, en remontant au plus trois ancêtres.
    """
    for node in main.find_all(string=re.compile(re.escape(libelle))):
        parent = node.parent
        for _ in range(4):
            if parent is None:
                break
            valeur = texte(parent).split(libelle, 1)[-1].lstrip(" :").strip()
            if valeur:
                return valeur
            parent = parent.parent
    return ""


def code_cnam(main: Tag) -> tuple[str, str]:
    """Retourne (code, type de formation) depuis le bandeau « Licence · Code Cnam : XXX »."""
    m = re.search(r"Code Cnam\s*:\s*([A-Z0-9]+)", texte(main))
    natures = [texte(li) for li in main.select(".formation-baseline__list li")]
    return (m.group(1) if m else "", ", ".join(n for n in natures if n))


def thematiques(main: Tag) -> list[str]:
    """Étiquettes thématiques affichées au-dessus du titre de la fiche."""
    h1 = main.find("h1")
    if not h1:
        return []
    tags = []
    for c in h1.find_all_previous(class_="cartouche"):
        t = texte(c)
        if t and t not in tags:
            tags.append(t)
    return list(reversed(tags))


def credits_fiche(main: Tag) -> int | None:
    for c in main.select(".formation-infos-complementaires .icon-content__content"):
        t = texte(c)
        if "crédit" in t:
            return entier(t)
    return None


def duree_fiche(main: Tag) -> str:
    for c in main.select(".formation-infos-complementaires .icon-content__content"):
        t = texte(c)
        if t.startswith("Durée"):
            return t.split(":", 1)[-1].strip()
    return ""


# --------------------------------------------------------------------------- prérequis

# Phrases qui citent une UE sans en faire une condition d'accès.
NON_CONTRAIGNANT_RE = re.compile(
    r"peut aider|peuvent aider|conseill|recommand|souhait|utile|facultati|pas de pr[ée]-?requis|aucun pr[ée]-?requis"
    r"|mutualis|poursui|remplac|fait suite|suite logique|compl[ée]ment"
    r"|(?:est|sont) (?:un |une |des |le |la |les )?(?:pr[ée]-?requis|pr[ée]alables?) (?:de|à|aux|pour|des)",
    re.IGNORECASE,
)


def extraire_prerequis(texte: str, code: str) -> list[list[str]]:
    """Groupes de prérequis cités dans le texte : chaque groupe est satisfait par l'une de ses UE.

    Heuristique par phrase : une phrase non contraignante est ignorée ; des codes reliés par « ou »
    forment un seul groupe (alternatives), sinon chaque code est un prérequis distinct.
    """
    groupes: list[list[str]] = []
    for phrase in re.split(r"(?<=[.;!?])\s+|\n+", texte or ""):
        codes = [c for c in dict.fromkeys(CODE_UE_STRICT_RE.findall(phrase)) if c != code]
        if not codes or NON_CONTRAIGNANT_RE.search(phrase):
            continue
        if len(codes) > 1 and re.search(r"\bou\b", phrase, re.IGNORECASE):
            groupes.append(codes)
        else:
            groupes.extend([c] for c in codes)
    # Dédoublonnage en conservant l'ordre.
    vus, resultat = set(), []
    for g in groupes:
        cle = tuple(sorted(g))
        if cle not in vus:
            vus.add(cle)
            resultat.append(g)
    return resultat


# --------------------------------------------------------------------------- liste des UE

def parse_page_recherche(html: str) -> tuple[list[str], int]:
    """Retourne (urls des fiches, nombre total de pages)."""
    soup = BeautifulSoup(html, "html.parser")
    urls = [a["href"] for a in soup.select("a.media__link[href]")]
    m = re.search(r"page \d+ sur ([\d\s \xa0]+)", soup.get_text(" "))
    total = int(re.sub(r"\D", "", m.group(1))) if m else 1
    return list(dict.fromkeys(urls)), total


def lister_formations(client: Client, nature: str | None = "UE", limite: int | None = None) -> list[str]:
    """URLs des fiches du moteur de recherche ; nature=None : toutes les formations (diplômes, certificats, UE…)."""
    urls: list[str] = []
    page, total = 1, 1
    while page <= total:
        params = {"l": "fr", "beanKey": "recherche-accueil-formation", "s": "LABEL_ASC", "page": page}
        if nature:
            params["nature"] = nature
        _, html = client.get(f"{SEARCH_URL}?{urlencode(params)}")
        trouvees, total = parse_page_recherche(html)
        if not trouvees:
            break
        urls.extend(u for u in trouvees if u not in urls)
        log.info("Recherche %s page %d/%d : %d fiches", nature or "toutes formations", page, total, len(urls))
        if limite and len(urls) >= limite:
            return urls[:limite]
        page += 1
    return urls


def lister_ues(client: Client, limite: int | None = None) -> list[str]:
    return lister_formations(client, "UE", limite)


# --------------------------------------------------------------------------- fiche UE

def parse_ue(html: str, url: str) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main")
    if not main or not main.find("h1"):
        return None
    code, nature = code_cnam(main)
    if not code:
        return None
    prerequis = texte_section(main, "Prérequis")
    parcours = []
    for el in section(main, "Parcours"):
        for a in el.find_all("a", href=True):
            parcours.append({"intitule": texte(a), "url": a["href"]})
    competences = [texte(li) for el in section(main, "Compétences") for li in el.find_all("li")]
    if not competences:
        competences = [l for l in texte_section(main, "Compétences").split("\n") if l.strip("-• ")]
    return {
        "code": code,
        "nom": texte(main.find("h1")),
        "nature": nature,
        "ects": credits_fiche(main),
        "duree": duree_fiche(main),
        "departement": info_libellee(main, "Département :"),
        "thematiques": thematiques(main),
        "prerequis": prerequis,
        "prerequisGroupes": extraire_prerequis(prerequis, code),
        "objectifs": texte_section(main, "Objectifs"),
        "competences": [c.lstrip("-• ").strip() for c in competences if c.strip("-• ")],
        "parcours": parcours,
        "url": url,
    }


# --------------------------------------------------------------------------- fiche diplôme

PERIODES = {
    "1er semestre": "S1",
    "2nd semestre": "S2",
    "1er et 2nd semestre": "S1S2",
    "annuel": "annuel",
}


def parse_offres(ue: Tag) -> list[dict]:
    """Ouvertures de l'UE : centre, période (S1, S2, S1S2 = chaque semestre, annuel) et modalités."""
    offres = []
    for li in ue.select("ul.cra > li"):
        centre = texte(li.find("strong"))
        for m in li.select("ul.modalites > li"):
            periode_brute, _, modalites = texte(m).partition(":")
            periode = PERIODES.get(periode_brute.strip().lower())
            if not centre or not periode:
                continue
            offres.append({
                "centre": centre,
                "periode": periode,
                "modalites": [x.strip() for x in modalites.split(",") if x.strip()],
            })
    return offres


def fusionner_offres(*listes: list[dict]) -> list[dict]:
    vues: dict[tuple[str, str], dict] = {}
    for offre in (o for liste in listes for o in liste):
        cle = (offre["centre"], offre["periode"])
        if cle in vues:
            vues[cle]["modalites"] = sorted(set(vues[cle]["modalites"]) | set(offre["modalites"]))
        else:
            vues[cle] = {**offre, "modalites": sorted(set(offre["modalites"]))}
    return sorted(vues.values(), key=lambda o: (o["centre"], o["periode"]))


def _ues_suite(suite: Tag) -> list[dict]:
    ues = []
    for ue in suite.select("div.ue"):
        code = texte(ue.select_one(".code"))
        if not code:
            continue
        ues.append({
            "code": code,
            "nom": texte(ue.select_one(".titre")),
            "ects": entier(texte(ue.select_one(".credits"))),
            "offres": parse_offres(ue),
        })
    return ues


def _parse_suite(suite: Tag) -> dict:
    classes = suite.get("class") or []
    inner = suite.find("div", class_="suite-inner", recursive=False) or suite
    titre = inner.find("h3", recursive=False)
    ects_total = None
    libelle = ""
    if titre:
        eq = titre.find(class_="credits-equivalents")
        if eq:
            ects_total = entier(texte(eq))
            eq.extract()
        libelle = texte(titre)
    ues = _ues_suite(inner)
    if "suite-libelle" in classes:
        type_ = "libelle"
    elif "suite-choix" in classes:
        type_ = "choix"
    elif ects_total and not ues:
        type_ = "choix"  # titre d'un choix composé de sous-groupes (ex. « 3 domaines parmi 5 »)
    else:
        type_ = "obligatoire"
    groupe = {"type": type_, "libelle": libelle, "ues": [u["code"] for u in ues]}
    if ects_total:
        groupe["ects"] = ects_total
    return {"groupe": groupe, "ues": ues}


def _regrouper(groupes: list[dict]) -> list[dict]:
    """Rattache aux choix « titres » (sans UE) les groupes de choix qui les suivent."""
    resultat: list[dict] = []
    parent = None
    for g in groupes:
        if g["type"] == "choix" and not g["ues"]:
            parent = {**g, "sousGroupes": []}
            del parent["ues"]
            resultat.append(parent)
            continue
        if parent is not None and g["type"] == "choix":
            parent["sousGroupes"].append(g)
            continue
        parent = None
        resultat.append(g)
    return resultat


def parse_programme(schema: Tag) -> tuple[list[dict], dict[str, dict]]:
    """Retourne (années, UE rencontrées {code: {nom, ects}})."""
    annees = []
    ues_vues: dict[str, dict] = {}
    blocs = schema.find_all("div", class_=re.compile(r"^bloc-annuel"), recursive=False) or [schema]
    for i, bloc in enumerate(blocs):
        nom = texte(bloc.find(class_="bloc-annuel-libelle")) or (f"Année {i + 1}" if len(blocs) > 1 else "Programme")
        segments = []
        for seg in bloc.find_all("div", class_="segment", recursive=False):
            alternatives = []
            for alt in seg.find_all("div", class_="alternative", recursive=False):
                libelle = ""
                groupes = []
                for suite in alt.find_all("div", class_="suite", recursive=False):
                    p = _parse_suite(suite)
                    for u in p["ues"]:
                        vue = ues_vues.setdefault(u["code"], {"nom": u["nom"], "ects": u["ects"], "offres": []})
                        vue["offres"] = fusionner_offres(vue["offres"], u["offres"])
                    if p["groupe"]["type"] == "libelle":
                        libelle = p["groupe"]["libelle"]
                    else:
                        groupes.append(p["groupe"])
                alternatives.append({"libelle": libelle, "groupes": _regrouper(groupes)})
            if alternatives:
                segments.append({"alternatives": alternatives})
        annees.append({"nom": nom, "segments": segments})
    return annees, ues_vues


def parse_diplome(html: str, url: str) -> tuple[dict | None, dict[str, dict]]:
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("main")
    if not main or not main.find("h1"):
        return None, {}
    code, nature = code_cnam(main)
    if not code:
        return None, {}
    schema = main.find("div", class_="schema")
    annees, ues = parse_programme(schema) if schema else ([], {})
    return {
        "code": code,
        "intitule": texte(main.find("h1")),
        "nature": nature,
        "ects": credits_fiche(main),
        "niveauEntree": info_libellee(main, "Niveau d'entrée :"),
        "niveauSortie": info_libellee(main, "Niveau de sortie :"),
        "thematiques": thematiques(main),
        "modalitesEvaluation": texte_section(main, "Modalités d'évaluation"),
        "annees": annees,
        "url": url,
    }, ues


# --------------------------------------------------------------------------- orchestration

def est_code_ue(code: str) -> bool:
    """Les UE ont un code à 6 caractères (NFA031, UTC505, US331H…), les diplômes 7 ou plus (LG02501A)."""
    return len(code) == 6


def scraper(client: Client, limite_ues: int | None, limite_diplomes: int | None) -> tuple[dict, dict]:
    """Parcourt le catalogue jusqu'à un point fixe.

    1. fiches UE du moteur de recherche (une partie seulement des UE y figure) ;
    2. autres formations du moteur (diplômes, certificats) ;
    3. programmes des diplômes, qui citent de nouvelles UE ;
    4. fiches de ces UE via leur permalien /cnam/formation/CODE/0, qui citent à leur tour des diplômes…
    """
    ues: dict[str, dict] = {}
    diplomes: dict[str, dict] = {}
    ues_programmes: dict[str, dict] = {}  # UE vues dans un programme : {nom, ects, offres}
    diplomes_a_lire: dict[str, None] = {}  # ensemble ordonné d'URL
    urls_lues: set[str] = set()
    permaliens_tentes: set[str] = set()
    echecs: list[str] = []
    total_pages = 0
    echantillon = bool(limite_ues or limite_diplomes)

    def lire(url: str) -> tuple[str, str] | None:
        nonlocal total_pages
        urls_lues.add(url)
        total_pages += 1
        try:
            return client.get(url)
        except ErreurReseau as e:
            log.error("%s : page ignorée", e)
            echecs.append(url)
            return None

    def ajouter_ue(ue: dict) -> None:
        ues[ue["code"]] = ue
        for p in ue["parcours"]:
            if p["url"] not in urls_lues:
                diplomes_a_lire.setdefault(p["url"])

    # 1. UE du moteur de recherche
    urls_ues = lister_ues(client, limite_ues)
    log.info("%d fiches UE à analyser", len(urls_ues))
    for i, url in enumerate(urls_ues, 1):
        page = lire(url)
        if not page:
            continue
        ue = parse_ue(page[1], page[0])
        if ue:
            ajouter_ue(ue)
        else:
            log.warning("Fiche UE illisible : %s", url)
        if i % 50 == 0:
            log.info("UE %d/%d (%d requêtes réseau)", i, len(urls_ues), client.requetes)

    # 2. Autres formations du moteur : diplômes sans UE référencée par la recherche
    if not echantillon:
        for url in lister_formations(client, None):
            if url not in urls_lues:
                diplomes_a_lire.setdefault(url)

    # 3 et 4. Point fixe diplômes ↔ UE
    diplomes_lus = 0
    while True:
        cibles = [u for u in diplomes_a_lire if u not in urls_lues]
        if limite_diplomes:
            cibles = cibles[:max(0, limite_diplomes - diplomes_lus)]
        log.info("%d fiches formation à analyser", len(cibles))
        for i, url in enumerate(cibles, 1):
            diplomes_lus += 1
            page = lire(url)
            if not page:
                continue
            url_finale, html = page
            diplome, ues_programme = parse_diplome(html, url_finale)
            if not diplome:
                log.warning("Fiche formation illisible : %s", url)
                continue
            if not diplome["annees"] and est_code_ue(diplome["code"]):
                # Fiche d'UE trouvée par la recherche générale
                ue = parse_ue(html, url_finale)
                if ue and ue["code"] not in ues:
                    ajouter_ue(ue)
                continue
            diplomes[diplome["code"]] = diplome
            for code, info in ues_programme.items():
                vue = ues_programmes.setdefault(code, {"nom": info["nom"], "ects": info["ects"], "offres": []})
                vue["offres"] = fusionner_offres(vue["offres"], info["offres"])
            if i % 50 == 0:
                log.info("Formation %d/%d", i, len(cibles))

        # UE citées dans un programme sans fiche connue : on tente leur permalien.
        manquantes = [c for c in ues_programmes if c not in ues and c not in permaliens_tentes]
        if echantillon:
            manquantes = []
        log.info("%d UE sans fiche : essai des permaliens", len(manquantes))
        for i, code in enumerate(manquantes, 1):
            permaliens_tentes.add(code)
            page = lire(UE_PERMALINK.format(code=code))
            if page and page[1]:
                ue = parse_ue(page[1], page[0])
                if ue and ue["code"] == code:
                    ajouter_ue(ue)
            if i % 100 == 0:
                log.info("Permalien %d/%d (%d fiches trouvées)", i, len(manquantes), sum(c in ues for c in manquantes[:i]))

        if not any(u not in urls_lues for u in diplomes_a_lire) or (limite_diplomes and diplomes_lus >= limite_diplomes):
            break

    # UE des programmes : offres et ECTS ; celles sans fiche gardent le minimum.
    for code, info in ues_programmes.items():
        if code not in ues:
            ues[code] = {"code": code, "nom": info["nom"], "ects": info["ects"], "incomplet": True,
                         "url": UE_PERMALINK.format(code=code)}
        elif ues[code].get("ects") is None:
            ues[code]["ects"] = info["ects"]
        ues[code]["offres"] = fusionner_offres(ues[code].get("offres", []), info["offres"])

    if echecs:
        log.warning("%d page(s) inaccessible(s) sur %d", len(echecs), total_pages)
    if total_pages and len(echecs) / total_pages > 0.05:
        raise ErreurReseau(f"Trop de pages inaccessibles ({len(echecs)}/{total_pages}) : données non écrites")

    # Diplômes de chaque UE : on ne garde que les codes pour alléger.
    contenu: dict[str, set[str]] = {}
    for code_d, d in diplomes.items():
        for a in d["annees"]:
            for seg in a["segments"]:
                for alt in seg["alternatives"]:
                    for g in alt["groupes"]:
                        for c in [*g.get("ues", []), *(c for s in g.get("sousGroupes", []) for c in s["ues"])]:
                            contenu.setdefault(c, set()).add(code_d)
    for ue in ues.values():
        ue["diplomes"] = sorted(contenu.get(ue["code"], ()))
        ue.pop("parcours", None)
    return ues, diplomes


def ecrire(dossier: Path, ues: dict, diplomes: dict) -> None:
    dossier.mkdir(parents=True, exist_ok=True)
    genere = datetime.now(timezone.utc).isoformat(timespec="seconds")
    trie = lambda d: dict(sorted(d.items()))  # noqa: E731
    (dossier / "ues.json").write_text(
        json.dumps({"generatedAt": genere, "source": BASE, "ues": trie(ues)}, ensure_ascii=False, indent=1), encoding="utf-8")
    (dossier / "diplomes.json").write_text(
        json.dumps({"generatedAt": genere, "source": BASE, "diplomes": trie(diplomes)}, ensure_ascii=False, indent=1), encoding="utf-8")
    # Format historique (code → intitulé) pour compatibilité.
    (dossier / "ue_results.json").write_text(
        json.dumps({c: u["nom"] for c, u in trie(ues).items()}, ensure_ascii=False, indent=4), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=Path("data"), help="dossier de sortie (défaut : data/)")
    ap.add_argument("--cache", type=Path, default=Path(".cache"), help="dossier de cache HTML (défaut : .cache/)")
    ap.add_argument("--no-cache", action="store_true", help="désactiver le cache disque")
    ap.add_argument("--delay", type=float, default=1.0, help="délai minimal entre deux requêtes, en secondes")
    ap.add_argument("--limit-ues", type=int, help="limiter le nombre d'UE (tests)")
    ap.add_argument("--limit-diplomes", type=int, help="limiter le nombre de diplômes (tests)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    client = Client(cache_dir=None if args.no_cache else args.cache, delay=args.delay)
    ues, diplomes = scraper(client, args.limit_ues, args.limit_diplomes)
    ecrire(args.out, ues, diplomes)
    log.info("%d UE et %d diplômes écrits dans %s/ (%d requêtes réseau)", len(ues), len(diplomes), args.out, client.requetes)
    return 0 if ues else 1


if __name__ == "__main__":
    sys.exit(main())
