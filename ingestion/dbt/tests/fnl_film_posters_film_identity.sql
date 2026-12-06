{{ config(
    severity='error' if env_var('DBT_QUALITY_ENFORCEMENT', 'advisory') == 'blocking' else 'warn',
    meta={'quality': {'follows_enforcement_mode': True}}
) }}

-- L'affiche doit porter le visa du même film, pas seulement un visa existant.
SELECT poster.film_id, poster.cnc_visa
FROM {{ ref('fnl_film_posters') }} AS poster
INNER JOIN {{ ref('fnl_films') }} AS film ON film.film_id = poster.film_id
WHERE poster.cnc_visa IS DISTINCT FROM film.cnc_visa
