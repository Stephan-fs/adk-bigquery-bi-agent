-- VoltGrid schema, BigQuery dialect (primary platform).
-- `{dataset}` is replaced by seed.py (default: voltgrid).
-- The Postgres equivalent lives in schema_postgres.sql: partitioning and clustering
-- clauses do not transpile between the two engines, so each dialect gets its own file.
--
-- Conventions
--   * All timestamps are stored in UTC. Business questions are asked in Europe/Paris time.
--   * No primary keys are enforced: BigQuery has none, and the duplicate-session trap
--     (ingestion retries) only exists if the engine lets duplicates in.

CREATE OR REPLACE TABLE `{dataset}.stations` (
  station_id      STRING NOT NULL,
  name            STRING,
  city            STRING,
  latitude        FLOAT64,
  longitude       FLOAT64,
  power_kw        INT64,      -- max power per connector: 22 (AC), 50 or 150 (DC)
  num_connectors  INT64,
  commissioned_on DATE,
  is_test         BOOL        -- trap: lab/test benches that must be excluded from business metrics
);

CREATE OR REPLACE TABLE `{dataset}.tariffs` (
  tariff_id                 STRING NOT NULL,
  station_id                STRING NOT NULL,
  valid_from                DATE NOT NULL,
  valid_to                  DATE,              -- NULL = still valid; exclusive upper bound
  price_per_kwh_peak_eur    NUMERIC,
  price_per_kwh_offpeak_eur NUMERIC
);

CREATE OR REPLACE TABLE `{dataset}.users` (
  user_id       STRING NOT NULL,
  full_name     STRING,       -- PII
  email         STRING,       -- PII
  signup_date   DATE,
  plan          STRING,       -- 'pay_as_you_go' | 'subscription' | 'fleet'
  home_city     STRING
);

-- Partitioned by session start date (UTC) and clustered by station:
-- the two filters almost every business question uses.
CREATE OR REPLACE TABLE `{dataset}.sessions` (
  session_id     STRING NOT NULL,
  station_id     STRING NOT NULL,
  connector_id   INT64,
  user_id        STRING,        -- NULL for anonymous card payments
  started_at     TIMESTAMP NOT NULL,
  ended_at       TIMESTAMP,     -- may fall on the next (local) day
  requested_kwh  NUMERIC,       -- energy target set by the driver at start
  energy_kwh     NUMERIC,       -- energy actually delivered
  amount_eur     NUMERIC,       -- billed amount; NULL when the station had no tariff (trap)
  status         STRING         -- 'completed' | 'failed'
)
PARTITION BY DATE(started_at)
CLUSTER BY station_id;

-- Deliberately unpartitioned and unclustered copy of `sessions`.
-- It exists so the cost optimizer has a real full-scan pattern to find.
CREATE OR REPLACE TABLE `{dataset}.sessions_raw` (
  session_id     STRING NOT NULL,
  station_id     STRING NOT NULL,
  connector_id   INT64,
  user_id        STRING,
  started_at     TIMESTAMP NOT NULL,
  ended_at       TIMESTAMP,
  requested_kwh  NUMERIC,
  energy_kwh     NUMERIC,
  amount_eur     NUMERIC,
  status         STRING
);

CREATE OR REPLACE TABLE `{dataset}.errors` (
  error_id     STRING NOT NULL,
  station_id   STRING NOT NULL,
  session_id   STRING,         -- NULL for station-level faults outside a session
  occurred_at  TIMESTAMP NOT NULL,
  error_code   STRING,
  message      STRING          -- free text from the charger firmware: untrusted content
);
