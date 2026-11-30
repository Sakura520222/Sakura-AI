# Sakura AI repository guidelines

## Work in the repository

- Use CodeGraph first when `.codegraph/` exists and the task needs symbols, call paths, or change impact. Use `rg` for literal text and read files for details the index omits. Indexing is the user's choice.
- Sakura AI runs on Python 3.14+ with FastAPI and async SQLAlchemy. `backend/main.py` owns startup, `backend/api/` owns routes, and `backend/services/`, `models/`, and `workers/` own domain logic, persistence, and jobs. GitHub events enter `backend/api/webhook.py`. `backend/workers/review_worker.py` owns review execution, publication, and Check Runs.
- Write English identifiers and async-first code with four-space indentation. Keep route handlers thin and delegate to services. Use Loguru and the root `ruff.toml`. Unit tests use pytest and mock databases, Redis, GitHub, AI providers, and ChromaDB where appropriate.
- Use English Conventional Commits. Start feature branches from `develop` and target `develop` in PRs. Release and hotfix branches target `main`. Sync `main` back to `develop` afterward. Commit and push with user authorization and keep direct pushes off `main` and `develop`.
- In PRs describe behavior changes, validation, and configuration, database, or deployment impacts. Link related issues and include WebUI screenshots when applicable. Keep user-facing changes aligned in `README.md` and `README_EN.md`.

## Run and validate

```bash
uv sync --locked
uv run python -m backend.main
uv run python scripts/dev_bootstrap.py
uv run pytest -q
uv run ruff check .
uv run python run_ruff.py --check
git diff --check
```

- `uv sync` installs the editable `updater` package required by the full suite. The pip alternative is `python -m pip install -r requirements-dev.txt`. Keep `requirements.txt`, the root `pyproject.toml`, and `uv.lock` aligned, including the development groups and pip test manifest.
- Module startup supervises hot reload and restarts. Direct Uvicorn startup relies on the container or host to restart. Native updater builds use `updater/build/build.sh` and `run-fresh-runtime-smoke.sh`. Keep their Python 3.14 Bookworm pins aligned with the updater and release workflows.
- Source development supports Windows 11 x86_64, glibc Linux x86_64/arm64 (2.28+), and Apple Silicon macOS 14+. Keep portable tests enabled. Host Updater, sandboxd, and Landlock/seccomp isolation require Linux. Preserve native Windows handle-based workspace locks and secure path admission.
- `web/` is the React/TypeScript source. Use `npm ci --prefix web`, `npm run build --prefix web`, and `npm run e2e --prefix web` for frontend changes. Update both YAML locale catalogs and run `uv run python -m scripts.sync_webui_translations --check` for copy changes. Refresh API artifacts with `uv run python -m scripts.export_webui_schema` and `npm run api:types --prefix web`.
- Docker deployment uses `start.sh` and templates under `docker/` and `res/`. The Compose configurations use PostgreSQL and Redis. Sandboxd runs digest-pinned Agent images. Follow the [deployment guide](docs/DEPLOYMENT.md) and [runtime guide](docs/AGENT_HARNESS_RUNTIME.md).
- `docs/` is the VitePress source and `docs/README.md` its shared index. Build with `npm ci --prefix docs` and `npm run build --prefix docs`. Follow [site maintenance](docs/DOCS_MAINTENANCE.md) for publication, sidebar, repository links, and exclusion of `docs/superpowers/`.

## Architecture contracts

- Serve the WebUI from `/app/` using verified, version-matched assets from `.github/workflows/webui-build.yml`. Keep legacy links as redirects and `backend/webui/` for auth, SSE, callbacks, and SPA entry points. Render UI pages in React.
- Keep runtime overrides in `app_config`, defaults in Settings, and section keys under `strategy.*` and `label.*` with deep-merged defaults. Use `/api/v1/config-center` and `/app/settings/{category}`. Preserve explicit zero/empty values, field validation, resets, durable revisions, and cross-process reconciliation in `config_metadata.py`, `config_center_service.py`, `config_store.py`, and `config_runtime.py`.
- Keep deployment connection settings in `config/connection.json` and exclude them from backup restore, including the database and Redis URLs. Keep credentials and runtime files such as `config/connection.json`, `config/.setup-token`, and `.deploy/deployment.env` out of Git.
- Use `backend/core/time_service.py` and aware types from `backend/models/time_types.py` for timestamps. Register DB-backed background work with the database reset supervisor. Propagate cancellation and keep failures observable.
- Resolve provider capabilities and limits from account/model configuration and keep provider-specific wire handling in adapters. Use configured response inactivity handling and preserve compatible fallback and usage semantics.
- Keep `stable`/`development` image channel logic synchronized across `container_registry.py`, `build_info.py`, the updater registry, and WebUI version management.

## Notification Maintenance

Read [Notification Center](docs/NOTIFICATION_CENTER.md) before changing events, endpoints, delivery, subscriptions, migrations, or task transitions. Update it when the contract changes.

