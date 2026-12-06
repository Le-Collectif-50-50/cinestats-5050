# Copier les descriptions dbt dans Metabase

**Owner:** Joel Teixeira
**Dernière révision:** 2026-12-06
**Status:** actif

## Périmètre

Prefect publie les commentaires PostgreSQL après chaque phase dbt 2 réussie,
puis les synchronisations Metabase existantes les reprennent. Une publication
manuelle par macro ou une copie directe par API restent possibles. Aucun de ces
chemins ne change les droits.

## Automatisation dans Prefect

Le helper `_run_dbt_phase_2_step` conserve son unique `dbt build`, puis appelle
la tâche **Publier les descriptions dbt**. Cela couvre les parcours ingestion,
Allociné et Mubi qui utilisent ce helper. Une phase 2 échouée ou désactivée ne
publie rien ; la phase 1 seule ne déclenche pas cette tâche. Les commandes dbt
lancées directement hors Prefect restent sans publication automatique.

La tâche lance uniquement `dbt run-operation publish_descriptions`, avec
`apply: true` et `expected_database` lu depuis `POSTGRES_DB`, identique à la base
du profil dbt existant. Aucun compteur fixe à 502 n’est imposé. Les secrets
PostgreSQL et droits existants sont réutilisés ; aucune clé Metabase n’est requise.

Deux reprises espacées de dix secondes sont prévues, avec un budget de 300 secondes
par tentative. Aucun résultat n’est mis en cache. Les artefacts et logs dbt de
la publication utilisent un dossier temporaire distinct : les artefacts du build
ne sont pas remplacés. Les récapitulatifs de la macro apparaissent dans les logs
de la tâche Prefect.

Après épuisement des reprises, l’échec de la tâche est visible et journalisé,
mais le build réussi et la demande d’ingestion restent réussis. Reprendre alors
uniquement la commande `dbt run-operation` ci-dessous ; ne pas relancer le build
pour une panne de documentation.

Les horaires de synchronisation existants sont conservés :
`cinestats-ops-db` (connexion 3) à **:30** et `cinestats-5050-db` (connexion 2)
à **:57** chaque heure. Le délai de reprise dans Metabase peut atteindre une
heure. Les descriptions déjà renseignées ne sont pas remplacées ; les nouvelles
descriptions remplissent uniquement les emplacements vides.

Les tests du branchement et des parcours Prefect s’exécutent dans un environnement
contenant les dépendances du worker, dont Prefect 3.8.7 :

```bash
python -m unittest discover -s tests/ingestion -p test_prefect_description_publication.py -v
python -m unittest discover -s tests/ingestion -p test_prefect_deployments.py -v
```

Ils vérifient l’ordre build/publication, l’absence de publication après échec
du build ou phase 1 seule, les reprises sans cache, la conservation des artefacts
et l’absence de reconstruction après une panne de documentation.

Le job **dbt-descriptions** du workflow [dbt lineage](../../.github/workflows/dbt-lineage.yml)
exécute les trois suites spécifiques sur les PR : API Metabase simulée (18 tests),
branchement Prefect (8 tests) et macro PostgreSQL (5 tests). Le job utilise Python
3.12, les versions dbt/Prefect du worker et des binaires PostgreSQL 16 locaux.
Le cluster et les données de test sont créés dans un dossier temporaire, sans
secret ni accès staging/production. La présence des binaires est vérifiée avant
les tests pour empêcher que la suite d’intégration soit silencieusement ignorée.
Ce job échoue normalement en cas d’erreur ; il n’utilise pas le mode d’observation
des contrôles qualité dbt existants.

## Publication par dbt sans reconstruction

La macro [publish_descriptions](../../ingestion/dbt/macros/publish_descriptions.sql)
s’exécute avec `dbt run-operation`. Elle lit les descriptions des modèles et
sources du graphe dbt, résout les noms physiques et vérifie la base connectée.
Elle ignore les descriptions vides, les modèles éphémères, les relations/colonnes
absentes ou ambiguës et les objets non modifiables avec les droits existants.
Les commentaires PostgreSQL existants non vides sont conservés.

Elle ne lance aucun modèle, seed ou test, et n’exécute aucune matérialisation.
L’application utilise un bloc transactionnel contenant uniquement des lectures
du catalogue et des commandes `COMMENT`. Une erreur annule tout le bloc. Les
commentaires sont relus avant écriture ; éviter les éditions concurrentes pendant
la publication. Les noms sont échappés avec `format('%I', ...)` et les textes
avec `format('%L', ...)`. Le délai d’attente d’un verrou est limité à trois secondes.

Sur le VPS data, avec le profil et les secrets existants du worker :

