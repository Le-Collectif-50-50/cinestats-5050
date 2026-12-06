# Contrôler la qualité dbt

**Owner:** Joel Teixeira

**Dernière révision:** 2026-12-06

**Status:** actif

## Mode actuel : observation

Par défaut, `DBT_QUALITY_ENFORCEMENT=advisory`. Les nouveaux contrôles signalent
les écarts sans bloquer le hook local, le statut qualité GitHub ni le déploiement.
Un échec du job de build reste visible, mais n’est pas bloquant pour le workflow.
Les trois nouveaux tests des modèles finaux ont une sévérité `warn`.
Les tests dbt historiques conservent leurs sévérités ; les contrôles historiques
indépendants de ces ajouts restent également inchangés.

Après validation des modèles et données, activer explicitement `blocking` :
variable Actions du dépôt `DBT_QUALITY_ENFORCEMENT`, variable d’environnement
locale pour les hooks et le déploiement, et même variable dans le `.env` du
worker Prefect. Aucun basculement automatique n’est prévu, y compris à l’échéance
des exceptions. Une configuration expirée reste un avertissement en observation.

## Règles vérifiées

Le hook `dbt-quality` et le workflow GitHub `dbt lineage` utilisent
`scripts/check_dbt_quality.py`. Les écarts aux règles suivantes sont signalés
en observation et refusés après activation du mode `blocking` :

- une description non vide pour chaque modèle ;
- une clé explicite dans `config.meta.quality.primary_key` ;
- `not_null` sur chaque composante et unicité de la clé simple ou du tuple ;
- une référence explicite pour les colonnes `*_id`, hors identifiants techniques
  ou externes recensés dans le vérificateur ;
- un test `relationships` correspondant, une cible unique et non nulle,
  et `not_null` côté enfant lorsque la référence est obligatoire.

Les descriptions des colonnes sont **facultatives**. Une colonne SQL n'a pas
à être documentée pour passer la CI. Les descriptions déjà renseignées sont
conservées ; lorsqu'une colonne est déclarée dans le YAML, elle doit néanmoins
exister dans la relation construite. Les tests de clés et de références restent
obligatoires, même sans description de colonne.

Exemple dans le YAML du modèle :

```yaml
config:
  meta:
    quality:
      primary_key: [film_id, genre_id]
      foreign_keys:
        film_id:
          model: fnl_films
          column: film_id
          nullable: false
```

Pour une nouvelle clé composite, utiliser le test générique local
`unique_combination` avec `arguments: {columns: [film_id, genre_id]}`, puis
`not_null` sur chaque colonne. Les tests SQL composites existants sont conservés
et identifiés par leurs métadonnées `quality` ; leur nom seul ne suffit pas.
Leurs assertions SQL restent à relire lors d'une modification.

Le vérificateur signale les tests désactivés, filtrés par `where`, limités,
déclassés en avertissement ou configurés pour tolérer des lignes en échec.
Seuls les trois nouveaux tests suivent explicitement le mode d’activation.
Les tests listés dans `required_tests` sont protégés contre une suppression silencieuse.
Les huit avertissements métier existants sont conservés, sans `--warn-error` global.

## Contrats des modèles finaux

| Modèle | Clé et grain attendus | Références contrôlées |
| --- | --- | --- |
| `fnl_films` | `film_id` ; visa CNC également unique et non nul | Aucune clé étrangère |
| `fnl_credit_holders` | `credit_holder_id` | Aucune clé étrangère |
| `fnl_role` | `role_id` | Aucune clé étrangère |
| `fnl_genre` | `genre_id` | Aucune clé étrangère |
| `fnl_film_credits` | `(film_id, role_id, credit_holder_id)` | Films, rôles et personnes/sociétés |
| `fnl_film_genre` | `(film_id, genre_id)` | Films et genres |
| `fnl_film_country_budget_allocation` | Identifiant technique unique ; couple `(film_id, country_id)` également unique | Film ; pays restant à qualifier |
| `fnl_film_posters` | `film_id`, au plus une affiche par film | Film et cohérence de son visa CNC |

Les renforts sont la référence allocation → film, l’unicité du couple film–pays
après corrections et la cohérence du couple film–visa de l’affiche. L’identifiant
technique d’allocation reste celui généré avant corrections. Aucun SQL métier
n’est modifié ; les tests vérifient le résultat des transformations existantes.

Le 6 décembre 2026, la base de développement configurée contient 8 620 allocations,
sans film orphelin ni couple film–pays dupliqué. Aucun des 78 pays utilisés n’est
couvert par `int_fix_countries`, table de corrections partielle : elle ne peut pas
servir de cible exhaustive. L’exception sur `country_id` reste donc ouverte.

Cette base présente par ailleurs des doublons de clés films/crédits, des clés de
genres incomplètes et des références films orphelines ; la vue des affiches manque.
Elle a été consultée en lecture seule et n’a pas été reconstruite. La validation
du code et des nouveaux tests utilise uniquement les sources synthétiques locales.

## Vérifier en local

Installer les hooks avec `poetry run pre-commit install`, puis exécuter :

```bash
poetry run pre-commit run dbt-quality --all-files
```

