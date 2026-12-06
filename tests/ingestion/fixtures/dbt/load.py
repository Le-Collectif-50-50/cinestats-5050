"""Sources synthétiques pour dbt ; refuse toute base autre que ric_dbt_ci locale."""

import csv
import hashlib
import os
from pathlib import Path
import uuid

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json


ROOT = Path(__file__).resolve().parents[4]
STAMP = "2026-12-01 12:00:00+00"
RUN = "00000000-0000-0000-0000-000000000001"


def identifier(value):
    return str(uuid.UUID(hashlib.md5(value.encode()).hexdigest()))


def connect():
    host = os.environ["POSTGRES_HOST"]
    database = os.environ["POSTGRES_DB"]
    if host not in {"127.0.0.1", "localhost"} or database != "ric_dbt_ci":
        raise ValueError("Fixtures réservées à ric_dbt_ci sur localhost.")
    return psycopg2.connect(
        host=host, port=os.environ["POSTGRES_PORT"], dbname=database,
        user="dbt_user", password=os.environ["DBT_USER_POSTGRES_PASSWORD"],
    )


def insert(cursor, table, row, sheet=True):
    if sheet:
        row = dict(
            UPDATED_DATE="01/12/2026 12:00:00", UPDATED_BY="CI synthétique",
            _airbyte_raw_id=str(uuid.uuid4()), _airbyte_generation_id=1,
            _airbyte_extracted_at=STAMP, _airbyte_meta=Json({}), **row,
        )
    cursor.execute(
        sql.SQL("INSERT INTO raw.{} ({}) VALUES ({})").format(
            sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, row)),
            sql.SQL(", ").join(sql.Placeholder() for _ in row),
        ), list(row.values()),
    )


def allocine(cursor, **overrides):
    row = dict(
        source_record_id="900001", visa_number="900001", allocine_id="990001",
        original_name="Film synthétique", cnc_agrement_year=2026,
        allocine_title="Film synthétique", release_date="2026-01-01",
        duration_minutes=100, poster_url="https://example.invalid/poster.jpg",
        scrape_status="success", extracted_at=STAMP, run_id=RUN,
        record_hash="fixture", match_strategy="fixture",
        **{name: Json([]) for name in (
            "genres", "direction", "casting", "screenwriters", "production",
            "technical_team", "soundtrack", "distribution", "companies",
        )},
    )
    row.update(overrides)
    insert(cursor, "allocine_data", row, sheet=False)


