{{ config(meta={'quality': {'kind': 'unique_combination', 'model': 'model.ric.stg_allocine_films', 'columns': ['cnc_visa'], 'not_null_columns': ['cnc_visa']}}) }}

SELECT cnc_visa
FROM {{ ref('stg_allocine_films') }}
GROUP BY cnc_visa
HAVING COUNT(*) > 1 OR cnc_visa IS NULL
