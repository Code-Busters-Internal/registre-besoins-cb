#!/usr/bin/env python3
"""Maintenance de Notion : ce que les automatisations Notion ne savent pas faire.

Ne poste rien sur Discord et n'envoie aucun mail : il recopie et relie des données,
pour que les vues, les formules et les automatisations Notion aient ce qu'il leur faut.
  - projets : recopie les liens de suivi déclarés par les owners, et les comptes Notion
    des contributeurs (pour la vue « 🌟 Mon impact ») ;
  - destaff : relie chaque demande à la fiche annuaire de son Buster et à sa synthèse ;
  - registre prime : reporte les envois modifiés (date, auteurs, semestre), relie la
    fiche annuaire des auteurs, coche « Auteur manager » et déduit « Managé par
    l'auteur ? » des coachings.

Tourne avant notifier.py dans le même workflow : le passage en Cadrage et la demande
de page de suivi s'appuient sur les liens recopiés ici.

Variables d'environnement :
  NOTION_TOKEN                token d'une intégration interne Notion
  NOTION_DATABASE_ID          id de la base des projets
  NOTION_SUIVI_BESOINS_DB_ID  id de « Pages de suivi des projets » (valeur par défaut)
  NOTION_DESTAFF_DB_ID        id de « Demandes de destaff et d'intercontrat » ;
                              optionnel, son absence désactive seulement ce volet
  DRY_RUN                     à 1, affiche ce qui serait écrit sans rien écrire
"""

import os
import sys
from datetime import date

from notion import (
    ANNUAIRE_PERSONNE,
    ConfigError,
    DRY_RUN,
    PROP_SUIVI,
    SYNTHESE_DB_ID,
    a_une_relation,
    cocher,
    compte_owner,
    date_brute,
    date_debut,
    ecrire_proprietes,
    env,
    nom_select,
    notion_request,
    pages_de_base,
    personnes,
    relation_projet,
    sans_tirets,
    texte_titre,
    titre_de,
    titre_page,
)


# Le grade du Buster, et donc son quota annuel de destaff, vit dans sa fiche annuaire.
# Notion ne sait pas relier une page à la fiche de son créateur : le job retrouve la
# fiche dont `Person` est le créateur de la demande et la pose dans `Fiche Buster`.
DESTAFF_FICHE = "Fiche Buster"
ANNUAIRE_DB_ID = "2a2b91c4eed181178483d7a728caf8b6"  # « BDD Annuaire Busters »
DESTAFF_SYNTHESE = "Synthèse Buster"
SYNTHESE_FICHE = "Fiche Buster"
# Contributeurs d'un projet (2026-10-08) : `Contributeurs` est une relation vers l'annuaire,
# or la vue « 🌟 Mon impact » filtre sur « moi », ce qu'une relation ne permet pas. Le job
# recopie donc leurs comptes Notion (propriété `Person` des fiches) dans `Contributeurs (comptes)`.
PROP_CONTRIBUTEURS_LIES = "Contributeurs"
PROP_CONTRIBUTEURS_COMPTES = "Contributeurs (comptes)"
# Base « Pages de suivi des besoins », alimentée par le formulaire « Déclarer la page de
# suivi » : un owner n'a qu'un accès en lecture à la base des besoins, il déclare donc
# son lien ici et le job le recopie dans la colonne `Suivi` du besoin.
SUIVI_DECLARATIONS_DB_ID = "8ecc3c43d7354082a87b485b1961c058"  # « Pages de suivi des projets »
DECLARATION_LIEN = "Lien"
DECLARATION_RECOPIE = "Recopié"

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
    """« Oui » si tous les Busters coachés ont l'un des auteurs pour manager, « Non »
    si aucun ne l'a.

    « À vérifier » quand l'annuaire ne permet pas de conclure : Buster coaché non
    renseigné ou sans fiche, ou coachés managés en partie seulement par un auteur
    (atelier ouvert à son équipe et à d'autres) : c'est au comité de trancher.
    """
    if not coaches or any(c not in managers_de for c in coaches):
        return MANAGE_A_VERIFIER
    manages = [bool(managers_de[c] & set(auteurs)) for c in coaches]
    if all(manages):
        return "Oui"
    return "Non" if not any(manages) else MANAGE_A_VERIFIER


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
    aujourdhui = date.today()

    if DRY_RUN:
        print("DRY_RUN actif : rien ne sera écrit dans Notion.\n")

    # L'id a une valeur par défaut : le secret GitHub n'avait jamais été créé et la
    # recopie des liens ne tournait pas en prod.
    suivi_db = os.environ.get("NOTION_SUIVI_BESOINS_DB_ID") or SUIVI_DECLARATIONS_DB_ID
    print("Projets : liens de suivi et comptes des contributeurs")
    print(f"  {recopier_declarations_suivi(token, suivi_db)} lien(s) de suivi recopié(s)")
    print(f"  {recopier_comptes_contributeurs(token, database_id)} projet(s) aux comptes de contributeurs mis à jour")

    destaff_db = os.environ.get("NOTION_DESTAFF_DB_ID")
    if destaff_db:
        print("\nDemandes de destaff et d'intercontrat")
        print(f"  {relier_fiches_buster(token, destaff_db)} demande(s) reliée(s) à leur Buster")
    else:
        print("! NOTION_DESTAFF_DB_ID absent : demandes de destaff non reliées.")

    print("\nRegistre prime : report des envois modifiés")
    r = synchroniser_registre(token)
    print(f"  {r['synchronisée']} ligne(s) resynchronisée(s), {r['signalée']} signalée(s) au comité, "
          f"{r['reliée']} reliée(s) à l'annuaire, {r['managé']} coaching(s) renseigné(s) en « managé par l'auteur »")
    print(f"\nTerminé ({aujourdhui.isoformat()}).")


if __name__ == "__main__":
    try:
        main()
    except ConfigError as error:
        print(f"Configuration incomplète : {error}", file=sys.stderr)
        sys.exit(2)
    except Exception as error:  # noqa: BLE001 — on veut un exit code parlant pour Actions
        print(f"Échec : {error}", file=sys.stderr)
        sys.exit(1)
