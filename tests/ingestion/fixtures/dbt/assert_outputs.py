"""Vérifie des sorties non vides et la conservation des corrections synthétiques."""

from load import connect, identifier


def main():
    checks = {
        "films": ("SELECT count(*) FROM fnl.fnl_films", (), 2),
        "affiches": ("SELECT count(*) FROM fnl.fnl_film_posters", (), 2),
        "allocations film–pays": ("SELECT count(*) FROM fnl.fnl_film_country_budget_allocation", (), 2),
        "palmarès Mubi": ("SELECT count(*) FROM intermediate.int_mubi_film_awards", (), 2),
        "festivals Mubi": ("SELECT count(*) FROM intermediate.int_mubi_festival_films", (), 2),
        "personne manuelle": (
            "SELECT count(*) FROM fnl.fnl_credit_holders WHERE credit_holder_id = %s AND gender = 'F'",
            (identifier("Manuel Fixture"),), 1,
        ),
        "crédit manuel": (
            "SELECT count(*) FROM fnl.fnl_film_credits WHERE film_id = %s AND credit_holder_id = %s",
            (identifier("900002"), identifier("Manuel Fixture")), 1,
        ),
        "genre manuel": (
            "SELECT count(*) FROM fnl.fnl_film_genre WHERE film_id = %s AND genre_id = %s",
            (identifier("900002"), identifier("Genre Fixture")), 1,
        ),
        "rejets conservés": ("SELECT count(*) FROM ops.allocine_rejected_results", (), 8),
    }
    with connect() as connection, connection.cursor() as cursor:
        for name, (query, parameters, expected) in checks.items():
            cursor.execute(query, parameters)
            actual = cursor.fetchone()[0]
            if actual != expected:
                raise AssertionError(f"{name} : {actual} lignes, attendu {expected}.")
    print("Sorties dbt non vides et corrections synthétiques vérifiées.")


if __name__ == "__main__":
    main()
