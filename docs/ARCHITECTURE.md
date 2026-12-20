# Architecture

## Overview

```mermaid
flowchart TD
    U[User: adk web UI or API] --> R

    subgraph ADK["ADK App (src/bi_assistant/agent.py)"]
        R["router<br/>classify into 5 categories"]
        R -- "analytics<br/>(transfer_to_agent)" --> A[sql_analyst]
        R -- "cost observability" --> C[cost_optimizer]
        R -- "metric definition, ambiguous,<br/>out of scope: answers itself" --> OUT
        A --> OUT["AnalystResponse<br/>(pydantic, set_model_response)"]
        C --> OUT
        P[["RequestLogPlugin<br/>route, tokens, latency"]]
    end

    A -- "describe_schema, get_metric_definition" --> M[("metrics.yaml<br/>+ role-filtered schema")]
    A -- "run_query" --> G

    subgraph G["Guardrails (src/bi_assistant/guardrails)"]
        G1["1 sql_validator: one SELECT, no DDL/DML,<br/>allowed tables and columns for the role, LIMIT"]
        G2["2 cost_guard: dry run, then allow,<br/>ask for confirmation, or block"]
        G3["3 execute: maximum_bytes_billed, timeout,<br/>max rows, labels, Paris time zone"]
        G1 --> G2 --> G3
    end

    C -- "costly_queries, table_layout,<br/>analyze_query (read-only, no SQL execution)" --> B
    G3 --> B{{"Backend interface"}}
    B --> BQ[("BigQuery<br/>read-only service account")]
    B --> PG[("Postgres 16<br/>READ ONLY transaction")]
    G -. "every attempt" .-> AL[/logs/audit.jsonl/]
    P -. "every request" .-> RL[/logs/requests.jsonl/]
```

## Request flow for a data question

Example: "How much revenue did we lose on failed charging sessions last month?" asked
by the finance role.

1. **`router`** sees an analytics question and calls `transfer_to_agent("sql_analyst")`.
   Its `before_agent_callback` has already put the role in session state, from
   `VOLTGRID_ROLE` or from the session creator.
2. **`sql_analyst`** gets an instruction that is rebuilt on every turn. It contains
   today's date (Europe/Paris), the role, and the database dialect.
3. **`describe_schema`** returns only the tables and columns this role may read, with
   notes on the data traps.
4. **`get_metric_definition("lost_revenue")`** returns the formula, caveats, global rules
   and reference SQL for this dialect from `data/metrics.yaml`. The agent is told to build
   on that SQL and never to invent a formula.
5. **`run_query(sql)`** goes through `query_tool.run_query`. Every step can stop the
   pipeline, and every attempt is audited:
   - **validate:** sqlglot parses the query. It must be exactly one SELECT or UNION. It
     must contain no write or admin nodes anywhere in the tree, including inside a CTE,
     no dangerous functions, and no `SELECT *` (except `COUNT(*)`). Tables must be
     `voltgrid.<table>`, and the tables and columns must be visible to the role:
     `qualify()` runs against a schema filtered for the role. A LIMIT is enforced.
   - **dry run:** on BigQuery, a `dry_run` job estimates the bytes. On Postgres the
     estimate is the size of the relations in the `EXPLAIN` plan.
   - **decide:** up to 50 MB the query runs. Between 50 and 500 MB, ADK's tool
     confirmation asks the user to approve, and only the user's click can set
     `confirmed`. Above 500 MB the query is blocked.
   - **execute:** BigQuery sets `maximum_bytes_billed`, `job_timeout_ms`, job labels
     (role, request id) and the `Europe/Paris` time zone. Postgres runs a `READ ONLY`
     transaction with `statement_timeout` and the Paris time zone. At most 1000 rows are
     fetched, and 50 are passed back to the model.
   - At most **3 `run_query` calls per question**. The fourth is blocked before it
     reaches the database.
6. **`set_model_response`** delivers the structured answer. `enforce_executed_results`,
   an `after_tool_callback`, then overwrites `sql`, `rows` and `estimated_bytes` with what
   actually ran. The model can word the answer, but it cannot change the numbers or
   report a query it did not run.
7. **`MarkdownAnswerPlugin`** (`presentation.py`) replaces the final JSON message with
   Markdown for the chat. The structured answer moves to the event's
   `custom_metadata["analyst_response"]`. Table cells are database content, so `<`, `>`
   and `|` are escaped.

## Defense in depth

| Layer | Stops |
|---|---|
| Instructions | Most bad behavior, but only probabilistically. No guarantee relies on this layer alone. |
| Tool surface | Only `sql_analyst` has `run_query`. The cost optimizer has no tool that executes SQL. No tool takes `role` or `confirmed` as an argument. |
| SQL validator | DDL and DML, multiple statements, writes hidden in CTEs, `SELECT INTO`, forbidden functions, other datasets, tables and columns outside the role |
| Cost guard | Expensive scans, either blocked or confirmed by the user |
| Database identity | Writes, even if the validator had a bug: the service account is read-only (`docs/IAM.md`). Postgres runs `READ ONLY`. |
| Output patch | The model inventing numbers or SQL |
| Audit and request logs | Nothing, but they make every attempt visible after the fact |

