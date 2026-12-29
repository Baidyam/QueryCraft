# Release and deploy

How code becomes a running service: images, scanning, environments, migrations,
smoke tests, rollback and scheduled jobs. The pipeline is in
[`.github/workflows/release.yml`](../.github/workflows/release.yml) and
[`deploy.yml`](../.github/workflows/deploy.yml). It is platform neutral: it
pushes images and calls a deploy webhook, so the same files work for Render,
Railway, Fly.io (through a small relay) or one VM running Docker Compose.

```mermaid
flowchart LR
  PR[Pull request] --> CI[CI: lint, types, unit, integration, eval gate]
  CI -->|merge to main, CI green| IMG[Build api + ui images]
  IMG --> SCAN[Trivy scan: fail on fixable HIGH/CRITICAL]
  SCAN --> PUSH[Push to GHCR, SBOM + provenance]
  PUSH --> STG[Deploy staging: webhook, wait for git sha, smoke test]
  TAG[Tag v1.2.3] --> IMG
  PUSH -->|tag only, reviewer approves| PROD[Deploy production]
```

## Images

| Image | Built from | Runs as |
|---|---|---|
| `ghcr.io/<owner>/querycraft-api` | `Dockerfile` | non-root `app`, `querycraft serve`; also the image for one-off jobs (`migrate`, `audit-prune`, `load`) |
| `ghcr.io/<owner>/querycraft-ui` | `serving/ui.Dockerfile` | non-root `app`, Streamlit |

Tags: `sha-<7 chars>` on every build (immutable, what deploys use), `main` for
the latest main build, and `1.2.3` + `1.2` for release tags. Every image has
an SBOM, a build provenance attestation (`gh attestation verify`), and
`GIT_SHA` baked in, which `/healthz` reports.

**Build, scan, then push.** The image is built and loaded locally first and
scanned with Trivy. A HIGH or CRITICAL vulnerability *that has a fix* fails the
job before anything reaches the registry (unfixable ones would block every
release without anything to do). Third-party actions are pinned to commit SHAs,
not tags, so a hijacked tag can't run code in the release job.

## Environments

| | staging | production |
|---|---|---|
| Trigger | every green push to `main` | a `v*.*.*` tag, or a manual run |
| Approval | none | required reviewers on the GitHub environment |
| Variable (repo) | `STAGING_URL` | `PRODUCTION_URL` |
| Secret (environment) | `DEPLOY_HOOK_URL` | `DEPLOY_HOOK_URL` |

**Until those are set, the deploy jobs are skipped** and the workflow only
publishes images. Setting up a host means:

1. Create the service on the platform from the `querycraft-api` image (and
   `querycraft-ui`), with the secrets below in the platform's secret store.
2. Set its *release / pre-deploy command* to `querycraft migrate`.
3. Add the platform's deploy webhook as `DEPLOY_HOOK_URL` in the GitHub
   environment and the public URL as `STAGING_URL` / `PRODUCTION_URL`.
4. On `production`, add required reviewers.

**Runtime secrets** (platform secret store, never in the image or in GitHub):

| Service | Needs |
|---|---|
| api | `READER_DATABASE_URL`, `APP_DATABASE_URL`, `REDIS_URL`, `OPENROUTER_API_KEY`, `LLM_SPEND_STORE=postgres`, `METRICS_PORT`, optional Langfuse keys |
| ui | `QUERYCRAFT_API_URL`, optional `QUERYCRAFT_API_KEY` (shared demo key) |
| release command and retention job | `ADMIN_DATABASE_URL`, `APP_DATABASE_URL`, `APP_DB_PASSWORD`, `GRAFANA_DB_PASSWORD` |

The API never gets the admin URL (least privilege, see
[OBSERVABILITY.md](OBSERVABILITY.md#who-can-do-what-least-privilege)).

## What a deploy does

1. **Trigger:** POST `{"tag": "sha-abc1234", "sha": "<full sha>"}` to the
   webhook.
2. **Migrate:** the platform runs `querycraft migrate` before starting the new
   containers. Migrations are additive only (new tables, columns and grants;
   never a drop or rename in the same release), so the old version keeps
   working while they run, and during a rolling update.
3. **Wait for the new build:** poll `/healthz` until its `git_sha` is the one
   shipped (10 minutes max). This catches "the deploy said OK but the old
   containers are still serving".
4. **Smoke test:** `/readyz` must pass (database pools, Redis, audit DB), and
   `POST /v1/ask` without a key must return 401: auth is on. The smoke test
   spends no LLM money. A paid end-to-end check is the eval, run on purpose.

**Rollback:** redeploy the previous `sha-` tag (a manual run of the platform's
deploy, or `workflow_dispatch` with that ref). Because migrations are
additive, the previous version runs on the newer schema.

## Scheduled jobs

| Job | Command | Schedule | Role |
|---|---|---|---|
| Audit retention | `querycraft audit-prune` | daily | admin |

Run it with whatever schedules jobs where the service lives: the platform's
cron feature, a Kubernetes CronJob, or on one VM:

```bash
docker compose --profile tools run --rm retention
```

(`17 3 * * *` in the host's crontab.) Each run is recorded in
`audit.maintenance_runs`, and Grafana alerts when questions older than the
retention window are still stored, or the last run failed
([OBSERVABILITY.md](OBSERVABILITY.md#privacy-and-retention)).

## Checklist before the first public deploy

- [ ] Rotate the OpenRouter key (an old one was exposed during development)
      and set a hard spend limit on the provider account as well as `LLM_BUDGET_USD`.
- [ ] New database passwords for every role, from the platform's secret store.
- [ ] `ENVIRONMENT=production` (refuses default passwords and missing secrets at startup).
- [ ] TLS terminated by the platform; the API is never exposed without it.
- [ ] `METRICS_PORT` reachable only from Prometheus (private network), never public.
- [ ] Backups and point-in-time recovery on the managed Postgres.
- [ ] Grafana contact point set (`ALERT_WEBHOOK_URL` and/or `ALERT_EMAILS` with `SMTP_*`) and one alert tested end to end.
- [ ] Retention job scheduled and its first run visible in `audit.maintenance_runs`.
