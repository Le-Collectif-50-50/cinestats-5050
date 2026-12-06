{{ config(meta={'quality': {'kind': 'unique_combination', 'model': 'model.ric.int_fix_film_genres', 'columns': ['film_id', 'genre_id']}}) }}

SELECT
    film_id,
    genre_id
FROM {{ ref('int_fix_film_genres') }}
GROUP BY film_id, genre_id
HAVING COUNT(*) > 1
