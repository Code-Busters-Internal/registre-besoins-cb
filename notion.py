"""Accès à Notion partagé par maintenance.py et notifier.py.

Appels à l'API (stdlib seulement), lecture et écriture des propriétés, `DRY_RUN`,
et les quelques constantes que les deux scripts utilisent.
"""

import json
import os
import urllib.error
import urllib.request
from datetime import date

# L'API Notion versionne par date. 2022-06-28 expose /databases/{id}/query, stable
# et largement documenté ; les versions 2025+ passent par /data_sources/{id}/query.
NOTION_VERSION = "2022-06-28"
NOTION_API = "https://api.notion.com/v1"
# Relation vers la base des projets, dans les candidatures et les déclarations de suivi :
# « Besoin » est devenue « Projet » le 2026-10-08. On lit les deux noms.
RELATION_PROJET = "Projet"
RELATION_PROJET_AVANT_20261008 = "Besoin"
# « 📊 Bilan destaff par Buster » : une page par Buster, qui additionne ses demandes par rollup.
# Une vue de la base des demandes ne sait pas agréger en une ligne par Buster, d'où cette
# base. Le job y crée la page du Buster au besoin et y relie chacune de ses demandes.
SYNTHESE_DB_ID = "fa57ac515bd047368e5812114d033ca0"
PROP_SUIVI = "Suivi"
ANNUAIRE_PERSONNE = "Person"

DRY_RUN = os.environ.get("DRY_RUN") == "1"


class ConfigError(RuntimeError):
    pass


def env(name):
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"variable d'environnement manquante : {name}")
    return value


def sans_tirets(identifiant):
    return (identifiant or "").replace("-", "")


def notion_request(method, path, token, payload=None):
    request = urllib.request.Request(
        f"{NOTION_API}{path}",
        method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise RuntimeError(f"Notion {method} {path} → {error.code} : {detail}") from error


def pages_de_base(token, database_id, payload_base=None):
    """Toutes les pages d'une base, pagination comprise."""
    pages = []
    cursor = None
    while True:
        payload = dict(payload_base or {})
        if cursor:
            payload["start_cursor"] = cursor
        data = notion_request("POST", f"/databases/{database_id}/query", token, payload)
        pages.extend(data["results"])
        if not data.get("has_more"):
            return pages
        cursor = data["next_cursor"]


def relation_projet(props):
    """Les pages liées par la relation vers la base des projets, sous son nom actuel ou ancien."""
    prop = props.get(RELATION_PROJET) or props.get(RELATION_PROJET_AVANT_20261008) or {}
    return prop.get("relation") or []


def texte_titre(prop):
    return "".join(part["plain_text"] for part in (prop or {}).get("title", [])).strip()


def titre_de(props):
    """Le titre de la page, quel que soit le nom de sa colonne titre.

    Renommer la question titre d'un formulaire Notion renomme la colonne elle-même
    (« Nom » est devenue « Titre du projet » le 2026-10-08) : on ne s'appuie donc pas
    sur son nom.
    """
    for prop in props.values():
        if prop.get("type") == "title":
            return texte_titre(prop)
    return ""


def texte_riche(prop):
    return "".join(part["plain_text"] for part in (prop or {}).get("rich_text", [])).strip()


def coche(prop):
    return bool((prop or {}).get("checkbox"))


def nom_select(prop):
    select = (prop or {}).get("select")
    return select.get("name", "") if select else ""


def date_debut(prop):
    """Le `start` d'une propriété date, en objet date, ou None."""
    valeur = (prop or {}).get("date")
    if not valeur or not valeur.get("start"):
        return None
    return date.fromisoformat(valeur["start"][:10])


def cocher(token, page_id, propriete):
    if DRY_RUN:
        print(f"    [dry-run] cocherait « {propriete} »")
        return
    notion_request(
        "PATCH",
        f"/pages/{page_id}",
        token,
        {"properties": {propriete: {"checkbox": True}}},
    )


def a_une_relation(prop):
    return bool((prop or {}).get("relation"))


def ecrire_date(token, page_id, propriete, jour):
    if DRY_RUN:
        print(f"    [dry-run] ecrirait « {propriete} » = {jour}")
        return
    notion_request(
        "PATCH",
        f"/pages/{page_id}",
        token,
        {"properties": {propriete: {"date": {"start": jour.isoformat()}}}},
    )


def ecrire_select(token, page_id, propriete, valeur):
    if DRY_RUN:
        print(f"    [dry-run] passerait « {propriete} » à {valeur}")
        return
    notion_request(
        "PATCH",
        f"/pages/{page_id}",
        token,
        {"properties": {propriete: {"select": {"name": valeur}}}},
    )


def titre_page(props):
    """Le titre d'une page, quel que soit le nom de sa propriété titre."""
    for prop in props.values():
        if prop.get("type") == "title":
            return texte_titre(prop) or "(sans titre)"
    return "(sans titre)"


def ecrire_proprietes(token, page_id, proprietes, description):
    if DRY_RUN:
        print(f"    [dry-run] ecrirait {description}")
        return
    notion_request("PATCH", f"/pages/{page_id}", token, {"properties": proprietes})


def compte_owner(token, owner_page_id, cache):
    """Le compte Notion (id utilisateur) de l'owner, lu dans sa fiche annuaire."""
    if owner_page_id not in cache:
        fiche = notion_request("GET", f"/pages/{owner_page_id}", token)
        personnes = (fiche["properties"].get(ANNUAIRE_PERSONNE) or {}).get("people") or []
        cache[owner_page_id] = personnes[0]["id"] if personnes else None
    return cache[owner_page_id]


def valeur_nombre(prop):
    """Le nombre porté par une propriété number, formula ou rollup, ou 0."""
    prop = prop or {}
    for cle in ("formula", "rollup"):
        if prop.get("type") == cle:
            prop = prop.get(cle) or {}
    return prop.get("number") or 0


def noms_personnes(prop):
    return ", ".join(p.get("name", "") for p in (prop or {}).get("people", []) if p.get("name"))


def personnes(prop):
    """[(id, nom)] d'une propriété personne, dans l'ordre."""
    return [(p["id"], p.get("name") or p["id"][:8]) for p in (prop or {}).get("people") or []]


def date_brute(prop):
    """Le `start` d'une propriété date, tel quel (date ou date-heure), ou None."""
    valeur = (prop or {}).get("date")
    return valeur.get("start") if valeur else None
