#!/usr/bin/env python3
"""Annonce sur Discord les besoins internes publiés, et relance ceux que personne ne prend.

Le job interroge Notion, il n'attend aucun appel entrant. Quatre messages :
  - annonce : un besoin est en État = Publication et n'a pas encore été annoncé
  - annonce d'initiative : une initiative déclarée « en cours » (Origine = Initiative,
    État = En cours d'implémentation) n'a pas encore été annoncée
  - relance : un besoin publié depuis RELANCE_APRES_JOURS jours n'a toujours pas
    d'Owner — répétée tous les RELANCE_INTERVALLE_JOURS jours jusqu'à ce qu'il en ait un
  - rappel de pré-validation : un besoin attend en État = Pré-validation depuis
    RAPPEL_PREVALIDATION_JOURS jours — répété au même rythme tant qu'il y reste
    (autre channel). Les initiatives n'y figurent jamais : elles n'ont pas de Go / No-go

Toute la mémoire vit dans Notion (case « Annoncé sur Discord », dates « Dernière
relance Discord » et « Dernier rappel pré-validation »), jamais ici. Le job peut donc tourner en double, planter et redémarrer
sans jamais poster deux fois la même chose — et l'état reste lisible à l'œil dans
la base.

Variables d'environnement :
  NOTION_TOKEN                token d'une intégration interne Notion
  NOTION_DATABASE_ID          id de « Base des besoins internes »
  NOTION_CANDIDATURES_DB_ID   id de « Base de candidatures à un besoin »
  DISCORD_WEBHOOK_ANNONCES_URL
                              webhook du channel des Busters : annonces et relances
  DISCORD_WEBHOOK_URL         ancien channel dédié ; ne sert plus que de repli si
                              DISCORD_WEBHOOK_ANNONCES_URL manque
  DISCORD_WEBHOOK_PREVALIDATION_URL
                              webhook du channel des rappels de pré-validation ;
                              optionnel, son absence désactive seulement ces rappels
  NOTION_DESTAFF_DB_ID        id de « Demandes de destaff et d'intercontrat » ;
                              optionnel, son absence désactive seulement ce volet
  DRY_RUN                     à 1, affiche ce qui partirait sans rien poster ni écrire
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date

# L'API Notion versionne par date. 2022-06-28 expose /databases/{id}/query, stable
# et largement documenté ; les versions 2025+ passent par /data_sources/{id}/query.
NOTION_VERSION = "2022-06-28"
NOTION_API = "https://api.notion.com/v1"

# Exigé par Discord (voir post_discord). Un agent générique se fait rejeter par Cloudflare.
USER_AGENT = "RegistreBesoinsCB/1.0 (+https://github.com/Code-Busters-Internal/registre-besoins-cb)"

# Un besoin publié est relancé tant qu'il n'a pas d'Owner, sans limite de durée : un
# besoin publié et sans porteur est un besoin en souffrance, il doit rester visible.
RELANCE_APRES_JOURS = 10  # âge minimum d'un besoin publié pour être relancé
RELANCE_INTERVALLE_JOURS = 10  # écart minimum entre deux relances d'un même besoin

# Ne comptent pas comme un candidat :
#  - « Brouillon » : le bouton « Candidater » crée la candidature dans cet état, elle ne
#    vaut qu'une fois validée par son auteur ;
#  - « Décliné » : le déposant a refusé, donc le besoin cherche toujours quelqu'un — c'est
#    précisément un cas où la relance est utile.
# « Intéressé » et « Retenu » comptent : quelqu'un est sur le coup.
STATUTS_IGNORES = {"Brouillon", "Décliné"}

# Le lien posté mène à la page du besoin, pas à la page d'accueil du registre : c'est
# l'URL que Notion expose et c'est aussi celle que Valmon partage à la main. Or cette
# page ouvre sur une vingtaine de propriétés — un mode d'emploi placé dans son corps
# serait sous la ligne de flottaison. La procédure voyage donc avec le lien.
PROCEDURE = (
    "Clique sur **Candidater** sur la page, puis écris ta **Motivation** : "
    "c'est elle qui valide ta candidature et prévient la personne qui a proposé le projet. "
    "Sans motivation, elle reste un brouillon que personne ne voit."
)

# « Le besoin en une phrase » a été renommé « Le projet en une phrase » le 2026-10-08,
# quand le registre est devenu « Contribuer à CB ». Le job tournant depuis GitHub Actions,
# le code déployé et le schéma Notion ne changent jamais au même instant : on lit donc
# les deux noms, ce qui rend la migration insensible à l'ordre. L'ancien nom pourra être
# retiré une fois le renommage confirmé en prod.
PROP_PHRASE = "Le projet en une phrase"
PROP_PHRASE_AVANT_20261008 = "Le besoin en une phrase"
# Même migration pour la relation des candidatures et des déclarations de suivi.
RELATION_PROJET = "Projet"
RELATION_PROJET_AVANT_20261008 = "Besoin"

# Ajouté le 2026-09-08 : tout besoin publié ne cherche pas forcément des contributeurs.
# On ne se tait QUE sur un « Non » explicite — une valeur vide garde le comportement
# d'avant (annonce + relance), pour ne pas rendre muets les besoins déjà en base.
PROP_CONTRIBUTEURS = "Besoin de contributeurs"

# Un besoin déposé reste en Pré-validation tant que le responsable de sa catégorie
# (prévenu par e-mail au dépôt) n'a pas statué. Passé ce délai, on le rappelle, puis
# de nouveau à chaque fois que ce même délai s'écoule, tant qu'il y reste.
RAPPEL_PREVALIDATION_JOURS = 5

# Un message Discord est plafonné à 2000 caractères ; on découpe la liste en dessous.
DISCORD_MAX_CARACTERES = 1900

PROP_ANNONCE = "Annoncé sur Discord"
PROP_DERNIERE_RELANCE = "Dernière relance Discord"
PROP_PUBLICATION = "Date de publication"
PROP_DERNIER_RAPPEL_PREVALIDATION = "Dernier rappel pré-validation"
PROP_PREVALIDATION_DEPUIS = "En pré-validation depuis"
PROP_OWNER = "Owner"
PROP_MOTIF_REJET = "Motif de rejet"

# Base « Demandes de destaff et d'intercontrat ». Le job ne fait qu'avancer le Statut
# selon les dates et poser la date de relance : ce sont des automatisations Notion,
# déclenchées par ces écritures, qui envoient les mails (bilan à remplir, relance).
# Notion ne sait pas déclencher une automatisation sur l'arrivée d'une date, d'où ce job.
RELANCE_BILAN_JOURS = 7
DESTAFF_STATUT = "Statut"
DESTAFF_DEBUT = "Date de début"
DESTAFF_FIN = "Date de fin"
DESTAFF_TERMINE_LE = "Terminé le"
DESTAFF_RELANCE = "Relance bilan"
DESTAFF_JOURNAL = "Avancement"
DESTAFF_MOTIF_REFUS = "Motif de refus"
DESTAFF_SITUATION = "Situation"
# Un intercontrat se raconte par tranches de 3 jours : à la fin de chaque tranche, le job
# pose la tranche dans « Période de suivi », et une automatisation Notion envoie au
# Buster le mail « Tracker mon avancement » avec ses dates.
SUIVI_INTERCONTRAT_JOURS = 3
DESTAFF_PERIODE_SUIVI = "Période de suivi"
# Le grade du Buster, et donc son quota annuel de destaff, vit dans sa fiche annuaire.
# Notion ne sait pas relier une page à la fiche de son créateur : le job retrouve la
# fiche dont `Person` est le créateur de la demande et la pose dans `Fiche Buster`.
DESTAFF_FICHE = "Fiche Buster"
ANNUAIRE_DB_ID = "2a2b91c4eed181178483d7a728caf8b6"  # « BDD Annuaire Busters »
# « 📊 Bilan destaff par Buster » : une page par Buster, qui additionne ses demandes par rollup.
# Une vue de la base des demandes ne sait pas agréger en une ligne par Buster, d'où cette
# base. Le job y crée la page du Buster au besoin et y relie chacune de ses demandes.
SYNTHESE_DB_ID = "fa57ac515bd047368e5812114d033ca0"
DESTAFF_SYNTHESE = "Synthèse Buster"
SYNTHESE_FICHE = "Fiche Buster"

# Owner d'un besoin. `Owner` est une relation vers l'annuaire, qu'une automatisation Notion
# ne sait pas utiliser comme destinataire : le job recopie le compte Notion de l'owner
# (propriété `Person` de sa fiche annuaire) dans `Owner (compte)`. Dès qu'un owner est
# choisi par le validateur, le besoin quitte Publication pour Cadrage ; tant que
# le lien `Suivi` est vide, le job pose `Suivi demandé le`, ce qui déclenche le mail
# Notion demandant à l'owner de créer et déclarer sa page de suivi (relance à 7 jours).
PROP_OWNER_COMPTE = "Owner (compte)"
# Même principe pour les contributeurs (2026-10-08) : la vue « 🌟 Mon impact » filtre sur
# « moi », ce qu'une relation vers l'annuaire ne permet pas — il faut des comptes Notion.
PROP_CONTRIBUTEURS_LIES = "Contributeurs"
PROP_CONTRIBUTEURS_COMPTES = "Contributeurs (comptes)"
PROP_SUIVI = "Suivi"
PROP_SUIVI_DEMANDE = "Suivi demandé le"
ANNUAIRE_PERSONNE = "Person"
SUIVI_RELANCE_JOURS = 7
ETAT_CADRAGE = "Cadrage"
ETAT_EN_COURS = "En cours d'implémentation"
ETATS_SUIVI_ATTENDU = {ETAT_CADRAGE, ETAT_EN_COURS}
# Appel à contributeurs (2026-12-15) : une fois l'owner choisi, un appel sur Discord puis
# une seule relance, tant que « Besoin de contributeurs » reste à Oui.
PROP_APPEL_CONTRIBUTEURS = "Appel contributeurs le"
PROP_RELANCE_CONTRIBUTEURS = "Relance contributeurs le"
APPEL_RELANCE_JOURS = 21
# Base « Pages de suivi des besoins », alimentée par le formulaire « Déclarer la page de
# suivi » : un owner n'a qu'un accès en lecture à la base des besoins, il déclare donc
# son lien ici et le job le recopie dans la colonne `Suivi` du besoin.
SUIVI_DECLARATIONS_DB_ID = "8ecc3c43d7354082a87b485b1961c058"  # « Pages de suivi des projets »
DECLARATION_LIEN = "Lien"
DECLARATION_RECOPIE = "Recopié"

# Initiatives (2026-12) : un projet déjà lancé ou terminé par un Buster, déclaré via le
# formulaire « Déclarer une initiative ». Pas de Go / No-go : des automatisations Notion
# posent Origine = Initiative et l'État (Terminé ou En cours d'implémentation) selon
# « Avancement déclaré ». Le job n'en rappelle donc jamais la pré-validation, et annonce
# sur Discord celles qui sont en cours, pour la visibilité et pour attirer des contributeurs.
PROP_ORIGINE = "Origine"
ORIGINE_INITIATIVE = "Initiative"
PROP_AVANCEMENT = "Avancement déclaré"

# Registre prime communautaire (2026-12) : une ligne par contribution, créée à partir de
# l'envoi d'un Buster dans une base source (VT, coaching…). À la création, Notion recopie
# la date et l'auteur de l'envoi dans le registre, puis en déduit le semestre. Un Buster
# peut ensuite modifier son envoi (« Access to submission : Can edit » sur les
# formulaires), mais Notion ne reporte rien : une date déplacée de juin à septembre
# resterait comptée en S1. Le job resynchronise donc la date, les auteurs et le semestre
# tant que la ligne n'est pas tranchée par le comité. Une fois la ligne Validée ou
# Refusée, ou si un semestre Clôturé est concerné, il ne touche à rien et laisse une note
# dans « Commentaire comité » : c'est au comité de décider.
REGISTRE_DB_ID = "429b91c4eed1819ebeb4f0ed6f99d44a"
SEMESTRES_DB_ID = "dc559465f9f5490890b50fb7e4e43766"
# Relation du registre → id de la base source. Toutes ces bases nomment « Date » et
# « Auteur » leurs champs. Projets et Klif n'y sont pas : leurs lignes sont posées par
# le comité, pas par un formulaire que le Buster peut rouvrir.
REGISTRE_SOURCES = {
    "Source · VT": "9ba21440855d4d5ca05c0c5043f304fe",
    "Source · Coaching": "432b91c4eed18198a4fbe2866a4bcc6f",
    "Source · Action communautaire": "3663bd331a324aa7b0f3ff7816ca3aaa",
    "Source · Action commerciale": "4e24866dc0904cc3a2f30d27e1217950",
    "Source · Présentation": "2a3b91c4eed18084b312ddcc72685517",
}
SOURCE_DATE = "Date"
SOURCE_AUTEUR = "Auteur"
REG_DATE = "Date"
REG_AUTEUR = "Auteur"
REG_FICHE = "Auteur (fiche Annuaire)"
REG_MANAGER = "Auteur manager"
REG_SEMESTRE = "Semestre"
REG_VALIDATION = "Validation comité"
REG_COMMENTAIRE = "Commentaire comité"
# Un coaching d'un Buster de sa propre équipe ne compte pas. Le job le déduit de
# l'annuaire (colonne Manager de la fiche du Buster coaché) tant que le comité n'a
# pas tranché : champ vide ou « À vérifier », valeur que l'automatisation Notion pose
# à la création de la ligne. Il ne remplace jamais un Oui ou un Non.
REG_MANAGE = "Managé par l'auteur ?"
MANAGE_A_VERIFIER = "À vérifier"
REG_SOURCE_COACHING = "Source · Coaching"
COACHING_COACHE = "Buster coaché"
VALIDATIONS_FIGEES = {"Validée", "Refusée"}
SEMESTRE_DEBUT = "Début"
SEMESTRE_STATUT = "Statut"
SEMESTRE_CLOTURE = "Clôturé"
ANNUAIRE_MANAGER = "Manager"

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


def besoins_dans_etat(token, database_id, etat):
    return pages_de_base(
        token, database_id, {"filter": {"property": "État", "select": {"equals": etat}}}
    )


def est_initiative(props):
    """Vrai pour une initiative : Origine = Initiative, ou Avancement déclaré rempli
    (seul le formulaire des initiatives le remplit, au cas où l'automatisation qui pose
    l'Origine n'aurait pas encore tourné)."""
    return nom_select(props.get(PROP_ORIGINE)) == ORIGINE_INITIATIVE or bool(
        nom_select(props.get(PROP_AVANCEMENT))
    )


def index_candidatures(token, database_id):
    """{id du besoin (sans tirets): nombre de candidatures hors brouillon}.

    La base des besoins n'expose aucune relation vers les candidatures : `Besoin` est
    une relation à sens unique, portée par la base des candidatures. Aucun rollup ne
    peut donc compter les candidats depuis le besoin — un « Nb intéressés » avait été
    tenté, il renvoyait null en permanence et a été retiré le 2026-08-10. On agrège
    donc ici, ce qui permet en plus d'exclure les brouillons.
    """
    index = {}
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        if nom_select(props.get("Statut")) in STATUTS_IGNORES:
            continue
        for lien in relation_projet(props):
            cle = sans_tirets(lien.get("id"))
            index[cle] = index.get(cle, 0) + 1
    return index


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


def envoi_du(props, prop_dernier, intervalle, aujourdhui):
    """Vrai si aucun message n'est parti pour cette page depuis `intervalle` jours."""
    dernier = date_debut(props.get(prop_dernier))
    return dernier is None or (aujourdhui - dernier).days >= intervalle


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