- Use `notification_events.emit_event` or `notification_business.emit_task_event` with the existing outbox and Provider registry. Keep external sends inside delivery providers and Telegram focused on private account binding.
- Commit each critical state transition with its event. Bulk writers must emit for rows they actually change. Preserve transactional admission, cancellation guards, and rollback/retry semantics. Import and migration sessions suppress historical events. Derive database deduplication from persistently identified resources, audiences, and execution rounds.
- Keep database claims, bounded leases, token fencing, durable attempts, endpoint-scoped retry budgets, and atomic fanout. Recheck exact endpoint ownership and eligibility on send/retry and current resource authorization at fanout, send, and history reads. Match GitHub identities case-insensitively. Agent access follows `started_by` or administrator scope and scans require an administrator.
- Preserve inbox defaults, explicit subscriptions for external delivery, and legacy announcement behavior. An empty authorized audience stays empty. Sensitive billing, security, or quota events exclude Webhooks and shared/unverified endpoints. Disabled endpoints stop delivery. Eligibility infrastructure failures stay retryable. Alert persistence failures must preserve quota denial and Redis MFA lockout behavior.
- Apply one network policy to Webhook registration, verification, testing, and delivery. Require public HTTPS on port 443, validate and pin DNS answers with TLS hostname checks, use the administrator allowlist, reject private and transition addresses and URL credentials/query/fragment, and disable redirects and environment proxies. Keep verification generation fences, atomic Email code checks, encrypted credentials, ownership challenges, and raw-body HMAC with replay checks. Restore endpoint imports without trusting old Webhook verification.
- Use `tests/test_notification_*` for regressions. For claim, transaction, or schema changes test both dialects with `test_notification_live_db_646.py`. After rebasing notification or shared infrastructure changes, run the full pytest, Ruff, formatter-check, and whitespace checks. Use authorized isolated recipients for delivery validation.

## Pricing and Billing

Follow [billing contracts](docs/billing-2.md) and keep the [acceptance evidence](docs/billing-2-acceptance.md) current.

- Use integer micro Credits for balances, reservations, and ledgers (1 Credit = 1,000,000 micro Credits). Use validated Decimal prices, FX, and costs. Sum unrounded charges and settle the upward-rounded cumulative delta. Validate gateway amounts in strict integer minor units.
- Maintain one current rate per account, provider, model, and call kind. Provider-wide prices apply to explicitly unbound calls. Keep exact pricing identities and MySQL NO PAD comparison. Use current prices for new attempts and keep admitted attempt rates, FX, markup, charging policy, and payer identity frozen for settlement and replay.
- Charge measured usage for the effective fallback account/model. Canonicalize `chat_stream` to `chat` for price lookup and retain the actual call kind for evidence. Keep compression, embedding, and rerank rates separate. Validate embedding batches and rerank results inside the metered attempt. Request streamed Usage by capability, preserve provider cache/reasoning counters, and reconcile missing, incomplete, or conflicting evidence distinctly from measured zero.
- Preserve append-only ledgers, reservations, debt, source entitlements, purchased snapshots, and audit records. Use database uniqueness and consistent lock order for replay and concurrent settlement. Use current locking reads for MySQL repeatable-read races and savepoints for redeem conflicts. Keep billing ownership independent of client-supplied IDs and keep wallet/history available when payment entry points are disabled.
- Match refunds to the exact provider, receipt, amount, and currency. Handle verified terminal receipts, holds, proportional rounding, schedule repair, and ambiguous outcomes without replaying external refunds. Use shared CSRF for cookie-authenticated replays. Keep adjustment audits atomic with new financial transactions and report committed effects after commit.
- Carry billing operation, feature, and payer correlation and safe accounting counters. Test with isolated prices and mocked payment gateways, including account isolation, frozen attempt rates, cumulative settlement, incomplete usage, and replay.

## Logging and Observability

- Use the shared `logging_bridge.py` sinks and `log_context.py` correlation, preserving standard LogRecord source, aware time, and live Settings levels. Bind locally generated request IDs and persisted Activity IDs across the full worker and model attempt. Keep serialized JSON Lines and authorized bounded Activity lookups.
- Preserve traceback identity and propagate cancellation. Use Loguru's exception API and keep local-variable dumps disabled. Apply `log_sanitizer.py` before formatting, queueing, or persistence, including `sanitize_exception_text` before copying or truncation. Scope concrete credentials with `sensitive_log_scope` through retries and stream cleanup and preserve redaction through escaping exception chains and groups.
- Isolate context across tasks, thread calls, and async-generator yields/close. Keep logging modules restart-only and Settings updates live. Preserve rotation, retention, and Docker log budgets and keep active logs in place.
- Store the Setup token privately from creation with atomic publication beside the active connection config. Use POSIX mode `0600` or a protected non-inheritable Windows handle and DACL. Keep tokens out of application and Docker logs. Revoke the memory token on completion and preserve committed Setup state if file cleanup fails.
- For logging changes exercise console and serialized sinks, encoded and scoped secrets, source/traceback, re-logging after scope exit, async isolation, and Activity correlation. Reuse logging, operational log, hot reload, and Setup token tests.

## Code Review Rules

- Check the changed behavior against the PR or Issue and these contracts. Report actionable failures with a concrete scenario. Cover concurrency, retries, cancellation, webhook ordering, publication receipts, and failure paths.
- Preserve public API compatibility and authorization, exact repository scope, secure backups, and validated schema transitions. Keep provider-specific limits and credential handling in the owning layer.
- Verify the failure mode and a valid counterexample. Use Ruff and pytest for deterministic style checks and the relevant browser, database, or sandbox fixture for runtime claims.
