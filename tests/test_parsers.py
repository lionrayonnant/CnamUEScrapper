import gzip
from pathlib import Path

import cnam_scraper as c

FIX = Path(__file__).parent / "fixtures"


def lire(nom: str) -> str:
    return gzip.decompress((FIX / f"{nom}.html.gz").read_bytes()).decode("utf-8")


def test_page_recherche():
    urls, total = c.parse_page_recherche(lire("recherche_ue_p1"))
    assert len(urls) == 10
    assert total == 115
    assert all(u.startswith("https://www.cnam.fr/formation/") for u in urls)


def test_fiche_ue():
    ue = c.parse_ue(lire("ue_nfa031"), "https://exemple")
    assert ue["code"] == "NFA031"
    assert ue["nom"] == "Programmation avec Java : notions de base"
    assert ue["ects"] == 6
    assert ue["nature"] == "Cours + travaux pratiques"
    assert ue["departement"].startswith("EPN05")
    assert ue["objectifs"]
    assert ue["competences"]
    assert any("Licence Informatique" in p["intitule"] for p in ue["parcours"])


def test_fiche_ue_sans_competences():
    ue = c.parse_ue(lire("ue_nfe004"), "u")
    assert ue["code"] == "NFE004"
    assert ue["thematiques"] == ["Langage SQL", "Logiciel Access"]
    assert ue["competences"] == []


def test_diplome_licence_structure():
    d, ues = c.parse_diplome(lire("diplome_licence_info"), "u")
    assert d["code"] == "LG02501A"
    assert d["nature"] == "Licence"
    assert d["ects"] == 180
    assert d["niveauEntree"] == "Niveau 4 (Bac)"
    assert [a["nom"] for a in d["annees"]] == ["L1", "L2", "L3"]
    assert "NFA031" in d["annees"][0]["segments"][0]["alternatives"][0]["groupes"][0]["ues"]
    assert ues["NFA031"]["ects"] == 6

    # L2 : choix d'un parcours parmi 3
    parcours = d["annees"][1]["segments"][1]["alternatives"]
    assert [p["libelle"] for p in parcours] == [
        "Parcours Systèmes d'information",
        "Parcours Programmation applications mobiles",
        "Parcours Web et internet",
    ]
    # L2 : UE au choix (4 ECTS)
    choix = d["annees"][1]["segments"][2]["alternatives"][0]["groupes"][0]
    assert choix["type"] == "choix" and choix["ects"] == 4 and len(choix["ues"]) == 8

    # L3 : « 3 domaines parmi 5 » regroupés en sous-groupes
    groupes = d["annees"][2]["segments"][0]["alternatives"][0]["groupes"]
    compose = groupes[1]
    assert compose["type"] == "choix" and compose["ects"] == 18
    assert len(compose["sousGroupes"]) == 5
    assert all(g["ects"] == 6 for g in compose["sousGroupes"])
    assert groupes[2] == {"type": "obligatoire", "libelle": "", "ues": ["GDN100", "ANG320"]}


def test_diplome_sans_annees():
    d, ues = c.parse_diplome(lire("diplome_rncp_comptable"), "u")
    assert d["code"] == "CRN0400A"
    assert d["nature"] == "Titre RNCP"
    assert len(d["annees"]) == 1
    assert "CFA115" in ues


def test_page_vide():
    assert c.parse_ue("<html><body>Expired</body></html>", "u") is None
    assert c.parse_diplome("<html></html>", "u") == (None, {})


def test_offres_par_centre_et_semestre():
    d, ues = c.parse_diplome(lire("diplome_licence_info"), "u")
    offres = ues["NFA031"]["offres"]
    assert offres, "les ouvertures de NFA031 doivent être extraites"
    assert {o["periode"] for o in offres} <= {"S1", "S2", "S1S2", "annuel"}
    paris = [o for o in offres if o["centre"] == "Paris"]
    assert paris and all(o["modalites"] for o in paris)


def test_fusion_offres():
    a = [{"centre": "Paris", "periode": "S1", "modalites": ["FOAD"]}]
    b = [{"centre": "Paris", "periode": "S1", "modalites": ["Présentiel"]}, {"centre": "Liban", "periode": "S2", "modalites": []}]
    assert c.fusionner_offres(a, b) == [
        {"centre": "Liban", "periode": "S2", "modalites": []},
        {"centre": "Paris", "periode": "S1", "modalites": ["FOAD", "Présentiel"]},
    ]


def test_prerequis_alternatives():
    t = "Avoir déjà suivi NFA031 ou l'ancienne UE NFA001 ou avoir le niveau équivalent."
    assert c.extraire_prerequis(t, "NFA032") == [["NFA031", "NFA001"]]


def test_prerequis_cumules():
    assert c.extraire_prerequis("Avoir validé NFA031 et MVA003.", "X") == [["NFA031"], ["MVA003"]]


def test_prerequis_non_contraignants_ignores():
    t = ("Pas de pré-requis nécessaire dans l'absolu, mais avoir obtenu une UE comme NFA009 peut aider. "
         "UTC505 est un pré-requis de RSX101, RSX102 et RSX112. Ce cours est en partie mutualisable avec MVA005.")
    assert c.extraire_prerequis(t, "UTC505") == []


def test_prerequis_ignore_le_code_de_l_ue():
    assert c.extraire_prerequis("NFA032 nécessite NFA031.", "NFA032") == [["NFA031"]]
