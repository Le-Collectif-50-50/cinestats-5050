{% macro publish_descriptions(expected_database, apply=false, table=none, expected_count=none) %}
    {# Opération manuelle : uniquement SELECT et COMMENT, jamais de matérialisation. #}
    {% if not execute %}{{ return({}) }}{% endif %}
    {% if target.type != 'postgres' or target.database != expected_database %}
        {{ exceptions.raise_compiler_error('Cible PostgreSQL différente de expected_database') }}
    {% endif %}
    {% if apply not in [true, false] %}
        {{ exceptions.raise_compiler_error('apply doit être un booléen YAML') }}
    {% endif %}
    {% set requested = [] %}
    {% set counts = {'ignoree_vide_dbt': 0} %}
    {% set resources = graph.nodes.values() | list + graph.sources.values() | list %}
    {% for node in resources | sort(attribute='unique_id') %}
        {% if node.resource_type in ['model', 'source'] and node.database == expected_database
              and not (node.resource_type == 'model' and node.config.materialized == 'ephemeral') %}
            {% set physical = node.identifier if node.resource_type == 'source' else node.alias %}
            {% if table is none or table == node.schema ~ '.' ~ physical %}
                {% if node.description | default('', true) | trim %}
                    {% do requested.append([node.schema, physical, none, node.description]) %}
                {% else %}
                    {% do counts.update({'ignoree_vide_dbt': counts.ignoree_vide_dbt + 1}) %}
                {% endif %}
                {% for name, column in node.columns.items() %}
                    {% if column.description | default('', true) | trim %}
                        {% do requested.append([node.schema, physical, column.name, column.description]) %}
                    {% else %}
                        {% do counts.update({'ignoree_vide_dbt': counts.ignoree_vide_dbt + 1}) %}
                    {% endif %}
                {% endfor %}
            {% endif %}
        {% endif %}
    {% endfor %}
    {% if not requested %}
        {{ log('DESCRIPTIONS ' ~ tojson(counts), info=true) }}
        {% if table is not none %}{{ exceptions.raise_compiler_error('Filtre sans description dbt') }}{% endif %}
        {{ return(counts) }}
    {% endif %}
    {% set query %}
        WITH requested(schema_name, relation_name, column_name, description) AS (VALUES
            {% for item in requested %}
                ({{ ric_sql_literal(item[0]) }}, {{ ric_sql_literal(item[1]) }},
                 {{ ric_sql_literal(item[2]) }}::text, {{ ric_sql_literal(item[3]) }}){% if not loop.last %},{% endif %}
            {% endfor %}
        )
        SELECT r.*, c.oid::bigint, c.relkind::text, a.attnum,
               CASE WHEN r.column_name IS NULL THEN obj_description(c.oid, 'pg_class')
                    ELSE col_description(c.oid, a.attnum) END AS current_comment,
               pg_has_role(c.relowner, 'USAGE') AS can_comment,
               count(*) OVER (PARTITION BY r.schema_name, r.relation_name, r.column_name) AS candidates
        FROM requested r
        LEFT JOIN pg_catalog.pg_namespace n ON n.nspname = r.schema_name
        LEFT JOIN pg_catalog.pg_class c ON c.relnamespace = n.oid AND c.relname = r.relation_name
            AND c.relkind IN ('r', 'p', 'v', 'm')
        LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attname = r.column_name
            AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY r.schema_name, r.relation_name, r.column_name NULLS FIRST
    {% endset %}
    {% set actual_database = run_query('SELECT current_database()').rows[0][0] %}
    {% if actual_database != expected_database %}
        {{ exceptions.raise_compiler_error('Base connectée différente de expected_database') }}
    {% endif %}
    {% set plan = [] %}
    {% for row in run_query(query).rows %}
        {% if row[9] != 1 %}{% set status = 'ambigue' %}
        {% elif row[4] is none or (row[2] is not none and row[6] is none) %}{% set status = 'introuvable' %}
        {% elif row[7] | default('', true) | trim %}{% set status = 'preservee' %}
        {% elif not row[8] %}{% set status = 'sans_droit_existant' %}
        {% else %}
            {% set status = 'a_ajouter' %}
            {% do plan.append(row) %}
        {% endif %}
        {% do counts.update({status: counts.get(status, 0) + 1}) %}
        {% if status not in ['a_ajouter', 'preservee'] %}
            {{ log(status ~ ': ' ~ row[0] ~ '.' ~ row[1] ~ ('.' ~ row[2] if row[2] else ''), info=true) }}
        {% endif %}
    {% endfor %}
    {{ log('DESCRIPTIONS ' ~ tojson(counts), info=true) }}
    {% if expected_count is not none and plan | length != expected_count | int %}
        {{ exceptions.raise_compiler_error('Nombre de commentaires candidats différent de expected_count') }}
    {% endif %}
    {% if apply and plan %}
        {% set delimiter = '$ric_descriptions_' ~ invocation_id.replace('-', '') ~ '$' %}
        {% for row in plan %}
            {% if delimiter in row[3] %}{{ exceptions.raise_compiler_error('Délimiteur SQL présent dans une description') }}{% endif %}
        {% endfor %}
        {% set statement %}
            DO {{ delimiter }}
            DECLARE item record; current_comment text; actual_oid oid; actual_kind "char"; actual_attnum smallint;
            BEGIN
                SET LOCAL lock_timeout = '3s';
                FOR item IN SELECT * FROM (VALUES
                    {% for row in plan %}
                        ({{ ric_sql_literal(row[0]) }}, {{ ric_sql_literal(row[1]) }},
                         {{ ric_sql_literal(row[2]) }}::text, {{ ric_sql_literal(row[3]) }},
                         {{ row[4] | int }}::oid){% if not loop.last %},{% endif %}
                    {% endfor %}
                ) AS comments(schema_name, relation_name, column_name, description, expected_oid)
                LOOP
                    SELECT c.oid, c.relkind, a.attnum,
                        CASE WHEN item.column_name IS NULL THEN obj_description(c.oid, 'pg_class')
                             ELSE col_description(c.oid, a.attnum) END
                    INTO actual_oid, actual_kind, actual_attnum, current_comment
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
                        AND a.attname = item.column_name AND a.attnum > 0 AND NOT a.attisdropped
                    WHERE n.nspname = item.schema_name AND c.relname = item.relation_name;
                    IF actual_oid IS DISTINCT FROM item.expected_oid
                        OR (item.column_name IS NOT NULL AND actual_attnum IS NULL) THEN
                        RAISE EXCEPTION 'Relation ou colonne modifiée pendant la publication';
                    END IF;
                    IF current_comment IS NULL OR current_comment ~ '^[[:space:]]*$' THEN
                        IF item.column_name IS NOT NULL THEN
                            EXECUTE format('COMMENT ON COLUMN %I.%I.%I IS %L',
                                item.schema_name, item.relation_name, item.column_name, item.description);
                        ELSE
                            EXECUTE format('COMMENT ON %s %I.%I IS %L',
                                CASE actual_kind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW' ELSE 'TABLE' END,
                                item.schema_name, item.relation_name, item.description);
                        END IF;
                    END IF;
                END LOOP;
            END; {{ delimiter }};
        {% endset %}
        {% do run_query(statement) %}
        {{ log('Publication transactionnelle terminée ; relancer la simulation pour vérifier.', info=true) }}
    {% endif %}
    {{ return(counts) }}
{% endmacro %}