def ecrire_periode(token, page_id, propriete, debut, fin):
    if DRY_RUN:
        print(f"    [dry-run] ecrirait « {propriete} » = {debut} → {fin}")
        return
    notion_request(
        "PATCH",
        f"/pages/{page_id}",
        token,
        {"properties": {propriete: {"date": {"start": debut.isoformat(), "end": fin.isoformat()}}}},
    )


def date_fin_plage(prop):
    """Le `end` d'une propriété date (plage), en objet date, ou None."""
    valeur = (prop or {}).get("date")
    if not valeur or not valeur.get("end"):
        return None
    return date.fromisoformat(valeur["end"][:10])


def derniere_tranche(debut, fin, aujourdhui, jours=SUIVI_INTERCONTRAT_JOURS):
    """La dernière tranche de `jours` jours entièrement écoulée depuis `debut`, ou None.

    Les tranches partent de la date de début : du 1er au 3, du 4 au 6… Une tranche
    est due le lendemain de son dernier jour. Bornée par la date de fin si elle existe.
    """
    ecoulees = (aujourdhui - debut).days // jours
    if ecoulees < 1:
        return None
    tranche_debut = date.fromordinal(debut.toordinal() + jours * (ecoulees - 1))
    tranche_fin = date.fromordinal(tranche_debut.toordinal() + jours - 1)
    if fin is not None and tranche_fin > fin:
        tranche_fin = fin
    if tranche_debut > tranche_fin:
        return None
    return tranche_debut, tranche_fin


def titre_page(props):
    """Le titre d'une page, quel que soit le nom de sa propriété titre."""
    for prop in props.values():
        if prop.get("type") == "title":
            return texte_titre(prop) or "(sans titre)"
    return "(sans titre)"


def appliquer_nogos(token, database_id):
    """Passe en Rejeté les besoins en No-go dont le Motif de rejet est rempli.

    Un No-go sans motif n'est jamais appliqué : le déposant doit savoir pourquoi pour
    pouvoir corriger et redéposer. Notion ne sait pas tester un champ texte vide dans
    une automatisation, d'où ce job ; l'automatisation Notion du No-go se contente de
    prévenir le validateur que le motif est obligatoire. Le passage en Rejeté
    déclenche ensuite l'automatisation Notion qui envoie le motif au déposant.
    """
    besoins = pages_de_base(
        token,
        database_id,
        {
            "filter": {
                "and": [
                    {"property": "Décision", "select": {"equals": "No-go"}},
                    {"property": "État", "select": {"equals": "Pré-validation"}},
                ]
            }
        },
    )
    rejetes = 0
    for page in besoins:
        props = page["properties"]
        nom = titre_de(props) or "(sans titre)"
        if not texte_riche(props.get(PROP_MOTIF_REJET)):
            print(f"  · No-go sans motif, laissé en Pré-validation : {nom}")
            continue
        ecrire_select(token, page["id"], "État", "Rejeté")
        rejetes += 1
        print(f"  → rejeté : {nom}")
    return rejetes


def ecrire_proprietes(token, page_id, proprietes, description):
    if DRY_RUN:
        print(f"    [dry-run] ecrirait {description}")
        return
    notion_request("PATCH", f"/pages/{page_id}", token, {"properties": proprietes})


def recopier_declarations_suivi(token, database_id):
    """Recopie dans `Suivi` du besoin les liens déclarés par les owners via le formulaire."""
    declarations = pages_de_base(
        token, database_id, {"filter": {"property": DECLARATION_RECOPIE, "checkbox": {"equals": False}}}
    )
    recopies = 0
    for decl in declarations:
        props = decl["properties"]
        besoins = relation_projet(props)
        lien = (props.get(DECLARATION_LIEN) or {}).get("url")
        if not besoins or not lien:
            print("  · déclaration incomplète ignorée")
            continue
        ecrire_proprietes(token, besoins[0]["id"], {PROP_SUIVI: {"url": lien}}, f"« {PROP_SUIVI} » = {lien}")
        cocher(token, decl["id"], DECLARATION_RECOPIE)
        recopies += 1
        print(f"  → lien de suivi recopié : {lien}")
    return recopies