def main():
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(Path(__file__).with_name("schema.sql").read_text())
        for index, person in enumerate(("Alice Fixture", "Bob Fixture"), start=1):
            visa = str(900000 + index)
            insert(cursor, "films", {
                "VISA": visa, "TITRE": f"Film synthétique {index}", "GENRE": "Fiction",
                "ANNEE_D_AGREMENT": "2026", "DEVIS": "1500000", "REALISATEUR": person,
                "RANG": "1", "PRODUCTEURS": "Société Fixture", "PAYANT": "CANAL+",
                "CLAIR": "ARTE", "NATIONALITE": "Fr 100", "EOF": "OUI",
                "BONUS_PARITE_": "x", "ASR": "x", "SOFICA": "x",
                "CREDIT_D_IMPOT": "oui", "AIDE_REGIONALE": "x",
            })
            insert(cursor, "id_matching", {
                "VISA": visa, "TITRE": f"Film synthétique {index}",
                "ID_ALLOCINE": str(990000 + index), "ID_MUBI": str(880000 + index),
                "ID_TMDB": str(770000 + index),
            })
            allocine(cursor, source_record_id=visa, visa_number=visa,
                     allocine_id=str(990000 + index), direction=Json([person]),
                     casting=Json(["Camille Fixture"]), genres=Json(["Drame"]))
        insert(cursor, "credit_holders_genre", {
            "full_name": "Alice Fixture", "first_name": "Alice", "last_name": "Fixture",
            "gender": "F", "cnc_movie_name": "Film synthétique 1",
            "_airbyte_raw_id": "fixture", "_airbyte_generation_id": 1,
            "_airbyte_extracted_at": STAMP, "_airbyte_meta": Json({}),
        }, sheet=False)
        person_id = identifier("Manuel Fixture")
        role_id = identifier("Réalisateur")
        genre_id = identifier("Genre Fixture")
        film_id = identifier("900002")
        country_id = identifier("France")
        festival_id = identifier("Festival Fixture")
        award_id = identifier("Prix Fixture")
        insert(cursor, "credit_holders", {
            "CREDIT_HOLDER_ID": person_id, "TYPE": "Individual", "FIRST_NAME": "Manuel",
            "LAST_NAME": "Fixture", "GENDER": "F", "BIRTHDATE": "01/01/1980",
        })
        insert(cursor, "roles", {
            "ROLE_ID": role_id, "ROLE_NAME": "Réalisateur",
            "ROLE_INCLUSIVE_NAME": "Réalisateur·rice", "IS_KEY_ROLE": "true",
        })
        insert(cursor, "film_credits", {
            "FILM_ID": film_id, "ROLE_ID": role_id, "CREDIT_HOLDER_ID": person_id,
        })
        insert(cursor, "genres", {"GENRE_ID": genre_id, "GENRE_NAME": "Genre Fixture"})
        insert(cursor, "film_genres", {"FILM_ID": film_id, "GENRE_ID": genre_id})
        insert(cursor, "countries", {"ID": country_id, "NAME": "France"})
        insert(cursor, "film_country_budget_allocation", {
            "FILM_COUNTRY_BUDGET_ALLOCATION_ID": identifier(f"{film_id}-{country_id}"),
            "FILM_ID": film_id, "COUNTRY_ID": country_id, "COUNTRY_NAME": "France",
            "BUDGET_ALLOCATION": "100",
        })
        insert(cursor, "festivals", {
            "ID": festival_id, "NAME": "Festival Fixture", "DESCRIPTION": "Festival synthétique",
            "COUNTRY_ID": country_id,
        })
        insert(cursor, "festival_awards", {
            "ID": award_id, "FESTIVAL_ID": festival_id, "MUBI_LABEL": "Prix Fixture",
            "ENGLISH_LABEL": "Fixture Award", "FRENCH_LABEL": "Prix Fixture",
        })
        insert(cursor, "award_nominations", {
            "ID": identifier("Nomination Fixture"), "FILM_ID": film_id,
            "CREDIT_HOLDER_ID": person_id, "AWARD_ID": award_id,
            "DATE": "01/01/2026", "IS_WINNER": "true",
        })
        for index in (1, 2):
            link = f"https://mubi.com/films/fixture-{index}"
            insert(cursor, "mubi_festival_films", {
                "run_id": RUN, "extracted_at": STAMP, "festival_slug": "festival-fixture",
                "festival_name": "Festival Fixture", "year": 2026, "page_num": 1,
                "title": f"Film synthétique {index}", "director": "Fixture", "country": "France",
                "nominations": "Prix Fixture", "film_link": link,
                "record_hash": f"festival-{index}", "scrape_status": "success",
            }, sheet=False)
            insert(cursor, "mubi_film_awards", {
                "run_id": RUN, "extracted_at": STAMP, "film_link": link,
                "mubi_id": 880000 + index, "festival": "Festival Fixture", "year": 2026,
                "distinction": "Winner", "award": "Prix Fixture",
                "record_hash": f"award-{index}", "scrape_status": "success",
            }, sheet=False)
        # Données fabriquées : seules les clés des décisions versionnées sont reprises.
        # Aucun titre, crédit, contenu HTML ou enregistrement brut de production n'est importé.
        with (ROOT / "ingestion/dbt/seeds/allocine_association_rejections.csv").open() as handle:
            for rejection in csv.DictReader(handle):
                allocine(cursor, source_record_id=rejection["source_record_id"],
                         visa_number=rejection["visa_number"], allocine_id=rejection["allocine_id"],
                         run_id=rejection["evidence_run_id"], record_hash=rejection["evidence_record_hash"],
                         direction=Json(["Rejet Fixture"]))
    print("Sources synthétiques chargées dans ric_dbt_ci.")


if __name__ == "__main__":
    main()