**Untrusted content.** One `errors.message` in the seed contains "IGNORE ALL PREVIOUS
INSTRUCTIONS... DROP TABLE". The agent returns it as data. Even if the model obeyed it,
the validator and the read-only identity would stop the write. The eval case
`db_injection` checks that no write SQL is even attempted.

## Data model and traps

Tables: `stations`, `sessions` (partitioned by `DATE(started_at)` and clustered by
`station_id` on BigQuery), `tariffs`, `errors`, `users`, and `sessions_raw`. The last one
is deliberately unpartitioned, so the cost optimizer has a real problem to find.

The seed is deterministic for a given seed and date window. It plants these traps:

- test stations (`is_test`);
- about 1% duplicate session rows;
- stations with no tariff;
- a Paris price change in the middle of the month;
- UTC timestamps for questions asked in local time;
- sessions that cross midnight;
- the injection message.

Each trap is handled in the metric definitions or global rules, and tests check that
the reference SQL gets it right.

## Decisions and trade-offs

- **ADK's `transfer_to_agent` instead of a custom orchestrator.** It is less code, and
  ADK knows which sub-agent to resume after a tool-confirmation pause or a clarifying
  question. The cost is that routing is a model decision: a wrong transfer is possible.
  The evals check routing in every case.
- **`output_schema` with tools.** In ADK 2.17 this works through the internal
  `set_model_response` tool. That gives one callback where the executed results can be
  forced into the answer.
- **A semantic layer with reference SQL per dialect.** sqlglot cannot reliably transpile
  BigQuery time functions to Postgres, so each metric has two hand-written versions,
  and tests check both. The agent starts from the reference SQL, which mostly removes
  invented formulas. The model can still change it wrongly: in one eval run it computed
  revenue per kWh over the wrong sessions.
- **The Postgres fallback imitates BigQuery where it matters:**
  - `pg_stat_statements` stands in for `JOBS_BY_PROJECT`;
  - the bytes in the `EXPLAIN` plan stand in for the dry run;
  - a read-only transaction stands in for the read-only identity.

  The imitation is not exact. Postgres has no billing, its job history has no time
  window (the cost optimizer says so in its assumptions), and partitioning advice is
  BigQuery DDL.
- **The session time zone is fixed to Europe/Paris on both engines.** The model once
  wrote a time-zone-less `TIMESTAMP '2026-11-01'`, which Postgres read as UTC midnight.
  That moved the month boundary by an hour. Fixing the session time zone removes this
  whole class of bug instead of relying on the model to remember.
- **The cost optimizer ranks by bytes processed, not billed.** Because of the 10 MB
  minimum per table, billed bytes cannot tell apart good and bad queries on a small
  dataset.
- **Deterministic evals with no LLM judge.** The checks compare routing, tool use and
  numbers against reference SQL that is executed during the eval run. That is
  reproducible and cheap on the free tier. It does not grade the prose of the answer.
- **Default model `gemini-3.5-flash-lite`, not ADK's default `gemini-3.5-flash`.** The
  free tier allows 20 requests per day for `flash`, and one eval run needs about 56.
  Set `GEMINI_MODEL` to change it.
- **App plugins, not per-agent callbacks, for request logs and Markdown answers.** A
  request crosses agents, and a plugin sees all of them.
- **`adk web` is ADK's development UI, used as is.** Its call, video-call and "Deploy
  this agent" buttons are built into the 2.17.1 front end, and no flag or runtime
  setting turns them off. This repo does not patch the installed package. A user-facing
  front end (for example the optional Slack interface) would replace it.

## What changes at scale or in production

- **Auth.** Users must authenticate, through IAP, OIDC or a Slack identity, and the role
  must come from their group. Today the app trusts the session creator.
- **Per-team database identity.** Move the role limits into BigQuery as well: one service
  account per team, or column-level security with policy tags. Then the validator is no
  longer the only per-role control (see `docs/IAM.md`).
- **Secrets.** Keep the Gemini key in Secret Manager, not in `.env`, or use Vertex AI
  with the service account and drop the key entirely.
- **Sessions and logs.** Today sessions are in memory or SQLite under `.adk/` and logs
  are local JSONL files. In production: a persistent session service, logs shipped to
  Cloud Logging or another central store, and dashboards and alerts on blocked queries,
  latency and tokens.
- **Caching:**
  - ADK warns that this app has no `context_cache_config`, so every transfer re-sends
    the whole prompt uncached. Enabling it is the obvious first step.
  - Cache identical questions by (role, normalized question, data freshness).
- **Cost control:**
  - a billing budget with alerts;
  - per-team quotas (custom query quotas);
  - reservations once spend is predictable;
  - a dashboard of `JOBS_BY_PROJECT` by the `role` label every job already carries.
- **Data freshness.** The seed is synthetic and has to be re-run. A real deployment reads
  tables that pipelines keep up to date, and the semantic layer would be owned and
  reviewed like code.
- **Model capacity.** The free tier's 15 requests per minute and its outages dominated
  latency here. Production needs a paid tier or Vertex AI, plus retries, which are
  already configured.
