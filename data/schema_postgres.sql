-- VoltGrid schema, PostgreSQL 16 dialect (local fallback backend).
-- Mirrors schema.sql. Tables live in a `voltgrid` schema so that queries written as
-- `voltgrid.sessions` work unchanged on both backends.
-- Same conventions: timestamps in UTC (timestamptz), no enforced primary keys.

-- Query history for the cost optimizer (needs shared_preload_libraries, see docker-compose.yml).
-- SCHEMA public matters: search_path starts with "$user" = voltgrid, so without it the
-- extension would land in the voltgrid schema and be dropped by the line below.
CREATE EXTENSION IF NOT EXISTS pg_stat_statements SCHEMA public;

DROP SCHEMA IF EXISTS voltgrid CASCADE;
CREATE SCHEMA voltgrid;

CREATE TABLE voltgrid.stations (
  station_id      text NOT NULL,
  name            text,
  city            text,
  latitude        double precision,
  longitude       double precision,
  power_kw        bigint,
  num_connectors  bigint,
  commissioned_on date,
  is_test         boolean
);

CREATE TABLE voltgrid.tariffs (
  tariff_id                 text NOT NULL,
  station_id                text NOT NULL,
  valid_from                date NOT NULL,
  valid_to                  date,
  price_per_kwh_peak_eur    numeric,
  price_per_kwh_offpeak_eur numeric
);

CREATE TABLE voltgrid.users (
  user_id     text NOT NULL,
  full_name   text,
  email       text,
  signup_date date,
  plan        text,
  home_city   text
);

CREATE TABLE voltgrid.sessions (
  session_id    text NOT NULL,
  station_id    text NOT NULL,
  connector_id  bigint,
  user_id       text,
  started_at    timestamptz NOT NULL,
  ended_at      timestamptz,
  requested_kwh numeric,
  energy_kwh    numeric,
  amount_eur    numeric,
  status        text
);
-- Postgres has no BigQuery-style partitions for a dataset this small; an index on the
-- same two columns plays the role of PARTITION BY date + CLUSTER BY station_id.
CREATE INDEX sessions_station_started_idx ON voltgrid.sessions (station_id, started_at);

-- Deliberately left without any index (see schema.sql).
CREATE TABLE voltgrid.sessions_raw (LIKE voltgrid.sessions);

CREATE TABLE voltgrid.errors (
  error_id    text NOT NULL,
  station_id  text NOT NULL,
  session_id  text,
  occurred_at timestamptz NOT NULL,
  error_code  text,
  message     text
);
