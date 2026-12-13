# CnamUEScrapper

Scraper du catalogue de formation du Cnam ([www.cnam.fr](https://www.cnam.fr/formation)). Il récupère toutes les unités d'enseignement (UE) et les diplômes qui les contiennent, avec la structure de leur programme.

Les données sont utilisées par [BetterCnam](https://github.com/lionrayonnant/BetterCnam).

## Données produites (`data/`)

| Fichier | Contenu |
|---|---|
| `ues.json` | `{generatedAt, source, ues: {CODE: {...}}}` : intitulé, ECTS, durée, département, thématiques, prérequis (texte, et `prerequisGroupes` : liste de groupes d'UE, chaque groupe étant satisfait par l'une de ses UE), objectifs, compétences, diplômes contenant l'UE, **ouvertures** (`offres` : centre, période `S1`/`S2`/`S1S2`/`annuel`, modalités), URL |
| `diplomes.json` | `{generatedAt, source, diplomes: {CODE: {...}}}` : intitulé, type, ECTS, niveaux d'entrée/sortie, programme structuré |
| `ue_results.json` | Ancien format `{CODE: intitulé}`, conservé pour compatibilité |

Structure du programme d'un diplôme :

```text
annees[]            ex. L1, L2, L3 (ou « Programme » s'il n'y a pas d'années)
  segments[]        étapes successives
    alternatives[]  une seule alternative à suivre (ex. « Parcours Web et internet ») ; souvent une seule
      libelle
      groupes[]
        type        "obligatoire" (toutes les UE) | "choix" (atteindre `ects` parmi les UE)
        ects        ECTS à valider (pour un choix)
        ues[]       codes d'UE
        sousGroupes[]  pour un choix composé, ex. « 3 domaines parmi 5 »
```

Les ouvertures (`offres`) proviennent des programmes des diplômes : une UE qui n'apparaît dans aucun diplôme n'en a pas.

Le moteur de recherche du Cnam ne liste qu'une partie des UE. Le scraper parcourt donc le catalogue jusqu'à un point fixe :

1. fiches UE de la recherche (`nature=UE`) ;
2. toutes les autres formations de la recherche (diplômes, certificats…) ;
3. programmes des diplômes, qui citent d'autres UE ;
4. fiches de ces UE via leur permalien `/cnam/formation/CODE/0`, dont les parcours mènent à d'autres diplômes, etc.

Les UE citées dans un programme mais sans fiche accessible sont ajoutées avec `"incomplet": true`.

## Utilisation

```bash
pip install -r requirements.txt
python cnam_scraper.py                 # tout le catalogue, ~1 h 15 (1 requête/s)
python cnam_scraper.py --limit-ues 10 --limit-diplomes 3   # échantillon
python cnam_scraper.py --help
```

Le HTML téléchargé est mis en cache dans `.cache/`, ce qui permet de reprendre un scraping interrompu sans tout retélécharger. Utilisez `--no-cache` pour forcer un rafraîchissement.

## Mise à jour automatique

La GitHub Action `.github/workflows/scrape.yml` relance le scraping le 1er de chaque mois. Elle vérifie que les volumes sont cohérents, puis commite `data/` si le catalogue a changé.

## Tests

```bash
pip install pytest
python -m pytest tests
```

Les tests utilisent des pages réelles enregistrées dans `tests/fixtures/`.
