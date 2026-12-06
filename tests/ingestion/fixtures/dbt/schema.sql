-- Base PostgreSQL éphémère ric_dbt_ci uniquement ; aucune donnée de production.
CREATE EXTENSION unaccent;
CREATE ROLE metabase_ops_user NOLOGIN;
CREATE SCHEMA raw;
CREATE SCHEMA ops;
CREATE SCHEMA staging;
CREATE SCHEMA intermediate;
CREATE SCHEMA fnl;

CREATE TABLE raw.films (
    "VISA" text, "TITRE" text, "GENRE" text, "ANNEE_D_AGREMENT" text,
    "DEVIS" text, "REALISATEUR" text, "RANG" text, "PRODUCTEURS" text,
    "PAYANT" text, "CLAIR" text, "NATIONALITE" text, "EOF" text,
    "BONUS_PARITE_" text, "ASR" text, "SOFICA" text, "CREDIT_D_IMPOT" text,
    "AIDE_REGIONALE" text, "UPDATED_DATE" text, "UPDATED_BY" text,
    _airbyte_raw_id text, _airbyte_generation_id bigint,
    _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.id_matching (
    "VISA" text, "TITRE" text, "ID_ALLOCINE" text, "ID_MUBI" text, "ID_TMDB" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.credit_holders (
    "CREDIT_HOLDER_ID" text, "TYPE" text, "FIRST_NAME" text, "LAST_NAME" text,
    "LEGAL_NAME" text, "GENDER" text, "BIRTHDATE" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.credit_holders_genre (
    full_name text, first_name text, last_name text, gender text, cnc_movie_name text,
    _airbyte_raw_id text, _airbyte_generation_id bigint,
    _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.roles (
    "ROLE_ID" text, "ROLE_NAME" text, "ROLE_INCLUSIVE_NAME" text, "IS_KEY_ROLE" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.film_credits (
    "FILM_ID" text, "ROLE_ID" text, "CREDIT_HOLDER_ID" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.genres (
    "GENRE_ID" text, "GENRE_NAME" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.film_genres (
    "FILM_ID" text, "GENRE_ID" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.countries (
    "ID" text, "NAME" text, "UPDATED_DATE" text, "UPDATED_BY" text,
    _airbyte_raw_id text, _airbyte_generation_id bigint,
    _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.film_country_budget_allocation (
    "FILM_COUNTRY_BUDGET_ALLOCATION_ID" text, "FILM_ID" text, "COUNTRY_ID" text,
    "COUNTRY_NAME" text, "BUDGET_ALLOCATION" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.festivals (
    "ID" text, "NAME" text, "DESCRIPTION" text, "IMAGEBASE64" text, "COUNTRY_ID" text,
    "UPDATED_DATE" text, "UPDATED_BY" text, _airbyte_raw_id text,
    _airbyte_generation_id bigint, _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.festival_awards (
    "ID" text, "FESTIVAL_ID" text, "MUBI_LABEL" text, "ENGLISH_LABEL" text,
    "FRENCH_LABEL" text, "UPDATED_DATE" text, "UPDATED_BY" text,
    _airbyte_raw_id text, _airbyte_generation_id bigint,
    _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.award_nominations (
    "ID" text, "FILM_ID" text, "CREDIT_HOLDER_ID" text, "AWARD_ID" text,
    "DATE" text, "IS_WINNER" text, "UPDATED_DATE" text, "UPDATED_BY" text,
    _airbyte_raw_id text, _airbyte_generation_id bigint,
    _airbyte_extracted_at timestamptz, _airbyte_meta jsonb
);
CREATE TABLE raw.agreement_cnc (id text);

CREATE TABLE raw.allocine_data (
    source_record_id text, visa_number text, allocine_visa_number text,
    original_name text, cnc_agrement_year integer, allocine_id integer, search_url text,
    source_url text, allocine_url text, poster_url text, trailer_url text,
    allocine_title text, release_date_raw text, release_date date,
    duration_raw text, duration_minutes integer, genres jsonb, direction jsonb,
    casting jsonb, screenwriters jsonb, production jsonb, technical_team jsonb,
    soundtrack jsonb, distribution jsonb, companies jsonb, scrape_status text,
    error_message text, extracted_at timestamptz, run_id text, record_hash text,
    match_strategy text
);
CREATE TABLE raw.mubi_festival_films (
    run_id text, extracted_at timestamptz, festival_slug text, festival_name text,
    year integer, page_num integer, title text, director text, country text,
    nominations text, film_link text, record_hash text, scrape_status text, error_message text
);
CREATE TABLE raw.mubi_film_awards (
    run_id text, extracted_at timestamptz, film_link text, mubi_id integer,
    event_slug text, event_type text, festival text, year text, distinction text, award text, record_hash text,
    scrape_status text, error_message text
);