def compte_owner(token, owner_page_id, cache):
    """Le compte Notion (id utilisateur) de l'owner, lu dans sa fiche annuaire."""
    if owner_page_id not in cache:
        fiche = notion_request("GET", f"/pages/{owner_page_id}", token)
        personnes = (fiche["properties"].get(ANNUAIRE_PERSONNE) or {}).get("people") or []
        cache[owner_page_id] = personnes[0]["id"] if personnes else None
    return cache[owner_page_id]


def recopier_comptes_contributeurs(token, database_id):
    """Recopie dans `Contributeurs (comptes)` les comptes Notion des fiches `Contributeurs`.

    Tient la colonne à jour dans les deux sens (ajout et retrait d'un contributeur).
    Retourne le nombre de projets mis à jour.
    """
    cache, maj = {}, 0
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        if PROP_CONTRIBUTEURS_COMPTES not in props:
            print(f"  ! colonne « {PROP_CONTRIBUTEURS_COMPTES} » absente : rien à recopier")
            return 0
        fiches = (props.get(PROP_CONTRIBUTEURS_LIES) or {}).get("relation") or []
        comptes = []
        for fiche in fiches:
            compte = compte_owner(token, fiche["id"], cache)
            if compte and compte not in comptes:
                comptes.append(compte)
        actuels = [p["id"] for p in (props.get(PROP_CONTRIBUTEURS_COMPTES) or {}).get("people") or []]
        if sorted(actuels) != sorted(comptes):
            ecrire_proprietes(
                token,
                page["id"],
                {PROP_CONTRIBUTEURS_COMPTES: {"people": [{"id": c} for c in comptes]}},
                f"« {PROP_CONTRIBUTEURS_COMPTES} »",
            )
            maj += 1
    return maj


def suivre_owners(token, database_id, aujourdhui):
    """Pour chaque besoin avec un Owner : compte de l'owner, Cadrage, demande de suivi.

    - recopie le compte Notion de l'owner dans `Owner (compte)` (destinataire des mails) ;
    - un besoin encore en Publication passe en Cadrage : c'est le validateur qui
      choisit l'owner, et ce choix lance le cadrage ;
    - en Cadrage ou En cours d'implémentation, tant que `Suivi`
      est vide : pose `Suivi demandé le` (au plus tous les SUIVI_RELANCE_JOURS jours), ce
      qui déclenche le mail Notion à l'owner.
    """
    besoins = pages_de_base(
        token, database_id, {"filter": {"property": PROP_OWNER, "relation": {"is_not_empty": True}}}
    )
    cache = {}
    compteurs = {"compte": 0, "cadrage": 0, "demande": 0}
    for page in besoins:
        props = page["properties"]
        nom = titre_de(props) or "(sans titre)"
        etat = nom_select(props.get("État"))
        owner_id = props[PROP_OWNER]["relation"][0]["id"]

        compte = compte_owner(token, owner_id, cache)
        actuel = [p["id"] for p in (props.get(PROP_OWNER_COMPTE) or {}).get("people") or []]
        if compte and actuel != [compte]:
            ecrire_proprietes(
                token, page["id"], {PROP_OWNER_COMPTE: {"people": [{"id": compte}]}}, f"« {PROP_OWNER_COMPTE} »"
            )
            compteurs["compte"] += 1
            print(f"  → compte de l'owner renseigné : {nom}")
        elif not compte:
            print(f"  ! fiche annuaire sans compte Notion (« {ANNUAIRE_PERSONNE} » vide) : {nom}")

        if etat == "Publication":
            ecrire_select(token, page["id"], "État", ETAT_CADRAGE)
            etat = ETAT_CADRAGE
            compteurs["cadrage"] += 1
            print(f"  → owner choisi, passage en Cadrage : {nom}")

        if etat not in ETATS_SUIVI_ATTENDU or (props.get(PROP_SUIVI) or {}).get("url") or not compte:
            continue
        if not envoi_du(props, PROP_SUIVI_DEMANDE, SUIVI_RELANCE_JOURS, aujourdhui):
            continue
        ecrire_date(token, page["id"], PROP_SUIVI_DEMANDE, aujourdhui)
        compteurs["demande"] += 1
        print(f"  → page de suivi demandée à l'owner : {nom}")
    return compteurs


def fiche_du_createur(token, createur, cache):
    """L'id de la fiche annuaire dont `Person` est ce compte Notion, ou None."""
    if createur not in cache:
        fiches = pages_de_base(
            token, ANNUAIRE_DB_ID, {"filter": {"property": ANNUAIRE_PERSONNE, "people": {"contains": createur}}}
        )
        cache[createur] = fiches[0] if fiches else None
    return cache[createur]


def page_de_synthese(token, fiche, cache):
    """L'id de la page de « Jours par Buster » liée à cette fiche annuaire, créée au besoin."""
    if fiche["id"] not in cache:
        pages = pages_de_base(
            token, SYNTHESE_DB_ID, {"filter": {"property": SYNTHESE_FICHE, "relation": {"contains": fiche["id"]}}}
        )
        if pages:
            cache[fiche["id"]] = pages[0]["id"]
        else:
            nom = texte_titre(fiche["properties"].get("Nom complet")) or "(sans nom)"
            if DRY_RUN:
                print(f"    [dry-run] creerait la ligne de synthese de {nom}")
                cache[fiche["id"]] = None
            else:
                creee = notion_request("POST", "/pages", token, {
                    "parent": {"database_id": SYNTHESE_DB_ID},
                    "properties": {
                        "Buster": {"title": [{"text": {"content": nom}}]},
                        SYNTHESE_FICHE: {"relation": [{"id": fiche["id"]}]},
                    },
                })
                cache[fiche["id"]] = creee["id"]
                print(f"  → ligne de synthèse créée : {nom}")
    return cache[fiche["id"]]


def relier_fiches_buster(token, database_id):
    """Relie chaque demande à la fiche annuaire de son créateur et à sa ligne de « Jours par Buster »."""
    fiches, syntheses = {}, {}
    reliees = 0
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        nom = titre_page(props)
        createur = (page.get("created_by") or {}).get("id")
        if not createur:
            continue
        fiche = fiche_du_createur(token, createur, fiches)
        if not fiche:
            print(f"  ! aucune fiche annuaire pour le créateur de : {nom}")
            continue
        a_ecrire = {}
        if not a_une_relation(props.get(DESTAFF_FICHE)):
            a_ecrire[DESTAFF_FICHE] = {"relation": [{"id": fiche["id"]}]}
        if not a_une_relation(props.get(DESTAFF_SYNTHESE)):
            synthese = page_de_synthese(token, fiche, syntheses)
            if synthese:
                a_ecrire[DESTAFF_SYNTHESE] = {"relation": [{"id": synthese}]}
        if a_ecrire:
            ecrire_proprietes(token, page["id"], a_ecrire, " et ".join(f"« {k} »" for k in a_ecrire))
            reliees += 1
            print(f"  → demande reliée au Buster : {nom}")
    return reliees


def avancer_destaffs(token, database_id, aujourdhui):
    """Fait avancer les demandes de destaff et d'intercontrat selon leurs dates.

    - Demande en No-go → Refusé, seulement une fois le Motif de refus rempli ;
    - Demande validée → En cours, dès la date de début ;
    - En cours → Terminé, le lendemain de la date de fin (un intercontrat sans date de
      fin reste En cours : c'est le partner responsable qui le clôt à la main) ;
    - Intercontrat En cours : à la fin de chaque tranche de SUIVI_INTERCONTRAT_JOURS
      jours, la tranche est posée dans « Période de suivi » (rappel de suivi au Buster) ;
    - Terminé depuis RELANCE_BILAN_JOURS jours sans entrée d'avancement → date « Relance bilan »,
      posée une seule fois.

    Les mails partent des automatisations Notion qui écoutent ces propriétés. La base
    étant petite, on la lit en entier plutôt que de filtrer côté API.
    """
    compteurs = {"refusé": 0, "en cours": 0, "terminé": 0, "suivi": 0, "relance": 0}
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        nom = titre_page(props)
        statut = nom_select(props.get(DESTAFF_STATUT))
        debut = date_debut(props.get(DESTAFF_DEBUT))
        fin = date_debut(props.get(DESTAFF_FIN))

        # Même règle que pour les besoins : un No-go n'est appliqué qu'avec son motif.
        if statut == "Demande" and nom_select(props.get("Décision")) == "No-go":
            if texte_riche(props.get(DESTAFF_MOTIF_REFUS)):
                ecrire_select(token, page["id"], DESTAFF_STATUT, "Refusé")
                compteurs["refusé"] += 1
                print(f"  → refusé : {nom}")
            else:
                print(f"  · No-go sans motif, laissé en Demande : {nom}")
            continue

        if statut == "Demande validée" and debut and debut <= aujourdhui:
            ecrire_select(token, page["id"], DESTAFF_STATUT, "En cours")
            statut = "En cours"
            compteurs["en cours"] += 1
            print(f"  → en cours : {nom}")

        # Le même passage peut enchaîner les deux transitions, pour une demande
        # validée après sa propre date de fin.
        if statut == "En cours" and fin and fin < aujourdhui:
            ecrire_select(token, page["id"], DESTAFF_STATUT, "Terminé")
            compteurs["terminé"] += 1
            print(f"  → terminé : {nom}")
            continue

        if statut == "En cours" and debut and nom_select(props.get(DESTAFF_SITUATION)) == "Intercontrat":
            tranche = derniere_tranche(debut, fin, aujourdhui)
            if tranche and date_fin_plage(props.get(DESTAFF_PERIODE_SUIVI)) != tranche[1]:
                ecrire_periode(token, page["id"], DESTAFF_PERIODE_SUIVI, *tranche)
                compteurs["suivi"] += 1
                print(f"  → rappel de suivi {tranche[0]} → {tranche[1]} : {nom}")
            continue

        # Le bilan vit dans la base de suivi d'avancement (formulaire « Tracker mon avancement ») : il suffit
        # qu'une entrée soit reliée à la demande.
        if statut != "Terminé" or a_une_relation(props.get(DESTAFF_JOURNAL)):
            continue
        if date_debut(props.get(DESTAFF_RELANCE)) is not None:
            continue
        # « Terminé le » est posé par l'automatisation Notion du passage en Terminé ;
        # à défaut, le lendemain de la date de fin en tient lieu.
        termine_le = date_debut(props.get(DESTAFF_TERMINE_LE))
        if termine_le is None and fin is not None:
            termine_le = date.fromordinal(fin.toordinal() + 1)
        if termine_le is None or (aujourdhui - termine_le).days < RELANCE_BILAN_JOURS:
            continue
        ecrire_date(token, page["id"], DESTAFF_RELANCE, aujourdhui)
        compteurs["relance"] += 1
        print(f"  → relance bilan : {nom}")
    return compteurs