```bash
# Simulation des 502 descriptions validées, sans reconstruction.
sudo docker exec -w /app/ingestion/dbt ingestion-prefect-worker-1 \
  dbt run-operation publish_descriptions --profiles-dir profiles \
  --target-path /tmp/ric-descriptions/target --log-path /tmp/ric-descriptions/logs \
  --no-partial-parse \
  --args '{"expected_database": "cinestats-5050-db", "expected_count": 502}'

# Après validation, application des seuls commentaires encore vides.
sudo docker exec -w /app/ingestion/dbt ingestion-prefect-worker-1 \
  dbt run-operation publish_descriptions --profiles-dir profiles \
  --target-path /tmp/ric-descriptions/target --log-path /tmp/ric-descriptions/logs \
  --no-partial-parse \
  --args '{"expected_database": "cinestats-5050-db", "expected_count": 502, "apply": true}'
```

`expected_database` est obligatoire. `expected_count` est facultatif : lorsqu’il
est fourni, tout écart bloque avant écriture. `table: fnl.fnl_films` permet un
pilote sur une relation physique. Après application, refaire la simulation avec
`expected_count: 0` : tous les commentaires publiés doivent être préservés.

Metabase v0.64.1 reprend les commentaires PostgreSQL pendant sa synchronisation
de schéma : descriptions de tables à `NULL` et descriptions de colonnes vides.
Les deux connexions ont les plannings indiqués ci-dessus, vérifiés le 6 décembre
2026. Attendre leur passage, puis utiliser le dry-run API ci-dessous pour vérifier
les descriptions dans chaque connexion Metabase. Publier les
commentaires ne constitue pas à lui seul une vérification de leur import.
La macro ne déclenche pas cette synchronisation et ne modifie aucun planning.

En production, `dbt_user` est propriétaire des 50 modèles concernés. Le droit de
commenter découle de cette propriété, sans nouveau `GRANT`. Les sources `raw`
n’ont actuellement pas de description ; une source documentée appartenant à un
autre rôle serait ignorée et signalée. Ne pas utiliser `dbt build` ou `dbt run`
pour cette publication limitée aux commentaires.

Tests d’intégration sur un PostgreSQL local éphémère, avec dbt Core 1.11.7 et
dbt-postgres 1.10.0 dans l’environnement Python :

```bash
RIC_DESCRIPTION_TEST_PG_BIN=/chemin/postgresql/bin \
  python -m unittest discover -s tests/ingestion -p test_publish_descriptions.py -v
```

Ces tests vérifient alias, schémas homonymes, source avec identifier, vue,
commentaires existants, échappement, filtre, idempotence, gardes de base et de
compteur, espaces seuls et annulation transactionnelle sur erreur, ainsi que
la conservation des données, OID, fichier physique et droits.

## Copie directe par l’API Metabase

La commande `infra/data/metabase-dbt-descriptions.py` complète uniquement les
descriptions de tables et colonnes Metabase vides. Elle fonctionne en dry-run
par défaut, avec Python standard, sans dépendance supplémentaire.

L’instance CinéStats est `https://metabase.cinestats5050.fr`. Sa version publique
`v0.64.1` a été vérifiée le 6 décembre 2026 via `GET /api/session/properties`.
Le dépôt ne fixe pas de version de déploiement Metabase. Les scripts existants
ciblent la connexion `cinestats-ops-db` ; `metabase-operations.py` contrôle aussi
l’ID 3. La nouvelle commande résout le nom sans figer cet ID.
Le runbook d’ingestion associe cette connexion au rôle PostgreSQL
`metabase_ops_user`. Les droits déclarés dans `infra/vps/sql/roles.sql` couvrent
`raw`, `staging`, `intermediate`, `fnl` et `ops` : le périmètre ne se limite pas
aux marts. Les permissions effectives restent celles de l’instance.

La commande lit `nodes` et `sources` dans `ingestion/dbt/target/manifest.json`,
produit par `dbt parse` ou `dbt build` avec le profil de la cible à documenter.
Le profil du dépôt utilise `POSTGRES_DB` pour la base cible. Le manifest doit
donc correspondre à la base réellement connectée à Metabase, pas seulement au
même projet dbt. Un ancien manifest peut être périmé ; vérifier sa génération.

La connexion doit être unique et PostgreSQL. La base physique est lue dans
`details.dbname` ; si les paramètres sont masqués à la clé, une requête fixe
`SELECT current_database() AS database_name` la vérifie via `POST /api/dataset`.
Sans résultat unique valide, arrêt avant écriture. Les correspondances sont exactes et
sensibles à la casse : base physique, schéma, `alias` du modèle ou `identifier`
de la source, puis nom de colonne. Aucun rapprochement approximatif n’est fait.
Les modèles éphémères, tests, seeds et snapshots ne sont pas traités.

Seules les tables/vues actives déjà découvertes sont candidates, y compris les
tables masquées retournées par `include_hidden=true`. Aucun appel de découverte
ou de synchronisation de schéma n’est déclenché. Les accès, connexions, pipelines,
types sémantiques, noms d’affichage et outils de lineage ne sont pas modifiés.

## Premier dry-run sur une table

