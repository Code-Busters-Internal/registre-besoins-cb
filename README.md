# Notifier — Registre des besoins internes CB

> **2026-10-08** : le registre s'appelle désormais **« 🤝 Contribuer à CB »** et un « besoin » devient un **« projet »** (bases, colonnes, formulaires, mails, messages Discord). Le code lit les colonnes renommées (`Le projet en une phrase`, relation `Projet`) avec repli sur l'ancien nom, et le titre des pages quel que soit le nom de la colonne titre (`Titre du projet`). Le reste de ce README garde le mot « besoin » là où il décrit l'historique.

> **Docs** : la spécification fonctionnelle complète est dans [`docs/spec.md`](docs/spec.md). Les scripts Playwright pour éditer ce que l'API Notion ne couvre pas (formulaires, mails d'automatisation, partages) sont dans [`docs/notion-ui/`](docs/notion-ui/README.md).

Poste sur le channel Discord des Busters (`#besoins-internes` jusqu'au 2026-10-09) les besoins internes qui passent en
**Publication**, puis les relance tous les 10 jours tant qu'ils n'ont pas d'**Owner**.
Sur un second channel, il rappelle tous les 5 jours les besoins qui restent en
**Pré-validation**.

Le job **interroge Notion**, il n'expose aucune URL et n'attend aucun appel entrant.
Il est planifié toutes les 2 heures en heures ouvrées via GitHub Actions. GitHub en
saute une large part quand il est chargé : depuis le 2026-08-27, ~2 passages par jour
seulement, à des heures irrégulières, que le cron soit à 2 h, 1 h ou 15 min (constaté le
2026-10-07). Le job étant
idempotent, ça ne fait que retarder un envoi. Pour forcer un passage : Actions →
*Run workflow*, `dry_run` décoché.

## Trois fichiers, deux jobs (2026-12-28)

Le workflow lance deux jobs, l'un après l'autre :

| Fichier | Rôle |
|---|---|
| `maintenance.py` | recopies et liens sans aucun message : registre prime (dates, auteurs, semestre, fiche annuaire, « Auteur manager », « Managé par l'auteur ? »), comptes Notion des contributeurs, liens de suivi déclarés par les owners, fiches annuaire et synthèses des demandes de destaff |
| `notifier.py` | tout ce qui prévient quelqu'un : annonces et relances Discord, initiatives, appels à contributeurs, rappels de pré-validation, No-go, passage en Cadrage et demande de page de suivi, statuts des destaffs (qui déclenchent les mails Notion), récap hebdomadaire |
| `notion.py` | l'accès à l'API Notion et les fonctions de lecture et d'écriture communes aux deux |

La maintenance passe en premier : le passage en Cadrage et la demande de page de suivi
s'appuient sur les liens qu'elle recopie, et le récap sur les fiches destaff qu'elle relie.
Le notifier tourne même si la maintenance échoue : un registre illisible ne doit pas
priver les Busters de leurs annonces ni du récap.

## Pourquoi un job planifié plutôt qu'un webhook Notion

Notion sait envoyer un webhook, mais son corps n'est **pas** façonnable : il émet son
format d'API (`{"data": {"properties": {…}}}`) alors que Discord exige une chaîne à la
racine (`{"content": "…"}`). Vérifié empiriquement le 2026-08-10 en pointant une
automatisation Notion sur une URL de test. Brancher Notion sur Discord imposerait donc
un service intermédiaire pour traduire le JSON — un endpoint public de plus à héberger.
Ce job supprime ce besoin : il lit et il poste.

Contrepartie assumée : l'annonce n'est pas instantanée, elle part au prochain passage du
cron (souvent moins d'une heure, mais sans garantie). Pour un registre qui reçoit quelques besoins par mois, c'est sans
conséquence.

## Idempotence

Aucun état n'est stocké ici. Trois propriétés Notion font mémoire :

| Propriété | Rôle |
|---|---|
| `Annoncé sur Discord` | cochée après l'annonce, empêche de la reposter |
| `Dernière relance Discord` | date de la dernière relance, espace les suivantes de 10 jours |
| `Dernier rappel pré-validation` | date du dernier rappel, espace les suivants de 5 jours |

Le job peut donc tourner en double, échouer et redémarrer sans jamais poster deux fois.
Et l'état reste lisible à l'œil dans la base, sans consulter de logs.

## Comptage des candidatures

La base des besoins n'expose **aucune relation** vers les candidatures : `Besoin` est une
relation à sens unique, portée par la base des candidatures. Aucun rollup ne peut donc
compter les candidats depuis le besoin — un `Nb intéressés` avait été tenté, il renvoyait
`null` en permanence et a été retiré le 2026-08-10. S'y fier aurait fait relancer des
besoins déjà pourvus.

Le job lit donc la base des candidatures et agrège lui-même par besoin. C'est fiable, et
ça permet surtout de **choisir ce qui compte comme candidat** :

| `Statut` | Compte ? | Pourquoi |
|---|---|---|
| `Brouillon` | non | le bouton « Candidater » crée la candidature dans cet état ; une automatisation Notion la bascule en `Intéressé` dès que la `Motivation` est remplie, ce qui fait de ce champ le geste de validation |
| `Décliné` | non | le déposant a refusé ce candidat, donc le besoin cherche toujours quelqu'un — c'est précisément là que la relance sert |
| `Intéressé`, `Retenu` | oui | quelqu'un est sur le coup |

Corollaire à garder en tête : côté vitrine, **le nombre de candidats n'est plus affiché**
aux Busters. Le rétablir demanderait de passer `Besoin` en relation bidirectionnelle, puis
d'ajouter un rollup sur la base des besoins.

## Règles

- **Annonce** : `État = Publication` et `Annoncé sur Discord` décochée.
- **Relance** : `État = Publication`, `Annoncé sur Discord` cochée, **`Owner` vide**,
  `Besoin de contributeurs` différent de `Non`, publié depuis 10 jours ou plus, et
  dernière relance vieille d'au moins 10 jours. Elle se répète **sans limite de durée** :
  renseigner un Owner (ou sortir le besoin de Publication) est la seule façon de
  l'arrêter. Le nombre de candidatures ne décide plus de rien, il ne sert qu'au texte :
  « aucune candidature », ou « N candidature(s), mais toujours pas d'owner désigné ».

- **Rappel de pré-validation** : `État = Pré-validation`, page créée depuis **5 jours ou
  plus**, et dernier rappel vieux d'au moins 5 jours (jours calendaires ; le cron ne
  tournant qu'en semaine, un délai échu le week-end part le lundi). Tous les besoins dus
  partent dans **un seul message** (découpé s'il dépasse la limite Discord), posté sur le
  channel de `DISCORD_WEBHOOK_PREVALIDATION_URL`. Il rappelle que chaque demande s'examine **avec
  son déposant**, puis que le responsable renseigne le champ `Décision`. Il se répète tant que le
  besoin reste en Pré-validation.

  Le point de départ est la **date de création** de la page, parce que le formulaire crée
  tout besoin directement en Pré-validation et que Notion n'expose pas la date d'un
  changement d'état. La date `En pré-validation depuis`, si on la remplit à la main,
  prime sur la date de création : c'est elle qu'on règle pour un besoin *ramené* en
  Pré-validation depuis un autre état, ou pour tester.

`Date de publication` est posée **par le job lui-même**, au premier passage où un besoin
apparaît en Publication sans date. C'est le point de départ du compteur de relance.

Une automatisation Notion avait été envisagée pour ça, mais elle ne remplissait rien en
pratique (constaté le 2026-08-10, la date restait vide au passage en Publication comme en
Cadrage métier). Le job étant le seul consommateur de cette date, il est aussi le mieux
placé pour la poser : un mécanisme de moins à maintenir. Contrepartie : la date est celle
du passage du cron, pas de l'instant exact du changement d'état — sans conséquence pour un
seuil à 10 jours.

## Sortie de Pré-validation : le champ `Décision`

Le validateur ne change pas l'État à la main : il renseigne `Décision`, et deux
automatisations **Notion** (pas ce job) déplacent le besoin dans la seconde. Elles ne
s'appliquent qu'à un besoin en `Pré-validation`.

| `Décision` | Owner renseigné et `Besoin de contributeurs = Non` ? | Nouvel État |
|---|---|---|
| `Go` | oui | `Cadrage` |
| `Go` | non | `Publication` (on y cherche l'owner, relances comprises) |
| `No-go` | — | `Rejeté`, **par ce job**, et seulement si `Motif de rejet` est rempli |

Le No-go est appliqué par le job (`appliquer_nogos`) et non par Notion : les automatisations
Notion n'ont pas de condition « texte non vide », la règle « pas de No-go sans motif »
(2026-10-06) n'y est donc pas exprimable. Le validateur reçoit un rappel Notion tant que le
motif manque ; le passage en `Rejeté` déclenche le mail au déposant.

## Un seul État « Cadrage » (2026-12-15)

`Cadrage métier` et `Cadrage technique` ont fusionné en un seul État **`Cadrage`** : l'option
`Cadrage métier` est renommée dans Notion (les projets gardent leur valeur) et l'option
`Cadrage technique` est retirée. ⚠️ Le job écrit `Cadrage` : la bascule Notion se fait **le
jour du merge**, sinon Notion créerait une option en double à la première écriture.

## Initiatives (`annoncer_initiatives`, 2026-12-15)

Une **initiative** est un projet déjà lancé ou terminé par un Buster, déclaré avec le
formulaire « 🚀 Déclarer une initiative ». Elle n'a pas de Go / No-go : des automatisations
Notion lisent `Avancement déclaré` et posent `Origine = Initiative` et l'État
(`Terminé` ou `En cours d'implémentation`).

| Condition | Effet |
|---|---|
| `Origine = Initiative`, `État = En cours d'implémentation`, `Annoncé sur Discord` décoché | annonce « 🚀 Nouvelle initiative en cours » sur le channel des Busters, puis case cochée. Appel à contribuer seulement si `Besoin de contributeurs = Oui` (vide = Non pour une initiative). Pas de relance. |
| initiative déclarée directement `Terminé` | pas d'annonce |
| initiative (`Origine = Initiative` ou `Avancement déclaré` rempli) en `Pré-validation` | jamais dans le rappel de pré-validation ; signalée **en critique** dans le récap hebdo (l'automatisation n'a pas réglé l'État) |

Une initiative annoncée avec appel à contribuer reçoit ensuite sa date d'appel (voir
ci-dessous), ce qui lui donne droit à la relance unique.

## Appel à contributeurs (`appeler_contributeurs`, 2026-12-15)

La recherche d'**owner** (annonce et relances d'un projet en Publication) et la recherche de
**contributeurs** sont deux appels distincts. Le second porte sur les projets lancés et se
pilote avec le champ `Besoin de contributeurs` (vide = Oui pour une proposition, Non pour
une initiative) ; il ne crée pas d'État supplémentaire.

| Condition (État `Cadrage` ou `En cours d'implémentation`, `Besoin de contributeurs` = Oui) | Effet |
|---|---|
| proposition avec Owner, `Appel contributeurs le` vide | message « 🙌 On cherche des contributeurs » sur le channel des Busters, date posée |
| initiative déjà annoncée, `Appel contributeurs le` vide | date posée sans message (l'annonce contenait l'appel) |
| `Appel contributeurs le` ≥ 21 jours, `Relance contributeurs le` vide | **une seule** relance « ⏰ Toujours besoin de renfort », date posée |
| `Relance contributeurs le` remplie | plus rien |
| `Besoin de contributeurs` = Non | rien : l'owner l'y passe quand son équipe est complète |

Le champ est modifiable par tous les Busters (comme le reste de la base) : le pire cas est
un appel de trop ou manqué, visible dans l'historique de la page.

## Owner et page de suivi (`suivre_owners`, `recopier_declarations_suivi`)

C'est le **validateur** qui choisit l'`Owner` d'un besoin ; l'owner choisit ensuite les
contributeurs. `Owner` est une relation vers l'annuaire, inutilisable comme destinataire
d'une automatisation Notion : le job recopie le compte Notion de l'owner (propriété
`Person` de sa fiche annuaire) dans `Owner (compte)`.

| Condition | Écriture |
|---|---|
| `Owner` renseigné, `Owner (compte)` différent | `Owner (compte)` = compte de l'owner |
| `Owner` renseigné et `État = Publication` | `État = Cadrage` (le Go le fait déjà directement si l'owner est choisi avant) |
| Cadrage ou En cours d'implémentation, `Suivi` vide, dernière demande ≥ 7 j | `Suivi demandé le` = aujourd'hui → mail Notion à l'owner |
| Ligne non recopiée dans « Pages de suivi des projets » | `Suivi` du projet = lien déclaré, ligne cochée `Recopié` |
| `Contributeurs (comptes)` différent des comptes des fiches `Contributeurs` | `Contributeurs (comptes)` = ces comptes (sert la vue « 🌟 Mon impact », qui filtre sur « moi ») |

Un owner n'a qu'un accès en lecture à la base des besoins : il déclare son lien avec le
formulaire « Déclarer la page de suivi de mon projet », et le job le recopie. Cette étape
tourne **avant** les annonces Discord, pour qu'un besoin qui vient de recevoir son owner
quitte Publication sans être annoncé.

## Destaff et intercontrat (`avancer_destaffs`)

Actif seulement si `NOTION_DESTAFF_DB_ID` est défini. Le job ne fait qu'**écrire des
propriétés** sur la base des demandes : les mails partent des automatisations Notion, qu'une
écriture par l'API déclenche bien.

| Situation | Condition | Écriture |
|---|---|---|
| Destaff `Demande`, `Décision = No-go` | `Motif de refus` rempli | `Statut = Refusé` |
| `Demande validée` | début ≤ aujourd'hui | `Statut = En cours` |
| `En cours` | fin < aujourd'hui | `Statut = Terminé` (le lendemain de la date de fin) |
| Intercontrat `En cours` | une tranche de 3 jours depuis le début vient de s'écouler | `Période de suivi` = la tranche → mail « 🔄 Tracke ton intercontrat » |
| `Terminé` | 7 j après `Terminé le`, aucune entrée liée dans `Avancement`, `Relance bilan` vide | `Relance bilan` = aujourd'hui → mail de relance |
| toute demande | `Fiche Buster` ou `Synthèse Buster` vide | `Fiche Buster` = la fiche de « BDD Annuaire Busters » dont `Person` est le créateur ; `Synthèse Buster` = sa ligne de « 📊 Bilan destaff par Buster », créée au besoin (jours et % du quota de destaff par Buster) |

`Période de suivi` et `Relance bilan` font aussi office de mémoire d'idempotence. Le job ne
tournant qu'en semaine, seule la dernière tranche écoulée est notifiée.

L'automatisation `Go` calcule l'État par une formule :
`if(and(not(empty(Page.Owner)), Page.Besoin de contributeurs == "Non"), "Cadrage", "Publication")`.
Il faut donc renseigner l'Owner et `Besoin de contributeurs` **avant** de mettre `Go`.
Testé le 2026-10-02 sur les quatre combinaisons, État mis à jour en ~10 s.

## Récap hebdomadaire (`ecrire_recap_hebdo`)

Au premier passage de chaque semaine (clé ISO `2026-W42`), le job crée une page dans
« 📋 Récaps hebdomadaires » (`RECAP_DB_ID`, dans le registre), puis remplit `Envoyé le`.
L'automatisation Notion « Récap hebdo → mail à l'animateur et Valmon », déclenchée par cette
date, envoie la propriété
`Résumé` par mail à Alexandre Lemonnier et Valmon, avec le lien vers la page, qui donne
le détail et les liens vers chaque fiche.

Le récap est organisé par page (Destaff et intercontrat, puis Contribuer à CB), avec le lien de chaque page et de chaque fiche. Chaque partie a trois rubriques :
- **🔴 Critique** :
  - destaff sans décision depuis 5 j, ou qui commence dans 2 j ou moins ;
  - destaff ou intercontrat sans aucun tracking 7 j après la fin ou le début ;
  - quota de destaff dépassé ;
  - projet en pré-validation depuis 14 j ;
  - No-go sans motif ;
  - projet publié sans owner depuis 20 j ;
  - owner sans page de suivi 7 j après la demande.
- **🟠 À surveiller** : les mêmes cas plus tôt, plus :
  - quota à 80 % ;
  - intercontrat de plus de 30 j ;
  - candidature « Intéressé » sans réponse depuis 7 j.
- **🆕 Nouveau cette semaine** : les demandes, les projets et les candidatures créés ces 7 derniers jours.

Les seuils sont des constantes en tête de la section « récap » de `notifier.py`.
Le déclencheur « Ajout de page » de Notion ne réagit pas aux pages créées par l'API (2026-10-12), d'où la date.
Le récap est découpé en deux parties, une par page : Destaff et intercontrat, puis Contribuer à CB.

S'il y a déjà une page pour la clé de la semaine, le job n'en crée pas d'autre : il n'y a jamais deux mails la même semaine. Pour changer les
destinataires, modifie l'automatisation dans Notion, pas le code.

## Registre prime : report des envois modifiés (`synchroniser_registre`, 2026-12-15)

Un Buster peut modifier son envoi après coup (formulaires en « Access to submission : Can
edit »), mais Notion ne reporte rien dans la ligne du **Registre prime communautaire** :
la date, les auteurs et le semestre y ont été recopiés à la création. Le job compare donc,
à chaque passage, chaque ligne du registre à son envoi dans les 5 bases sources (VT,
coachings, actions communautaires, actions commerciales, présentations ; champs `Date` et
`Auteur` partout).

| Situation | Ce que fait le job |
|---|---|
| date ou auteurs changés, ligne `À valider` ou `Reportée`, semestre ouvert | recopie `Date`, `Semestre` (déduit de `Début` dans Semestres), `Auteur`, `Auteur (fiche Annuaire)` et `Auteur manager` |
| même chose sur une ligne `Validée` ou `Refusée`, ou un semestre `Clôturé` concerné | ne modifie rien ; ajoute une note à la fin de `Commentaire comité` (« ⚠️ Envoi modifié après coup… ») |
| envoi supprimé | note « ⚠️ Envoi source supprimé » (sauf ligne `Refusée`) |
| contribution éclatée en une ligne par personne (reprise du 2026-12-01 : plusieurs lignes pour un même envoi) | la date est suivie, pas les auteurs : les recopier compterait plusieurs fois les mêmes personnes. Un co-auteur ajouté ensuite se traite à la main |
| champ vidé dans l'envoi | ignoré : on ne vide jamais le registre |
| `Auteur (fiche Annuaire)` vide sur une ligne `À valider` ou `Reportée`, quelle que soit sa source | relie la fiche de l'auteur, et coche `Auteur manager` s'il manage au moins un Buster (les automatisations Notion qui créent la ligne ne savent pas le faire) |
| coaching `À valider` ou `Reportée` avec `Managé par l'auteur ?` vide ou à `À vérifier` (valeur posée par l'automatisation à la création) | le remplit d'après l'annuaire : `Oui` si l'un des auteurs est le `Manager` de la fiche de **chaque** `Buster coaché`, `Non` si ce n'est le cas pour aucun, `À vérifier` s'il l'est pour une partie seulement (atelier ouvert à l'équipe de l'auteur et à d'autres : au comité de trancher) ou si un Buster coaché est vide ou sans fiche. Un `Oui` ou un `Non` n'est jamais remplacé |
| ligne sans source (reprise Excel), projet, Klif, ou plusieurs sources | ignorée (sauf pour la fiche annuaire) |

Les notes sont ajoutées après le texte du comité, sans le modifier, et jamais deux fois.
Une base source illisible (non partagée avec l'intégration) est sautée avec un
avertissement, pour ne pas prendre ses envois pour des envois supprimés. L'intégration
doit avoir accès au registre, à Semestres, à l'annuaire et aux 5 bases sources.

## La procédure de candidature est dans le message

Le lien posté est celui de **la page du besoin** — c'est l'URL que Notion expose, et
c'est aussi celle qu'on partage à la main sur Discord. Cette page s'ouvre sur une
vingtaine de propriétés : un mode d'emploi placé dans son corps passerait sous la ligne
de flottaison, personne ne le lirait.

Les deux messages rappellent donc la procédure en une phrase (constante `PROCEDURE`) :
cliquer sur **Candidater**, puis écrire sa **Motivation**, faute de quoi la candidature
reste un brouillon invisible. Le même texte figure sur la page d'accueil du registre et
dans la description du champ `Motivation`, pour ceux qui arrivent autrement.

## Configuration

Les secrets de dépôt (Settings → Secrets and variables → Actions) :

| Secret | Où le trouver |
|---|---|
| `NOTION_TOKEN` | intégration interne Notion, voir ci-dessous |
| `NOTION_DATABASE_ID` | id de « Base des projets » (ex-« Base des besoins internes ») dans son URL |
| `NOTION_CANDIDATURES_DB_ID` | id de « Base de candidatures à un projet » |
| `DISCORD_WEBHOOK_ANNONCES_URL` | channel des Busters (annonces et relances) : Modifier le salon → Intégrations → Webhooks. Depuis le 2026-10-09, il remplace l'ancien `DISCORD_WEBHOOK_URL`, qui ne sert plus que de repli s'il manque |
| `DISCORD_WEBHOOK_PREVALIDATION_URL` | idem, sur le channel des rappels de pré-validation |
| `NOTION_DESTAFF_DB_ID` | id de « Demandes de destaff et d'intercontrat » (optionnel) |
| `NOTION_SUIVI_BESOINS_DB_ID` | id de « Pages de suivi des projets » (facultatif : par défaut, la valeur `SUIVI_DECLARATIONS_DB_ID` du code) |

`DISCORD_WEBHOOK_PREVALIDATION_URL` est optionnel : s'il manque, seuls les rappels de
pré-validation sont désactivés.

`NOTION_CANDIDATURES_DB_ID` est optionnel aussi. S'il manque, les relances partent quand
même (c'est l'Owner qui les arrête) mais sans citer le nombre de candidatures.

L'intégration Notion se crée sur <https://www.notion.so/my-integrations> (type *interne*),
puis **la base doit lui être explicitement connectée** : ouvrir « Base des besoins
internes » → menu `⋯` → Connexions → ajouter l'intégration. Sans cette étape, l'API
répond 404 sur une base qui existe pourtant.

## Tester sans rien poster

Onglet Actions → *Contribuer à CB : maintenance et notifications* (fichier `notifier-besoins.yml`, nommé « Notifier les besoins internes » jusqu'au 2026-12-28) → **Run workflow**. L'entrée `dry_run`
est cochée par défaut : le job affiche les messages qu'il enverrait, sans rien poster sur
Discord ni écrire dans Notion. Décoche-la pour un vrai envoi. L'entrée `partie` lance
`tout` (par défaut), la `maintenance` seule ou le `notifier` seul.

```sh
gh workflow run notifier-besoins.yml -f dry_run=true -f partie=maintenance
```

## Lancer en local

```sh
export NOTION_TOKEN=secret_…
export NOTION_DATABASE_ID=…
export DISCORD_WEBHOOK_ANNONCES_URL=https://discord.com/api/webhooks/…
DRY_RUN=1 python maintenance.py
DRY_RUN=1 python notifier.py
```

Python 3.12, aucune dépendance : stdlib uniquement. Lance les scripts depuis la racine
du repo, ou par leur chemin : ils importent `notion.py`, posé à côté d'eux.
