{{ config(meta={'quality': {'kind': 'unique_combination', 'model': 'model.ric.fnl_film_genre', 'columns': ['film_id', 'genre_id']}}) }}

SELECT film_id, genre_id
FROM {{ ref('fnl_film_genre') }}
GROUP BY film_id, genre_id
HAVING COUNT(*) > 1