Depuis la racine du dépôt, exporter `METABASE_API_KEY` dans l’environnement par
le mécanisme habituel de gestion des secrets. Ne pas placer sa valeur dans la
commande ou dans Git. `METABASE_URL` est requis ; `METABASE_SITE_URL` est accepté
en repli. Aucun fichier `.env` n’est chargé automatiquement.

Avec un manifest à jour pour la bonne base :

```bash
METABASE_URL=https://metabase.cinestats5050.fr python3 infra/data/metabase-dbt-descriptions.py --manifest ingestion/dbt/target/manifest.json --database-name cinestats-ops-db --table fnl.fnl_films
```

`--table` attend le nom physique `schema.table`, donc l’alias dbt s’il diffère du
nom du modèle. Sans ce filtre, tous les schémas documentés sont examinés.
Le dry-run ne modifie aucune description ni donnée. Il utilise des `GET` et,
uniquement si les paramètres sont masqués, un `POST /api/dataset` pour le
`SELECT current_database()` de vérification.

Chaque description reçoit un statut, puis un compteur récapitulatif :

| Statut | Signification |
| --- | --- |
| `a_ajouter` | Description dbt et cible Metabase vide ; texte proposé affiché |
| `ajoutee` | Description effectivement ajoutée avec `--apply` |
| `preservee` | Description Metabase déjà renseignée, conservée intégralement |
| `ignoree_vide_dbt` | Description dbt absente ou composée d’espaces |
| `ignoree_autre_base` | Base dbt différente de la base physique de la connexion |
| `introuvable` | Table/colonne absente, inactive ou invisible à la clé ; ou filtre sans résultat dbt |
| `ambigue` | Plusieurs tables/colonnes candidates ou plusieurs ressources dbt pour une même relation physique |

Si modèle et source décrivent la même relation physique, toute cette relation
est ignorée comme ambiguë, sans choisir arbitrairement une documentation.
Les compteurs portent sur les descriptions de relations et de colonnes
examinées ; un filtre sans résultat produit un signal `introuvable` supplémentaire.

## Application après validation

Contrôler les textes proposés, la base physique et les statuts du dry-run.
Vérifier dans l’instance les capacités de la clé existante à lire les métadonnées
et modifier les descriptions. La commande ne crée aucune clé et n’accorde aucun
droit. Vérifier également l’accès aux schémas attendus et les endpoints via
`https://metabase.cinestats5050.fr/api/docs`.

Après validation du pilote :

```bash
METABASE_URL=https://metabase.cinestats5050.fr python3 infra/data/metabase-dbt-descriptions.py --manifest ingestion/dbt/target/manifest.json --database-name cinestats-ops-db --table fnl.fnl_films --apply
```

Relancer ensuite le dry-run : aucun ajout ne doit rester proposé pour les
descriptions remplies. Vérifier les descriptions dans l’interface Metabase.
Retirer `--table fnl.fnl_films` pour examiner toutes les relations ; valider ce
nouveau dry-run avant toute application globale.

Chaque écriture relit d’abord la description courante. Une description non vide
est toujours préservée, même si elle diffère de dbt. L’API ne fournit pas ici
d’écriture conditionnelle atomique : éviter les éditions concurrentes pendant
l’application. Une erreur HTTP interrompt la commande ; les ajouts déjà réussis
restent en place. Une relance les préservera. Les erreurs ne journalisent ni
identifiants, ni corps de réponse, ni URL contenant des secrets. Les descriptions
dbt proposées sont, elles, affichées : traiter la sortie selon leur contenu.

## Tests locaux et référence API

```bash
python3 -m unittest discover -s tests/ingestion -p test_metabase_dbt_descriptions.py -v
# Avec l’environnement de développement Poetry installé :
poetry run python -m pytest tests/ingestion/test_metabase_dbt_descriptions.py
```

Les tests simulent l’API sans contacter Metabase : alias, sources avec identifier,
homonymes entre schémas, filtre, descriptions existantes, idempotence, descriptions
vides, bases différentes, correspondances absentes/ambiguës, relecture avant
écriture et erreurs sans secrets.

La commande reprend les endpoints de l’exemple officiel
[Metabase on a dbt project](https://www.metabase.com/articles/metabase-on-dbt) :
`GET /api/database/{id}/metadata`, `PUT /api/table/{id}` et `PUT /api/field/{id}`.
Elle ajoute la sélection de connexion par `GET /api/database`, la vérification
de base par `GET /api/database/{id}` et la relecture par `GET /api/table/{id}` ou
`GET /api/field/{id}`. Si nécessaire, `POST /api/dataset` vérifie la base via un
`SELECT` fixe. Elle ajoute aussi le dry-run, les sources et la préservation
des descriptions existantes.

## Historique du document

| # | Date | Auteur | Observations |
| --- | --- | --- | --- |
| 1 | 2026-12-06 | Joel Teixeira | Publication automatique après phase dbt 2 réussie, reprises indépendantes, vérification des deux connexions et exécution des trois suites spécifiques dans la CI, sans nouveaux droits. |
