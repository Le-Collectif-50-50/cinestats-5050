{{ config(meta={'quality': {'kind': 'unique_combination', 'model': 'model.ric.fnl_film_credits', 'columns': ['film_id', 'role_id', 'credit_holder_id']}}) }}

SELECT film_id, role_id, credit_holder_id
FROM {{ ref('fnl_film_credits') }}
GROUP BY film_id, role_id, credit_holder_id
HAVING COUNT(*) > 1