Le hook installe les versions du worker dans son environnement isolé :
dbt Core 1.11.7 et dbt Postgres 1.10.0. Il parse le projet avec des identifiants
fictifs, sans connexion PostgreSQL. Ses fichiers temporaires restent hors du dépôt.

Avec l'environnement dbt local déjà activé :

```bash
python scripts/check_dbt_quality.py
python -m unittest discover -s tests/ingestion -p test_dbt_quality.py
```

## Traiter les exceptions temporaires

`quality_exceptions.yml` décrit précisément la dette existante au 6 décembre 2026.
La documentation des 50 modèles et 452 colonnes correspond désormais aux projections
SQL : aucune exception documentaire ne subsiste. Les 69 exceptions restantes
concernent 28 clés à qualifier et 41 références à qualifier ou tester. Les dix
références exposées par la documentation ajoutée existaient déjà dans le SQL ;
elles ne constituent pas de nouveaux champs. Chaque exception associe une règle,
une ressource et, si nécessaire, une colonne.
Elle possède un motif ; le responsable et l'échéance commune sont indiqués en tête.
L'échéance initiale est le **31 janvier 2027**.

Corriger l'écart et retirer son exception dans la même modification.
Une exception devenue inutile est signalée ; elle bloquera en mode `blocking`.
Aucune exception globale ni nouvelle exception de développement n'est autorisée.
La CI compare la liste à la base de la PR : elle peut diminuer, sans ajout ni
prolongation. Toute révision de cette politique nécessite une décision explicite
et une modification dédiée des contrôles ; ne pas régénérer la liste depuis une PR.
La liste des tests protégés peut s'étendre, pas perdre un contrôle initial.

Le catalogue vérifie en CI les colonnes déclarées et les références réellement
présentes dans le SQL. Une colonne non documentée est acceptée ; une déclaration
YAML obsolète est signalée. Le contrôle des références s'applique aussi aux
colonnes sans annotation YAML. Le hook local reste limité aux colonnes déclarées.

## Validation GitHub et publication

Le workflow s'exécute sur toutes les PR, chaque push sur `main` ou une branche
`automation/dbt-lineage-*`, et sur demande.
Le statut final **`dbt-quality`** synthétise les deux jobs suivants :

1. Parse, contrôles statiques, tests du vérificateur et génération du lineage.
2. PostgreSQL 16 éphémère, sources synthétiques, `dbt build` complet,
   vérification de sorties non vides et cohérence des colonnes et références.

Les régressions SQL existantes (corrections manuelles et diffuseurs) utilisent
également cette base, en transactions `READ ONLY`, sans SSH. Pour les rejouer
localement, définir `DBT_TEST_POSTGRES_PORT`, `DBT_TEST_DATABASE=ric_dbt_ci` et
`DBT_USER_POSTGRES_PASSWORD`, puis lancer les modules `test_dbt_manual_recovery.py`
et `test_dbt_broadcasters.py` avec `unittest discover`. `DBT_TEST_PSQL` permet
de choisir le binaire `psql` ; le transport SSH historique reste disponible.

Un résultat absent, ignoré ou en échec est signalé. Il bloque le statut final
uniquement lorsque la variable Actions vaut `blocking`.
Les résultats doivent provenir du même build complet que le manifest.
La locale CI `C.UTF-8` conserve un tri stable avec une casse Unicode.
Les fixtures couvrent CNC, matching, corrections manuelles, Allociné, Mubi et
les clés de preuves des rejets versionnés. Aucun export de production n'est chargé.
Lorsqu'une source change, adapter explicitement `tests/ingestion/fixtures/dbt/`.

La publication du lineage attend ce statut. Le bot prépare son commit documentaire
sur `automation/dbt-lineage-<run>-<tentative>` ; il est testé avant sa promotion
en fast-forward dans `main`, avec les permissions existantes. La promotion refuse
tout autre fichier modifié, un document différent de la génération vérifiée ou
un parent qui n'est plus la tête de `main`. Les branches de validation sont conservées
pour audit. La référence source reste stable, sans boucle de publication.
En mode `blocking`, le déploiement ingestion exige un statut réussi pour son SHA
exact, issu de ce workflow sur `main`, avant toute connexion au VPS. Prérequis
dans ce mode : CLI `gh` authentifiée avec accès en lecture aux checks et aux runs
Actions. En observation, ce prérequis et ce verrou ne sont pas imposés.

Après validation des modèles et données, activer `blocking`, puis rendre
`dbt-quality` obligatoire dans la protection GitHub de `main`. Ces réglages
distants ne sont pas appliqués par les fichiers.
Les échecs du workflow ne bloquent une fusion qu'après activation de cette protection.

La CI valide le code sur des données synthétiques. Elle ne certifie pas les données
de production. Prefect conserve ses `dbt build` et son suivi Metabase ; le build
matérialise puis teste, sans promotion atomique des tables finales.

## Historique du document

| # | Date | Auteur | Observations |
| --- | --- | --- | --- |
| 1 | 2026-12-06 | Joel Teixeira | Contrôles dbt en observation par défaut, activables en mode bloquant. Description de modèle exigée par la règle, colonnes facultatives ; qualification des clés finales et trois renforts de tests ; référence pays encore ouverte. |