def post_discord(webhook_url, content):
    if DRY_RUN:
        print(f"    [dry-run] posterait sur Discord :\n{content}\n")
        return
    request = urllib.request.Request(
        webhook_url,
        method="POST",
        # allowed_mentions vide : un titre de besoin contenant @ ne doit pinger personne
        data=json.dumps({"content": content, "allowed_mentions": {"parse": []}}).encode(),
        headers={
            "Content-Type": "application/json",
            # NE PAS RETIRER. Cloudflare protège l'API Discord et rejette le User-Agent
            # par défaut de urllib avec un « 403 error code: 1010 ». Il faut un agent
            # explicite. Notion, lui, s'en passe très bien.
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(request) as response:
            if response.status not in (200, 204):
                raise RuntimeError(f"Discord a répondu {response.status}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise RuntimeError(f"Discord → {error.code} : {detail}") from error


def nom_createur(prop):
    return ((prop or {}).get("created_by") or {}).get("name", "")


def messages_rappel_prevalidation(besoins):
    """Un ou plusieurs messages listant les besoins en attente, chacun sous la limite Discord.

    `besoins` : liste de (nom, catégorie, déposant, âge en jours, url).
    """
    entete = (
        f"⏳ **Projets en Pré-validation depuis plus de {RAPPEL_PREVALIDATION_JOURS} jours** "
        "— personne n'a encore statué :"
    )
    pied = (
        "👉 Chaque projet doit être **examiné avec la personne qui l'a proposé** par le "
        "responsable de sa catégorie (prévenu par e-mail au dépôt), qui renseigne ensuite le champ "
        "**Décision** : `Go` le passe en `Publication` pour lui trouver un owner — ou "
        "directement en `Cadrage` si l'**Owner** est déjà renseigné et « Besoin de "
        "contributeurs » à `Non` ; `No-go` le passe en `Rejeté`."
    )
    lignes = []
    for nom, categorie, deposant, age, url in besoins:
        details = " · ".join(
            x for x in (categorie, f"proposé par {deposant}" if deposant else "", f"il y a {age} j") if x
        )
        # Lien masqué et chevrons : sans eux, Discord déplie un aperçu par besoin listé.
        lignes.append(f"• **{nom}** — {details} → [ouvrir](<{url}>)")

    messages, courant = [], [entete]
    for ligne in lignes:
        if len("\n".join(courant + [ligne, pied])) > DISCORD_MAX_CARACTERES:
            messages.append("\n".join(courant))
            courant = [entete + " *(suite)*"]
        courant.append(ligne)
    courant.append(pied)
    messages.append("\n".join(courant))
    return messages


def rappeler_prevalidations(token, database_id, webhook_url, aujourdhui):
    """Poste un rappel groupé pour les besoins coincés en Pré-validation. Retourne leur nombre.

    Le point de départ est la création de la page : le formulaire de dépôt crée tout
    besoin directement en Pré-validation, c'est son état d'entrée. Notion n'expose pas
    la date d'un changement d'état, et poser une date à la première vue (comme pour
    « Date de publication ») retarderait d'autant le rappel des besoins déjà en attente.
    « En pré-validation depuis », si elle est remplie à la main, prime : c'est le moyen
    de recaler le compteur d'un besoin RAMENÉ en Pré-validation depuis un autre état,
    que sa date de création ferait sinon rappeler aussitôt.

    Le rappel se répète tous les RAPPEL_PREVALIDATION_JOURS jours tant que le besoin
    reste en Pré-validation : sortir de cet état est la seule façon de l'arrêter.

    Un seul message pour tous les besoins dus, plutôt qu'un par besoin : au premier
    déploiement, tout l'arriéré arrive d'un coup.
    """
    dus = []
    for page in besoins_dans_etat(token, database_id, "Pré-validation"):
        props = page["properties"]
        if est_initiative(props):
            # Pas de Go / No-go pour une initiative : la rappeler n'aurait pas de sens. Si
            # elle reste en Pré-validation, c'est une automatisation qui n'a pas tourné :
            # le récap hebdomadaire la signale.
            continue
        depuis = date_debut(props.get(PROP_PREVALIDATION_DEPUIS)) or date.fromisoformat(
            page["created_time"][:10]
        )
        age = (aujourdhui - depuis).days
        if age < RAPPEL_PREVALIDATION_JOURS:
            continue
        if not envoi_du(
            props, PROP_DERNIER_RAPPEL_PREVALIDATION, RAPPEL_PREVALIDATION_JOURS, aujourdhui
        ):
            continue
        dus.append((page, props, age))

    if not dus:
        return 0

    dus.sort(key=lambda d: -d[2])  # les plus anciens d'abord
    besoins = [
        (
            titre_de(props) or "(sans titre)",
            nom_select(props.get("Catégorie")),
            nom_createur(props.get("Créé par")),
            age,
            page["url"],
        )
        for page, props, age in dus
    ]
    for message in messages_rappel_prevalidation(besoins):
        post_discord(webhook_url, message)
    # Daté seulement une fois TOUT posté : si Discord échoue en cours de route, le
    # passage suivant reprend l'ensemble — un doublon plutôt qu'un oubli.
    for page, props, age in dus:
        ecrire_date(token, page["id"], PROP_DERNIER_RAPPEL_PREVALIDATION, aujourdhui)
        print(f"  → rappel de pré-validation ({age} j) : {titre_de(props)}")
    return len(dus)


def message_annonce(nom, phrase, categorie, url, cherche_contributeurs=True):
    """L'annonce d'un besoin publié.

    Sans recherche de contributeurs, le besoin est quand même annoncé — la visibilité
    est la raison d'être du registre — mais on retire l'appel à candidater, qui serait
    une sollicitation pour rien.
    """
    lignes = [f"📥 **Nouveau projet publié — {nom}**"]
    if phrase:
        lignes.append(f"> {phrase}")
    if categorie:
        lignes.append(f"*Catégorie : {categorie}*")
    if cherche_contributeurs:
        lignes.append(f"Envie d'avoir un impact sur CB ? → {url}")
        lignes.append(PROCEDURE)
    else:
        lignes.append(f"Pour info, ce projet ne cherche pas de contributeur → {url}")
    return "\n".join(lignes)


def message_relance(nom, phrase, age, url, candidatures):
    """`candidatures` : nombre de candidatures hors brouillon, ou None si inconnu."""
    if candidatures is None:
        etat = f"Publié il y a {age} jours, toujours sans owner."
    elif candidatures == 0:
        etat = f"Publié il y a {age} jours, aucune candidature pour l'instant."
    else:
        etat = (
            f"Publié il y a {age} jours : {candidatures} candidature(s), mais toujours "
            "pas d'owner désigné."
        )
    lignes = [f"⏰ **Toujours personne sur ce projet — {nom}**", etat]
    if phrase:
        lignes.append(f"> {phrase}")
    lignes.append(f"Un volontaire ? → {url}")
    lignes.append(PROCEDURE)
    return "\n".join(lignes)


def traiter(page, token, webhook_url, aujourdhui, candidatures):
    """Poste au plus un message pour cette page.

    `candidatures` est le nombre de candidatures hors brouillon, ou None si on n'a pas
    pu le calculer. Il ne sert qu'au texte de la relance : ce qui l'arrête, c'est qu'un
    Owner soit renseigné, pas qu'il y ait des candidats.

    Retourne 'annonce', 'relance' ou None.
    """
    props = page["properties"]
    nom = titre_de(props) or "(sans titre)"
    url = page["url"]
    phrase = texte_riche(props.get(PROP_PHRASE)) or texte_riche(
        props.get(PROP_PHRASE_AVANT_20261008)
    )
    cherche_contributeurs = nom_select(props.get(PROP_CONTRIBUTEURS)) != "Non"

    # Le compteur de relance a besoin d'un point de départ, et le job en est le seul
    # consommateur : il le pose donc lui-même, au premier passage où le besoin apparaît
    # en Publication sans date (l'automatisation Notion essayée le 2026-08-10 ne
    # remplissait rien). La date est celle du cron, pas de l'instant du changement
    # d'état — sans conséquence pour un seuil à 10 jours.
    publie_le = date_debut(props.get(PROP_PUBLICATION))
    if publie_le is None:
        publie_le = aujourdhui
        ecrire_date(token, page["id"], PROP_PUBLICATION, aujourdhui)
        print(f"  · {nom} : « {PROP_PUBLICATION} » initialisée au {aujourdhui}")

    if not coche(props.get(PROP_ANNONCE)):
        message = message_annonce(
            nom, phrase, nom_select(props.get("Catégorie")), url, cherche_contributeurs
        )
        post_discord(webhook_url, message)
        cocher(token, page["id"], PROP_ANNONCE)
        print(f"  → annonce postée : {nom}")
        return "annonce"

    if not cherche_contributeurs:
        return None
    if a_une_relation(props.get(PROP_OWNER)):
        return None

    age = (aujourdhui - publie_le).days
    if age < RELANCE_APRES_JOURS:
        return None
    if not envoi_du(props, PROP_DERNIERE_RELANCE, RELANCE_INTERVALLE_JOURS, aujourdhui):
        return None

    post_discord(webhook_url, message_relance(nom, phrase, age, url, candidatures))
    ecrire_date(token, page["id"], PROP_DERNIERE_RELANCE, aujourdhui)
    print(f"  → relance postée ({age} j sans owner) : {nom}")
    return "relance"


def message_annonce_initiative(nom, phrase, categorie, porteur, url, cherche_contributeurs):
    """L'annonce d'une initiative en cours : elle est déjà lancée, on la fait connaître,
    et on n'appelle à contribuer que si elle l'a demandé (« Besoin de contributeurs » = Oui)."""
    lignes = [f"🚀 **Nouvelle initiative en cours — {nom}**"]
    if phrase:
        lignes.append(f"> {phrase}")
    details = " · ".join(x for x in (f"Catégorie : {categorie}" if categorie else "", f"lancée par {porteur}" if porteur else "") if x)
    if details:
        lignes.append(f"*{details}*")
    if cherche_contributeurs:
        lignes.append(f"Elle cherche des contributeurs : envie d'y participer ? → {url}")
        lignes.append(PROCEDURE)
    else:
        lignes.append(f"Pour info, cette initiative ne cherche pas de contributeur → {url}")
    return "\n".join(lignes)


def annoncer_initiatives(token, database_id, webhook_url):
    """Annonce une fois chaque initiative en cours. Retourne le nombre d'annonces.

    Même mémoire que les annonces de projets : la case « Annoncé sur Discord ». Pas de
    relance : une initiative a déjà un porteur. Une initiative déclarée directement
    Terminée n'est pas annoncée (rien à rejoindre). Pour une initiative, une valeur vide
    de « Besoin de contributeurs » vaut Non : la question est posée dans le formulaire.
    """
    pages = pages_de_base(
        token,
        database_id,
        {
            "filter": {
                "and": [
                    {"property": "État", "select": {"equals": ETAT_EN_COURS}},
                    {"property": PROP_ORIGINE, "select": {"equals": ORIGINE_INITIATIVE}},
                    {"property": PROP_ANNONCE, "checkbox": {"equals": False}},
                ]
            }
        },
    )
    for page in pages:
        props = page["properties"]
        nom = titre_de(props) or "(sans titre)"
        phrase = texte_riche(props.get(PROP_PHRASE)) or texte_riche(props.get(PROP_PHRASE_AVANT_20261008))
        message = message_annonce_initiative(
            nom,
            phrase,
            nom_select(props.get("Catégorie")),
            nom_createur(props.get("Créé par")),
            page["url"],
            nom_select(props.get(PROP_CONTRIBUTEURS)) == "Oui",
        )
        post_discord(webhook_url, message)
        cocher(token, page["id"], PROP_ANNONCE)
        print(f"  → initiative annoncée : {nom}")
    return len(pages)


def cherche_contributeurs_de(props):
    """« Besoin de contributeurs » lu comme le reste du job : vide vaut Oui pour une
    proposition, Non pour une initiative (la question est posée dans son formulaire)."""
    valeur = nom_select(props.get(PROP_CONTRIBUTEURS))
    if valeur:
        return valeur == "Oui"
    return not est_initiative(props)


def message_appel_contributeurs(nom, phrase, owner, url):
    lignes = [f"🙌 **On cherche des contributeurs — {nom}**"]
    if phrase:
        lignes.append(f"> {phrase}")
    if owner:
        lignes.append(f"*Le projet est lancé, porté par {owner}.*")
    lignes.append(f"Envie d'y participer ? → {url}")
    lignes.append(PROCEDURE)
    return "\n".join(lignes)


def message_relance_contributeurs(nom, phrase, owner, url):
    lignes = [f"⏰ **Toujours besoin de renfort — {nom}**"]
    if phrase:
        lignes.append(f"> {phrase}")
    if owner:
        lignes.append(f"*{owner} cherche encore des contributeurs.*")
    lignes.append(f"Un coup de main ? → {url}")
    lignes.append(PROCEDURE)
    return "\n".join(lignes)


def appeler_contributeurs(token, database_id, webhook_url, aujourdhui):
    """Appel à contributeurs pour les projets lancés, distinct de la recherche d'owner.

    Un projet en Cadrage ou En cours d'implémentation, avec « Besoin de contributeurs »
    à Oui, reçoit un appel sur Discord, puis une seule relance APPEL_RELANCE_JOURS jours
    plus tard si le champ est toujours à Oui. Passer le champ à Non arrête tout. Les deux
    dates servent de mémoire, comme « Annoncé sur Discord » pour les annonces.

    Une proposition doit avoir un owner (c'est lui qui choisit ses contributeurs). Une
    initiative a déjà été annoncée avec son appel s'il y avait lieu (annoncer_initiatives) :
    on note juste la date, sans poster, pour que la relance parte à la bonne échéance.
    Retourne {"appel": n, "relance": n}.
    """
    pages = pages_de_base(
        token,
        database_id,
        {
            "filter": {
                "or": [
                    {"property": "État", "select": {"equals": etat}}
                    for etat in sorted(ETATS_SUIVI_ATTENDU)
                ]
            }
        },
    )
    compteurs = {"appel": 0, "relance": 0}
    for page in pages:
        props = page["properties"]
        if not cherche_contributeurs_de(props):
            continue
        initiative = est_initiative(props)
        if not initiative and not a_une_relation(props.get(PROP_OWNER)):
            continue
        nom = titre_de(props) or "(sans titre)"
        phrase = texte_riche(props.get(PROP_PHRASE)) or texte_riche(props.get(PROP_PHRASE_AVANT_20261008))
        owner = noms_personnes(props.get(PROP_OWNER_COMPTE)) or (
            nom_createur(props.get("Créé par")) if initiative else ""
        )
        appel_le = date_debut(props.get(PROP_APPEL_CONTRIBUTEURS))

        if appel_le is None:
            if initiative:
                if coche(props.get(PROP_ANNONCE)):
                    ecrire_date(token, page["id"], PROP_APPEL_CONTRIBUTEURS, aujourdhui)
                    print(f"  · {nom} : initiative déjà annoncée avec son appel, date notée")
                continue
            post_discord(webhook_url, message_appel_contributeurs(nom, phrase, owner, page["url"]))
            ecrire_date(token, page["id"], PROP_APPEL_CONTRIBUTEURS, aujourdhui)
            compteurs["appel"] += 1
            print(f"  → appel à contributeurs posté : {nom}")
            continue

        if date_debut(props.get(PROP_RELANCE_CONTRIBUTEURS)) is not None:
            continue
        if (aujourdhui - appel_le).days < APPEL_RELANCE_JOURS:
            continue
        post_discord(webhook_url, message_relance_contributeurs(nom, phrase, owner, page["url"]))
        ecrire_date(token, page["id"], PROP_RELANCE_CONTRIBUTEURS, aujourdhui)
        compteurs["relance"] += 1
        print(f"  → relance de l'appel à contributeurs postée : {nom}")
    return compteurs


# Récap hebdomadaire (2026-10-12) : au premier passage de chaque semaine, le job écrit une
# page dans « 📋 Récaps hebdomadaires » puis remplit « Envoyé le » ; une automatisation
# Notion, déclenchée par cette date, envoie son « Résumé » par mail à l'animateur
# (Alexandre) et à Valmon. Le récap couvre les deux pages : Destaff et Contribuer à CB.
# Comme pour les autres mails, le job écrit et Notion envoie : pas de SMTP ici.
RECAP_DB_ID = "3f7b91c4eed181fda208e1f19651a7f2"
RECAP_CLE = "Clé"
RECAP_RESUME = "Résumé"
# L'automatisation écoute cette date : son « Ajout de page » ne réagit pas aux pages
# créées par l'API (constaté le 2026-10-12), une modification de propriété si.
RECAP_ENVOYE_LE = "Envoyé le"
RECAP_FENETRE_JOURS = 7
QUOTA_ALERTE_POURCENT = 80
# Une propriété rich_text accepte 2000 caractères par bloc de texte, comptés en unités
# UTF-16 : un emoji en vaut deux. On découpe à 1800 pour garder de la marge.
NOTION_MAX_TEXTE = 1800


def cle_semaine(jour):
    annee, semaine, _ = jour.isocalendar()
    return f"{annee}-W{semaine:02d}"


def cree_le(page):
    return date.fromisoformat(page["created_time"][:10])


def valeur_nombre(prop):
    """Le nombre porté par une propriété number, formula ou rollup, ou 0."""
    prop = prop or {}
    for cle in ("formula", "rollup"):
        if prop.get("type") == cle:
            prop = prop.get(cle) or {}
    return prop.get("number") or 0


def noms_personnes(prop):
    return ", ".join(p.get("name", "") for p in (prop or {}).get("people", []) if p.get("name"))


def jour_fr(jour):
    return jour.strftime("%d/%m") if jour else "?"


# Seuils du récap. « Critique » : il faut agir maintenant ; « À surveiller » : ça le
# deviendra si personne ne bouge.
PAGE_DESTAFF_URL = "https://app.notion.com/p/3f1b91c4eed18195bdc4d940c64a7b39"
PAGE_CONTRIBUER_URL = "https://app.notion.com/p/3b3b91c4eed18151bde4fb6455fdcb24"
DECISION_CRITIQUE_JOURS = 5  # destaff sans Go/No-go depuis
DEBUT_PROCHE_JOURS = 2  # destaff sans décision qui commence dans
TRACKING_CRITIQUE_JOURS = 7  # terminé ou intercontrat lancé sans aucun tracking depuis
INTERCONTRAT_LONG_JOURS = 30
PREVALIDATION_CRITIQUE_JOURS = 14
SANS_OWNER_CRITIQUE_JOURS = 20
CANDIDATURE_SANS_REPONSE_JOURS = 7


def nouvelle_page_recap():
    return {"critique": [], "surveiller": [], "nouveau": []}


def analyser_destaffs(token, database_id, aujourdhui):
    depuis = date.fromordinal(aujourdhui.toordinal() - RECAP_FENETRE_JOURS)
    r = nouvelle_page_recap()
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        nom = titre_page(props)
        buster = nom_createur(props.get("Buster"))
        situation = nom_select(props.get(DESTAFF_SITUATION)) or "?"
        sigle = "IC" if situation == "Intercontrat" else "Destaff"
        statut = nom_select(props.get(DESTAFF_STATUT))
        debut = date_debut(props.get(DESTAFF_DEBUT))
        fin = date_debut(props.get(DESTAFF_FIN))
        jours = valeur_nombre(props.get("Nombre de jours"))
        url = page["url"]
        libelle = f"[{sigle}] {nom} — {buster}"
        age = (aujourdhui - cree_le(page)).days

        if cree_le(page) >= depuis:
            r["nouveau"].append((libelle, f"{jours:g} j, du {jour_fr(debut)} au {jour_fr(fin)}, statut {statut or '?'}", url))

        if situation == "Destaff" and statut == "Demande":
            partner = noms_personnes(props.get("Partner responsable")) or "partner non renseigné"
            if debut is not None and (debut - aujourdhui).days <= DEBUT_PROCHE_JOURS:
                quand = "a déjà commencé" if debut <= aujourdhui else f"commence le {jour_fr(debut)}"
                r["critique"].append((libelle, f"pas de décision de {partner} et le destaff {quand}", url))
            elif age >= DECISION_CRITIQUE_JOURS:
                r["critique"].append((libelle, f"pas de décision de {partner} depuis {age} j", url))
            else:
                r["surveiller"].append((libelle, f"en attente de décision de {partner} depuis {age} j", url))

        sans_avancement = not a_une_relation(props.get(DESTAFF_JOURNAL))
        if sans_avancement and statut == "Terminé":
            termine = date_debut(props.get(DESTAFF_TERMINE_LE)) or (fin and date.fromordinal(fin.toordinal() + 1))
            ecart = (aujourdhui - termine).days if termine else None
            cible = "critique" if ecart is None or ecart >= TRACKING_CRITIQUE_JOURS else "surveiller"
            r[cible].append((libelle, f"terminé{f' depuis {ecart} j' if ecart is not None else ''}, aucun tracking", url))
        if situation == "Intercontrat" and statut == "En cours" and debut is not None:
            ecart = (aujourdhui - debut).days
            if sans_avancement and ecart >= TRACKING_CRITIQUE_JOURS:
                r["critique"].append((libelle, f"en intercontrat depuis {ecart} j, aucun tracking", url))
            elif sans_avancement and ecart >= SUIVI_INTERCONTRAT_JOURS:
                r["surveiller"].append((libelle, f"en intercontrat depuis {ecart} j, aucun tracking", url))
            elif ecart >= INTERCONTRAT_LONG_JOURS:
                r["surveiller"].append((libelle, f"en intercontrat depuis {ecart} j{'' if fin else ', sans date de fin'}", url))

    for page in pages_de_base(token, SYNTHESE_DB_ID):
        props = page["properties"]
        quota = valeur_nombre(props.get("Quota destaff (j)"))
        consomme = valeur_nombre(props.get("Jours destaff"))
        libelle = f"[Quota] {titre_page(props)}"
        if quota and consomme > quota:
            r["critique"].append((libelle, f"quota dépassé : {consomme:g} j sur {quota:g}", page["url"]))
        elif quota and consomme * 100 >= quota * QUOTA_ALERTE_POURCENT:
            r["surveiller"].append((libelle, f"{consomme:g} j sur {quota:g} ({round(consomme * 100 / quota)} %)", page["url"]))
        elif not quota and consomme and "Bronze" in grade_synthese(props):
            # Décision du 2026-10-12 : un Bronze n'a aucun jour de destaff.
            r["critique"].append((libelle, f"Bronze : {consomme:g} j de destaff, hors quota (0 j)", page["url"]))
        elif not quota and consomme:
            r["surveiller"].append((libelle, f"{consomme:g} j de destaff, grade non renseigné", page["url"]))
    return r


def grade_synthese(props):
    """Le grade de la fiche annuaire, remonté par le rollup « Grade » (ex. « Silver 3 »)."""
    noms = []
    for item in ((props.get("Grade") or {}).get("rollup") or {}).get("array", []):
        valeur = item.get(item.get("type")) or {}
        if isinstance(valeur, dict) and valeur.get("name"):
            noms.append(valeur["name"])
        elif isinstance(valeur, list):
            noms += [v.get("name", "") for v in valeur if isinstance(v, dict)]
    return " ".join(noms)


def analyser_projets(token, database_id, candidatures_db, aujourdhui):
    depuis = date.fromordinal(aujourdhui.toordinal() - RECAP_FENETRE_JOURS)
    r = nouvelle_page_recap()
    noms = {}
    for page in pages_de_base(token, database_id):
        props = page["properties"]
        nom = titre_de(props) or "(sans titre)"
        noms[sans_tirets(page["id"])] = nom
        etat = nom_select(props.get("État"))
        url = page["url"]
        libelle = f"[Projet] {nom}"

        if cree_le(page) >= depuis:
            r["nouveau"].append((libelle, f"proposé par {nom_createur(props.get('Créé par'))}, {etat}", url))

        if etat == "Pré-validation" and est_initiative(props):
            r["critique"].append((libelle, "initiative restée en Pré-validation : l'automatisation « Avancement déclaré » n'a pas réglé l'État", url))
        elif etat == "Pré-validation":
            entree = date_debut(props.get(PROP_PREVALIDATION_DEPUIS)) or cree_le(page)
            age = (aujourdhui - entree).days
            if nom_select(props.get("Décision")) == "No-go" and not texte_riche(props.get(PROP_MOTIF_REJET)):
                r["critique"].append((libelle, "No-go posé mais motif de rejet vide : le rejet n'est pas appliqué", url))
            elif age >= PREVALIDATION_CRITIQUE_JOURS:
                r["critique"].append((libelle, f"en pré-validation depuis {age} j, sans décision", url))
            elif age >= RAPPEL_PREVALIDATION_JOURS:
                r["surveiller"].append((libelle, f"en pré-validation depuis {age} j", url))

        if etat == "Publication" and not a_une_relation(props.get(PROP_OWNER)):
            publie = date_debut(props.get(PROP_PUBLICATION))
            age = (aujourdhui - publie).days if publie else None
            if age is not None and age >= SANS_OWNER_CRITIQUE_JOURS:
                r["critique"].append((libelle, f"publié depuis {age} j, toujours sans owner", url))
            elif age is not None and age >= RELANCE_APRES_JOURS:
                r["surveiller"].append((libelle, f"publié depuis {age} j, sans owner", url))

        if etat in ETATS_SUIVI_ATTENDU and not (props.get(PROP_SUIVI) or {}).get("url"):
            demande = date_debut(props.get(PROP_SUIVI_DEMANDE))
            if demande and (aujourdhui - demande).days >= SUIVI_RELANCE_JOURS:
                r["critique"].append((libelle, f"owner sans page de suivi, demandée il y a {(aujourdhui - demande).days} j", url))

    if candidatures_db:
        for page in pages_de_base(token, candidatures_db):
            props = page["properties"]
            statut = nom_select(props.get("Statut"))
            projets = ", ".join(noms.get(sans_tirets(l.get("id")), "?") for l in relation_projet(props)) or "?"
            candidat = nom_createur(props.get("Créé par")) or "?"
            libelle = f"[Candidature] {candidat} → {projets}"
            age = (aujourdhui - cree_le(page)).days
            if statut == "Intéressé" and age >= CANDIDATURE_SANS_REPONSE_JOURS:
                r["surveiller"].append((libelle, f"sans réponse depuis {age} j", page["url"]))
            if cree_le(page) >= depuis and statut not in STATUTS_IGNORES:
                r["nouveau"].append((libelle, f"statut {statut or '?'}", page["url"]))
    return r


RUBRIQUES = [
    ("critique", "🔴 Critique : à traiter maintenant"),
    ("surveiller", "🟠 À surveiller"),
    ("nouveau", "🆕 Nouveau cette semaine"),
]


def resume_texte(groupes):
    """`groupes` : [(titre de page, url de la page, {rubrique: [(libellé, raison, url)]})]."""
    lignes = []
    for page_titre, page_url, r in groupes:
        lignes += [f"━━ {page_titre} ━━", f"Page : {page_url}", ""]
        if not r["critique"] and not r["surveiller"]:
            lignes += ["✅ Rien de critique ni à surveiller.", ""]
        for cle, titre in RUBRIQUES:
            if not r[cle]:
                continue
            lignes.append(f"{titre} ({len(r[cle])})")
            for libelle, raison, url in r[cle]:
                lignes += [f"   • {libelle} : {raison}", f"     {url}"]
            lignes.append("")
    return "\n".join(lignes).strip()


def blocs_texte(texte):
    return [
        {"type": "text", "text": {"content": texte[i:i + NOTION_MAX_TEXTE]}}
        for i in range(0, len(texte), NOTION_MAX_TEXTE)
    ][:100]


def _texte(contenu, url=None, gras=False, couleur=None):
    t = {"type": "text", "text": {"content": contenu[:NOTION_MAX_TEXTE]}}
    if url:
        t["text"]["link"] = {"url": url}
    annotations = {}
    if gras:
        annotations["bold"] = True
    if couleur:
        annotations["color"] = couleur
    if annotations:
        t["annotations"] = annotations
    return t


def contenu_page(groupes):
    blocs = []
    for page_titre, page_url, r in groupes:
        blocs.append({"object": "block", "type": "heading_2", "heading_2": {"rich_text": [_texte(page_titre, page_url)]}})
        if not r["critique"] and not r["surveiller"]:
            blocs.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": [_texte("✅ Rien de critique ni à surveiller.", couleur="gray")]}})
        for cle, titre in RUBRIQUES:
            if not r[cle]:
                continue
            blocs.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": [_texte(f"{titre} ({len(r[cle])})")]}})
            for libelle, raison, url in r[cle]:
                blocs.append({"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": [_texte(libelle, url, gras=True), _texte(f" : {raison}")]}})
    return blocs[:100]


def ecrire_recap_hebdo(token, database_id, candidatures_db, destaff_db, aujourdhui):
    """Crée la page de récap de la semaine si elle n'existe pas encore. Retourne True si créée."""
    cle = cle_semaine(aujourdhui)
    existantes = pages_de_base(token, RECAP_DB_ID, {"filter": {"property": RECAP_CLE, "rich_text": {"equals": cle}}})
    if existantes:
        print(f"  récap {cle} déjà écrit")
        return False
    groupes = []
    if destaff_db:
        groupes.append(("🧭 DESTAFF ET INTERCONTRAT", PAGE_DESTAFF_URL, analyser_destaffs(token, destaff_db, aujourdhui)))
    groupes.append(("🙋 CONTRIBUER À CB (projets internes)", PAGE_CONTRIBUER_URL, analyser_projets(token, database_id, candidatures_db, aujourdhui)))
    resume = resume_texte(groupes)
    titre = f"Semaine du {aujourdhui.strftime('%d/%m/%Y')}"
    if DRY_RUN:
        print(f"    [dry-run] créerait le récap « {titre} » :\n{resume}\n")
        return True
    page = notion_request("POST", "/pages", token, {
        "parent": {"database_id": RECAP_DB_ID},
        "icon": {"type": "emoji", "emoji": "📋"},
        "properties": {
            "Semaine": {"title": [{"type": "text", "text": {"content": titre}}]},
            RECAP_CLE: {"rich_text": [{"type": "text", "text": {"content": cle}}]},
            RECAP_RESUME: {"rich_text": blocs_texte(resume)},
        },
        "children": contenu_page(groupes),
    })
    ecrire_date(token, page["id"], RECAP_ENVOYE_LE, aujourdhui)
    print(f"  → récap {cle} écrit")
    return True


def personnes(prop):
    """[(id, nom)] d'une propriété personne, dans l'ordre."""
    return [(p["id"], p.get("name") or p["id"][:8]) for p in (prop or {}).get("people") or []]


def date_brute(prop):
    """Le `start` d'une propriété date, tel quel (date ou date-heure), ou None."""
    valeur = (prop or {}).get("date")
    return valeur.get("start") if valeur else None


def semestres_par_debut(token):
    """[(début, id, titre, statut)] triés par début : un semestre court jusqu'au suivant."""
    semestres = []
    for page in pages_de_base(token, SEMESTRES_DB_ID):
        props = page["properties"]
        debut = date_debut(props.get(SEMESTRE_DEBUT))
        if debut:
            semestres.append((debut, page["id"], titre_de(props), nom_select(props.get(SEMESTRE_STATUT))))
    return sorted(semestres)


def semestre_de(jour, semestres):
    """Le semestre (id, titre, statut) qui contient `jour`, ou None."""
    trouve = None
    for debut, page_id, titre, statut in semestres:
        if debut <= jour:
            trouve = (page_id, titre, statut)
    return trouve


def index_annuaire(token):
    """Ce que le registre doit savoir de l'annuaire.

    Retourne ({compte: id de fiche}, {comptes managers d'au moins un Buster},
    {compte d'un Buster: comptes de ses managers}).
    """
    fiches, managers, managers_de = {}, set(), {}
    for page in pages_de_base(token, ANNUAIRE_DB_ID):
        props = page["properties"]
        ses_managers = {compte for compte, _ in personnes(props.get(ANNUAIRE_MANAGER))}
        for compte, _ in personnes(props.get(ANNUAIRE_PERSONNE)):
            fiches.setdefault(compte, page["id"])
            managers_de.setdefault(compte, set()).update(ses_managers)
        managers |= ses_managers
    return fiches, managers, managers_de


def ecarts_registre(ligne, source, semestres, comparer_auteurs=True):
    """Ce qui diffère entre une ligne du registre et son envoi.

    Retourne (proprietes_a_ecrire, constats) : `constats` décrit chaque écart en clair,
    pour le log et pour la note au comité. Un champ vidé dans la source n'est jamais
    recopié : on ne fait pas disparaître une date ou un auteur du registre.
    `comparer_auteurs` est faux pour une contribution éclatée en une ligne par personne.
    """
    a_ecrire, constats = {}, []

    date_src = date_brute(source.get(SOURCE_DATE))
    date_reg = date_brute(ligne.get(REG_DATE))
    if date_src and (date_reg or "")[:10] != date_src[:10]:
        a_ecrire[REG_DATE] = {"date": {"start": date_src}}
        constats.append(f"date {(date_reg or 'vide')[:10]} → {date_src[:10]}")
        nouveau = semestre_de(date.fromisoformat(date_src[:10]), semestres)
        actuels = [r["id"] for r in (ligne.get(REG_SEMESTRE) or {}).get("relation") or []]
        if nouveau and [sans_tirets(i) for i in actuels] != [sans_tirets(nouveau[0])]:
            a_ecrire[REG_SEMESTRE] = {"relation": [{"id": nouveau[0]}]}
            constats.append(f"semestre → {nouveau[1]}")

    auteurs_src = personnes(source.get(SOURCE_AUTEUR))
    auteurs_reg = personnes(ligne.get(REG_AUTEUR))
    if comparer_auteurs and auteurs_src and {a for a, _ in auteurs_src} != {a for a, _ in auteurs_reg}:
        a_ecrire[REG_AUTEUR] = {"people": [{"id": a} for a, _ in auteurs_src]}
        avant = ", ".join(n for _, n in auteurs_reg) or "aucun"
        apres = ", ".join(n for _, n in auteurs_src)
        constats.append(f"auteurs {avant} → {apres}")

    return a_ecrire, constats


def semestres_touches(ligne, a_ecrire, semestres):
    """Statuts des semestres concernés : l'actuel de la ligne et celui où elle irait."""
    ids = [sans_tirets(r["id"]) for r in (ligne.get(REG_SEMESTRE) or {}).get("relation") or []]
    ids += [sans_tirets(r["id"]) for r in (a_ecrire.get(REG_SEMESTRE) or {}).get("relation") or []]
    return {statut for _, page_id, _, statut in semestres if sans_tirets(page_id) in ids}


def noter_au_comite(token, page_id, ligne, note):
    """Ajoute `note` à la fin du Commentaire comité, sans toucher au texte déjà là.

    Rien n'est écrit si la même note y figure déjà : le job repasse toutes les deux
    heures, il ne doit pas la répéter.
    """
    existant = (ligne.get(REG_COMMENTAIRE) or {}).get("rich_text") or []
    if note in "".join(t.get("plain_text", "") for t in existant):
        return False
    separateur = "\n" if existant else ""
    texte = existant + [{"type": "text", "text": {"content": f"{separateur}{note}"}}]
    ecrire_proprietes(token, page_id, {REG_COMMENTAIRE: {"rich_text": texte}}, f"note au comité : {note}")
    return True


def completer_fiches(token, lignes, fiches, managers):
    """Relie à l'annuaire les lignes ouvertes qui ne le sont pas encore. Retourne leur nombre.

    Les automatisations Notion créent la ligne avec le compte de l'auteur, mais ne savent pas
    retrouver sa fiche. Sans elle, « Auteur manager » reste décoché et une VT de manager,
    exclue de la prime, n'est pas signalée au comité.
    """
    completees = 0
    for page, _ in lignes:
        ligne = page["properties"]
        comptes = [c for c, _ in personnes(ligne.get(REG_AUTEUR))]
        if not comptes or (ligne.get(REG_FICHE) or {}).get("relation"):
            continue
        if nom_select(ligne.get(REG_VALIDATION)) in VALIDATIONS_FIGEES:
            continue
        nom = titre_de(ligne)
        liees = list(dict.fromkeys(fiches[c] for c in comptes if c in fiches))
        if not liees:
            print(f"  ! pas de fiche annuaire pour l'auteur de : {nom}")
            continue
        a_ecrire = {REG_FICHE: {"relation": [{"id": f} for f in liees]}}
        # On coche, on ne décoche jamais : la case a pu être cochée à la main par le comité.
        if any(c in managers for c in comptes):
            a_ecrire[REG_MANAGER] = {"checkbox": True}
        ecrire_proprietes(token, page["id"], a_ecrire, " et ".join(f"« {k} »" for k in a_ecrire))
        completees += 1
        print(f"  → fiche annuaire reliée : {nom}")
    return completees


def manage_par_auteur(auteurs, coaches, managers_de):
    """« Oui » si un Buster coaché a l'un des auteurs pour manager, « Non » sinon.

    « À vérifier » quand l'annuaire ne permet pas de conclure : Buster coaché non
    renseigné, ou sans fiche.
    """
    if not coaches or any(c not in managers_de for c in coaches):
        return MANAGE_A_VERIFIER
    return "Oui" if any(managers_de[c] & set(auteurs) for c in coaches) else "Non"


def completer_manage(token, lignes, coachings, managers_de):
    """Remplit « Managé par l'auteur ? » sur les coachings ouverts pas encore tranchés. Retourne leur nombre."""
    completees = 0
    for page, liens in lignes:
        ligne = page["properties"]
        sources = [s for relation, s in liens if relation == REG_SOURCE_COACHING]
        actuel = nom_select(ligne.get(REG_MANAGE))
        if len(liens) != 1 or not sources or actuel not in (None, "", MANAGE_A_VERIFIER):
            continue
        if nom_select(ligne.get(REG_VALIDATION)) in VALIDATIONS_FIGEES:
            continue
        envoi = coachings.get(sources[0])
        auteurs = [c for c, _ in personnes(ligne.get(REG_AUTEUR))]
        if envoi is None or not auteurs:
            continue
        coaches = [c for c, _ in personnes(envoi["properties"].get(COACHING_COACHE))]
        valeur = manage_par_auteur(auteurs, coaches, managers_de)
        if valeur == actuel:
            continue  # déjà « À vérifier » et toujours impossible à conclure
        ecrire_proprietes(token, page["id"], {REG_MANAGE: {"select": {"name": valeur}}},
                          f"« {REG_MANAGE} » = {valeur}")
        completees += 1
        print(f"  → managé par l'auteur : {valeur} : {titre_de(ligne)}")
    return completees


def synchroniser_registre(token):
    """Reporte dans le registre les modifications faites par les Busters sur leurs envois."""
    compteurs = {"synchronisée": 0, "signalée": 0, "reliée": 0, "managé": 0}
    semestres = semestres_par_debut(token)
    fiches, managers, managers_de = index_annuaire(token)

    envois = {}
    for relation, base in REGISTRE_SOURCES.items():
        try:
            envois[relation] = {sans_tirets(p["id"]): p for p in pages_de_base(token, base)}
        except RuntimeError as erreur:
            # Sans la base, impossible de distinguer un envoi supprimé d'un envoi
            # inaccessible : on laisse ces lignes de côté plutôt que d'alerter à tort.
            print(f"  ! {relation} illisible, ses lignes ne sont pas synchronisées : {erreur}")

    lignes = []
    for page in pages_de_base(token, REGISTRE_DB_ID):
        liens = [
            (relation, sans_tirets(r["id"]))
            for relation in REGISTRE_SOURCES
            for r in (page["properties"].get(relation) or {}).get("relation") or []
        ]
        lignes.append((page, liens))
    # Une contribution à plusieurs a pu être éclatée en une ligne par personne (reprise du
    # 2026-12-01) : chaque ligne porte alors un seul des auteurs de l'envoi. Y recopier les
    # auteurs de l'envoi compterait plusieurs fois les mêmes personnes.
    nb_lignes = {}
    for _, liens in lignes:
        for lien in liens:
            nb_lignes[lien] = nb_lignes.get(lien, 0) + 1

    compteurs["reliée"] = completer_fiches(token, lignes, fiches, managers)
    if REG_SOURCE_COACHING in envois:
        compteurs["managé"] = completer_manage(token, lignes, envois[REG_SOURCE_COACHING], managers_de)

    for page, liens in lignes:
        ligne = page["properties"]
        nom = titre_de(ligne)
        if len(liens) != 1 or liens[0][0] not in envois:
            continue  # pas de source (reprise Excel, projet, Klif), ou plusieurs : à la main
        relation, source_id = liens[0]
        validation = nom_select(ligne.get(REG_VALIDATION))
        envoi = envois[relation].get(sans_tirets(source_id))

        if envoi is None:
            if validation != "Refusée" and noter_au_comite(
                token, page["id"], ligne, "⚠️ Envoi source supprimé par son auteur."
            ):
                compteurs["signalée"] += 1
                print(f"  ⚠ envoi source supprimé : {nom}")
            continue

        a_ecrire, constats = ecarts_registre(
            ligne, envoi["properties"], semestres, comparer_auteurs=nb_lignes[liens[0]] == 1
        )
        if not a_ecrire:
            continue

        if validation in VALIDATIONS_FIGEES or SEMESTRE_CLOTURE in semestres_touches(ligne, a_ecrire, semestres):
            raison = f"ligne {validation}" if validation in VALIDATIONS_FIGEES else "semestre clôturé"
            note = f"⚠️ Envoi modifié après coup ({raison}), non reporté : " + " ; ".join(constats) + "."
            if noter_au_comite(token, page["id"], ligne, note):
                compteurs["signalée"] += 1
                print(f"  ⚠ {nom} : {' ; '.join(constats)} ({raison})")
            continue

        if REG_AUTEUR in a_ecrire:
            comptes = [p["id"] for p in a_ecrire[REG_AUTEUR]["people"]]
            liees = [fiches[c] for c in comptes if c in fiches]
            a_ecrire[REG_FICHE] = {"relation": [{"id": f} for f in dict.fromkeys(liees)]}
            a_ecrire[REG_MANAGER] = {"checkbox": any(c in managers for c in comptes)}
            for compte in comptes:
                if compte not in fiches:
                    print(f"  ! pas de fiche annuaire pour un auteur de : {nom}")
        ecrire_proprietes(token, page["id"], a_ecrire, " et ".join(f"« {k} »" for k in a_ecrire))
        compteurs["synchronisée"] += 1
        print(f"  → {nom} : {' ; '.join(constats)}")
    return compteurs


def main():
    token = env("NOTION_TOKEN")
    database_id = env("NOTION_DATABASE_ID")
    # Le channel des Busters a remplacé l'ancien channel dédié le 2026-10-09 ; un secret
    # vide vaut absent (GitHub passe "" pour un secret supprimé).
    webhook_url = os.environ.get("DISCORD_WEBHOOK_ANNONCES_URL") or os.environ.get(
        "DISCORD_WEBHOOK_URL"
    )
    if not webhook_url:
        raise ConfigError(
            "variable d'environnement manquante : DISCORD_WEBHOOK_ANNONCES_URL"
        )
    candidatures_db = os.environ.get("NOTION_CANDIDATURES_DB_ID")
    webhook_prevalidation = os.environ.get("DISCORD_WEBHOOK_PREVALIDATION_URL")
    aujourdhui = date.today()

    if DRY_RUN:
        print("DRY_RUN actif : rien ne sera posté ni écrit dans Notion.\n")

    if candidatures_db:
        index = index_candidatures(token, candidatures_db)
        print(f"{sum(index.values())} candidature(s) hors brouillon, sur {len(index)} besoin(s)")
    else:
        index = None
        print("! NOTION_CANDIDATURES_DB_ID absent : les relances ne citeront pas le nombre de candidatures.")

    # Avant les annonces : un besoin dont l'owner vient d'être choisi quitte Publication.
    # Comme l'annuaire et le bilan destaff, l'id a une valeur par défaut : le secret GitHub
    # n'avait jamais été créé et la recopie des liens ne tournait pas en prod.
    suivi_db = os.environ.get("NOTION_SUIVI_BESOINS_DB_ID") or SUIVI_DECLARATIONS_DB_ID
    print("Owners et pages de suivi")
    if suivi_db:
        print(f"  {recopier_declarations_suivi(token, suivi_db)} lien(s) de suivi recopié(s)")
    else:
        print("  ! NOTION_SUIVI_BESOINS_DB_ID absent : liens déclarés par les owners non recopiés.")
    o = suivre_owners(token, database_id, aujourdhui)
    print(f"  {o['compte']} compte(s) d'owner renseigné(s), {o['cadrage']} passage(s) en Cadrage, {o['demande']} demande(s) de page de suivi")
    print(f"  {recopier_comptes_contributeurs(token, database_id)} projet(s) aux comptes de contributeurs mis à jour\n")

    pages = besoins_dans_etat(token, database_id, "Publication")
    print(f"{len(pages)} besoin(s) en État = Publication")

    annonces = relances = 0
    for page in pages:
        nb = None if index is None else index.get(sans_tirets(page["id"]), 0)
        resultat = traiter(page, token, webhook_url, aujourdhui, nb)
        if resultat == "annonce":
            annonces += 1
        elif resultat == "relance":
            relances += 1

    print("\nInitiatives en cours")
    initiatives = annoncer_initiatives(token, database_id, webhook_url)
    print(f"  {initiatives} initiative(s) annoncée(s)")

    # Après les initiatives : une initiative annoncée à l'instant reçoit sa date d'appel
    # dès ce passage.
    print("\nAppels à contributeurs")
    ap = appeler_contributeurs(token, database_id, webhook_url, aujourdhui)
    print(f"  {ap['appel']} appel(s), {ap['relance']} relance(s)")

    if webhook_prevalidation:
        rappels = rappeler_prevalidations(token, database_id, webhook_prevalidation, aujourdhui)
    else:
        rappels = 0
        print("! DISCORD_WEBHOOK_PREVALIDATION_URL absent : rappels de pré-validation désactivés.")

    print("\nNo-go à appliquer")
    nogos = appliquer_nogos(token, database_id)
    print(f"  {nogos} besoin(s) passé(s) en Rejeté")

    destaff_db = os.environ.get("NOTION_DESTAFF_DB_ID")
    if destaff_db:
        print("\nDemandes de destaff et d'intercontrat")
        c = avancer_destaffs(token, destaff_db, aujourdhui)
        print(f"  {c['refusé']} refusée(s), {c['en cours']} passée(s) en cours, {c['suivi']} rappel(s) de suivi, {c['terminé']} terminée(s), {c['relance']} relance(s) de bilan")
        print(f"  {relier_fiches_buster(token, destaff_db)} demande(s) reliée(s) à leur Buster")
    else:
        print("! NOTION_DESTAFF_DB_ID absent : demandes de destaff non traitées.")

    print("\nRegistre prime : report des envois modifiés")
    try:
        r = synchroniser_registre(token)
        print(f"  {r['synchronisée']} ligne(s) resynchronisée(s), {r['signalée']} signalée(s) au comité, "
              f"{r['reliée']} reliée(s) à l'annuaire, {r['managé']} coaching(s) renseigné(s) en « managé par l'auteur »")
    except RuntimeError as erreur:
        # Un échec ici (base non partagée avec l'intégration…) ne doit pas priver
        # les Busters du récap hebdo qui suit.
        print(f"  ! synchronisation du registre impossible : {erreur}")

    print("\nRécap hebdomadaire")
    ecrire_recap_hebdo(token, database_id, candidatures_db, destaff_db, aujourdhui)

    print(f"\nTerminé : {annonces} annonce(s), {initiatives} initiative(s) annoncée(s), {relances} relance(s), {ap['appel']} appel(s) et {ap['relance']} relance(s) à contributeurs, {rappels} rappel(s) de pré-validation.")


if __name__ == "__main__":
    try:
        main()
    except ConfigError as error:
        print(f"Configuration incomplète : {error}", file=sys.stderr)
        sys.exit(2)
    except Exception as error:  # noqa: BLE001 — on veut un exit code parlant pour Actions
        print(f"Échec : {error}", file=sys.stderr)
        sys.exit(1)
