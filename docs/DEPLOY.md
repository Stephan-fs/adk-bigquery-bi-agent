# Deploy to Google Cloud Run

This guide puts the assistant on Cloud Run with BigQuery as the backend. It takes about
15 minutes. Every command was checked against the help of `gcloud` 596. The container
was tested locally in the same configuration (see [What was tested](#what-was-tested)).
The repo has not been deployed to a live Cloud Run service yet: the author's project
runs in the BigQuery sandbox, which has no billing account.

## What you get

```mermaid
flowchart LR
    you[You: browser] -->|localhost:8080| proxy[gcloud run services proxy<br/>adds your Google identity]
    proxy -->|IAM: roles/run.invoker| run[Cloud Run service voltgrid-bi<br/>container from ./Dockerfile]
    run -->|runs as voltgrid-bi-agent SA<br/>no key file| bq[(BigQuery dataset voltgrid)]
    run -->|GOOGLE_API_KEY from Secret Manager| gemini[Gemini API]
    run -->|JSON logs on stdout| logging[Cloud Logging]
```

- **The same image as local Docker.** It is built from the repo's `Dockerfile` by Cloud
  Build. The container listens on the port Cloud Run gives it in `$PORT`.
- **Private.** Only Google accounts with `roles/run.invoker` can call it, and you reach
  it through a local proxy. This matters: `adk web` has no login of its own. ADK warns
  about it at startup ("any client that can reach it can read, modify, and delete any
  user's sessions").
- **Least privilege.** The service runs as the read-only service account from
  [IAM.md](IAM.md). Cloud Run gives the container that account's credentials through
  Application Default Credentials. There is no key file and no impersonation.
- **No secret in the image or in env files.** The Gemini key lives in Secret Manager and
  reaches the container as the `GOOGLE_API_KEY` environment variable.

## Before you start

1. **Billing enabled on the project.** Cloud Run, Cloud Build, Artifact Registry and
   Secret Manager need it; the BigQuery sandbox does not have it. Check:
   ```bash
   gcloud billing projects describe $PROJECT --format="value(billingEnabled)"
   ```
   Set a budget alert at the same time (Billing → Budgets & alerts).
2. **BigQuery mode works locally.** The dataset is seeded (`make seed` with
   `BACKEND=bigquery`), and the service account exists with the roles in
   [IAM.md](IAM.md). `make test-bq` passes.
3. **Your own account can deploy.** Owner of the project is enough. Deploying with
   `--service-account` also needs permission to act as that account
   (`roles/iam.serviceAccountUser`), which Owner includes.

## 1. Set variables

```bash
PROJECT=your-project-id
REGION=europe-west1            # any Cloud Run region; europe-west1 is close to BigQuery EU
SA=voltgrid-bi-agent@$PROJECT.iam.gserviceaccount.com
gcloud config set project $PROJECT
```

## 2. Enable the APIs

```bash
gcloud services enable run.googleapis.com cloudbuild.googleapis.com \
  artifactregistry.googleapis.com secretmanager.googleapis.com
```

## 3. Put the Gemini key in Secret Manager

```bash
read -rs GEMINI_KEY            # paste the key, press Enter; it is not echoed or saved in history
printf '%s' "$GEMINI_KEY" | gcloud secrets create gemini-api-key --data-file=-
unset GEMINI_KEY

# Only the service account may read it.
gcloud secrets add-iam-policy-binding gemini-api-key \
  --member="serviceAccount:$SA" --role=roles/secretmanager.secretAccessor
```

## 4. Deploy

Run from the repo root:

```bash
gcloud run deploy voltgrid-bi \
  --source . \
  --region $REGION \
  --service-account $SA \
  --no-allow-unauthenticated \
  --set-secrets GOOGLE_API_KEY=gemini-api-key:latest \
  --set-env-vars BACKEND=bigquery,GOOGLE_CLOUD_PROJECT=$PROJECT,BQ_DATASET=voltgrid,BQ_LOCATION=EU,VOLTGRID_ROLE=finance,REQUEST_LOG_PATH=/dev/stdout,AUDIT_LOG_PATH=/dev/stdout \
  --memory 1Gi \
  --max-instances 1
```

What each flag is for:

| Flag | Why |
|---|---|
| `--source .` | Upload the repo and build it with its `Dockerfile` in Cloud Build. `.gcloudignore` keeps `.env`, `.venv`, logs and local sessions out of the upload. If gcloud asks to create an Artifact Registry repository for the image, answer yes. |
| `--service-account` | The identity of the running container: the read-only BigQuery account. Without it, Cloud Run uses the default compute account, which in many projects has the broad Editor role. |
| `--no-allow-unauthenticated` | Callers need `roles/run.invoker`. The service is not public. |
| `--set-secrets` | Read the key from Secret Manager at startup. `latest` picks up a rotated key on the next deploy or new instance. |
| `--set-env-vars` | The same variables as `.env`. `BQ_IMPERSONATE_SERVICE_ACCOUNT` is **not** set: the container already *is* the service account. `REQUEST_LOG_PATH` and `AUDIT_LOG_PATH` send the JSON logs to stdout, which Cloud Run forwards to Cloud Logging. |
| `VOLTGRID_ROLE=finance` | One service serves one in-app role (see [Limitations](#limitations)). |
| `--memory 1Gi` | Room for Python, ADK and query results. |
| `--max-instances 1` | Sessions are kept in memory (see Limitations), so all requests must reach the same instance. It also caps cost. |

No `--port` is needed: Cloud Run sets `$PORT` and the container's `CMD` listens on it.

## 5. Open it

```bash
gcloud run services proxy voltgrid-bi --region $REGION --port 8080
```

Then open <http://localhost:8080/dev-ui/?app=bi_assistant>. The proxy signs every
request with your Google identity. Stop it with Ctrl+C.

To let a colleague in:

```bash
gcloud run services add-iam-policy-binding voltgrid-bi --region $REGION \
  --member="user:colleague@example.com" --role=roles/run.invoker
```

## 6. Read the logs

```bash
gcloud run services logs read voltgrid-bi --region $REGION --limit 50
```

Each question produces one `"event": "request"` line (route, latency, tokens, bytes) and
one `"event": "query"` line per SQL attempt (role, SQL, estimated and billed bytes,
allowed or blocked). They are the same records `make stats` reads locally.

## Update, roll back, remove

- **Update:** run the same `gcloud run deploy` command again. It builds a new revision
  and moves traffic to it when it starts.
- **Roll back:** in the Cloud Run console, Revisions → pick the previous one → Manage
  traffic.
- **Remove everything:**
  ```bash
  gcloud run services delete voltgrid-bi --region $REGION
  gcloud secrets delete gemini-api-key
  ```
  The built images stay in Artifact Registry (repository `cloud-run-source-deploy` if
  gcloud created it); delete them there to stop paying for storage.

## Cost

- **Cloud Run** bills only while it handles requests (no minimum instances are set). The
  pricing page lists a monthly free tier per billing account; for request-based billing
  it is 180,000 vCPU-seconds, 360,000 GiB-seconds and 2 million requests.
- **Cloud Build and Artifact Registry** are billed separately: one build per deploy, and
  image storage.
- **BigQuery** keeps the app's own limits: a dry run before every query and
  `maximum_bytes_billed` on every job (see README, Guardrails).
- **Gemini** uses whatever tier your API key has.

## Limitations

These are the same as for local `adk web`, and they are why the service is private and
small:

- **`adk web` is a developer UI.** It has no login, and it shows ADK's own buttons
  (call, video, "Deploy this agent") that do nothing here. IAM plus the proxy stands in
  for authentication.
- **Sessions live in memory.** In the container `/app/src` is read-only, so ADK logs
  "using in-memory services". A new revision or a restart clears the chat history. A
  persistent session store (for example a database through ADK's session service) is a
  production change, not part of this repo.
- **One role per service.** The role comes from `VOLTGRID_ROLE`. To serve operations and
  marketing too, deploy more services with a different `VOLTGRID_ROLE`, for example
  `voltgrid-bi-ops`, and give each team invoker rights on its own service. Mapping a
  signed-in user to a role is a production change.

## Why not `adk deploy cloud_run`

ADK has its own deploy command. It generates a Dockerfile and copies the agent folder.
This repo is a package with a `src/` layout, a lock file and data files read at runtime,
and its `Dockerfile` is the one already tested locally and in Docker Compose. Deploying
that same Dockerfile keeps one build path instead of two.

## What was tested

On 2026-12-20 the image was built from this Dockerfile and run locally the way Cloud
Run runs it:

- **Same settings.** `PORT=8080`, `BACKEND=bigquery`, the logs on stdout, and the
  environment variables above.
- **Credentials.** The credentials were the developer's ADC impersonating the service
  account; on Cloud Run the attached service account replaces that.
- **Result.** The container listened on 8080 as the non-root user `app`. It answered the
  lost-revenue question with €11,534.92 and 56 unpriced sessions, the same as the
  reference. BigQuery estimated 1,004,976 bytes and billed 31,457,280: the sandbox
  minimum of 10 MB per table. The request and query records appeared as JSON lines in
  the container log.
