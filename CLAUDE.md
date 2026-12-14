# CLAUDE.md

Guidance for working in `nsi-orchestrator`. See [README.md](README.md) for the product/architecture
overview; this file is the working reference for commands, conventions, and the patterns specific to
this codebase.

## What this is

An [orchestrator-core](https://github.com/workfloworchestrator/orchestrator-core) 5.7.x application
(imports under `orchestrator.core.*`) that manages the lifecycle of five products — Topology,
SwitchingService, STP, SDP, and MultiDomainPoint2Point (MDP2P) — over the
[nsi-dds-proxy](https://github.com/workfloworchestrator/nsi-dds-proxy) (topology source) and the
[nsi-aggregator-proxy](https://github.com/workfloworchestrator/nsi-aggregator-proxy) (its NRM).
Python 3.13, managed with `uv`.

## Commands

```shell
uv sync                                            # install runtime + dev deps
export DATABASE_URI=postgresql+psycopg://nsi:nsi@localhost/nsi
uv run python main.py db upgrade heads             # apply migrations
OAUTH2_ACTIVE=false uv run uvicorn wsgi:app --port 8080  # run the API (auth off for local dev)
uv run ruff check . && uv run ruff format --check . # lint + format
uv run mypy .                                      # types (strict, whole tree except migrations)
env -u DATABASE_URI uv run pytest                  # tests, against a throwaway nsi-test DB
```

**Export `DATABASE_URI` before `db`/`generate`, never before `pytest`.** Without it, `db`/`generate`
fall back to orchestrator-core's built-in `nwa:nwa@localhost/orchestrator-core`, a different, drifted
scratch DB. pytest's integration harness **drops** and recreates whatever DB `DATABASE_URI` names,
and only defaults it to `nsi-test` when it is unset; run with the dev URI exported, it wipes the
local dev DB `nsi`. Both need the pgvector extension.

## Layout

- `products/product_blocks/`, `products/product_types/` — the domain model (one module per block /
  product). `products/services/description.py` builds the human-readable subscription description via
  a `singledispatch` registered per product/block type.
- `workflows/<product>/` — `create`/`modify`/`validate`/`terminate` (+ `reconcile` for STP; +
  `provision`/`release`/`reconcile`/`retry_reservation` for MDP2P), plus
  `workflows/<product>/shared/forms.py` for the form selectors and block lookups. All instances are
  registered in `workflows/__init__.py`.
- `workflows/mdp2p/shared/ero.py` — derives the NSI Explicit Route Object from the included SDPs.
  Pure, no I/O; `network_of` mirrors nsi-pce's `SimpleStp.parseNetworkId` (first **six** colon
  components, `?vlan=` stripped first).
- `workflows/tasks/` — system tasks (`Target.SYSTEM`, `@task()`).
  `validate_aggregator_against_subscriptions.py` compares the aggregator's live reservations against
  the MDP2P `connection_id`s in both directions — the one direction `validate_mdp2p` cannot see,
  since it walks outward from a subscription. Worth doing for the aggregator and *not* the DDS: the
  aggregator-proxy speaks for a single requester NSA, so a connection without a subscription is
  anomalous, whereas an unsubscribed DDS entry is the normal state of every ANA peer's topology.
  Terminated reservations are excluded (their subscriptions are terminated too, so they are already
  outside `subscribed_values`), and a failed fetch aborts as plain `failed` rather than diffing
  against nothing.
  `settings.ignored_connection_ids` suppresses known orphans — the aggregator-proxy's list is closed
  per *requester NSA*, not per client, so anything else talking to that proxy (a manual call, the
  automation UI) also lands in it. The list applies to the reservation-without-subscription direction
  only: a subscription whose reservation vanished is a different, more serious fault and must not be
  silenced by an id that was once an accepted orphan.
  `validate_upas_against_vlans.py` compares the VLANs each uPA holds with the VLANs the aggregator's
  reservations hold (the same view `vlans_in_use_by_stp` gives the create form). The uPAs come from
  the aggregator-proxy's `GET /providers`, so the peering rule lives only in the proxy; each is asked
  through `/providers/{nsaId}/reservations`, which queries it as the aggregator. Only subscribed STPs
  count; everything else on a uPA is not ours to administer. Every VLAN on those STPs is compared,
  not only those in the DDS `label_group`: a uPA only grants VLANs within the STP's range, so one
  outside it predates a range change and gets its own report section instead of being invisible.
  The comparison is over `(stp_id, vlan)` pairs; only once it finds drift are the pairs mapped back
  to the reservations holding them (`vlans.Holder`), one `Finding` per STP and holder. A path's ends
  are normally also its first and last segment's outer ends; `reservation_held_vlans` names such a
  pair once, by the segment, whose child connection id is what the uPA knows. The findings go into
  the error message and, structured, into the step's `details` (`InconsistentDataError`'s second
  argument). In tests, run the task only once per test: a failed step rolls back the test's
  transaction, including the seed subscriptions, so a second run sees none.
  A uPA reservation holds its VLAN by SuPA's own rule (`job/reserve.py`): lifecycle not
  `Failed`/`PassedEndTime`/`Terminated` and reservation `ReserveHeld`/`Committing`/`Start`. That
  differs from the aggregator side on purpose: a `FAILED` aggregator reservation keeps its VLANs
  until terminated, but SuPA frees them at once, so those pairs get their own report section
  instead of showing as missing on the uPA. A uPA reservation is not filtered on `requesterNSA`, so
  a VLAN another requester holds on one of our STPs is reported too: the create form would offer it.
  A proxy outage is left to propagate, so it ends as plain `failed` rather than as drift.
- `workflows/mdp2p/shared/vlans.py` — the VLAN accounting the MDP2P forms and the uPA task use:
  VLAN spec parsing, `subscribed_stps`/`subscribed_sdps`, and which `(stp_id, vlan)` pairs aggregator and uPA
  reservations hold (both rules side by side). It imports no form machinery, so a system task can
  use it without loading the form stack. `vlans_outside` lists the VLANs MDP2P subscriptions store
  on an STP outside a range: `reconcile_stp` refuses such a range, `validate_stp` reports one.
- `schedules.py` — this project's cron entries, registered through core's schedule API by the
  `scheduler load-project-schedule` command that `main.py` attaches to core's `scheduler` sub-app.
  It runs as its own scheduler init container, after the one that loops on `load-initial-schedule`
  until the DB and Redis are up. Deliberately not chained into that loop: only the first command
  needs the wait, so the second fails fast and a permanent failure — an unregistered workflow name,
  an unrun migration — crashloops naming the cause rather than printing `waiting for db/redis...`
  forever. It must run from that singleton and not the multi-replica API app:
  `add_unique_scheduled_task_to_queue` is not safe for concurrent use. Times are staggered off core's
  00:10 / 02:30 and off the `:00`/`:30` marks. This is **not** the deprecated `@scheduler` decorator;
  it drives the same API the UI does. `load_schedules` takes at most one schedule per workflow. It
  skips a schedule whose workflow is unknown and returns its name; the command raises on it after
  the known schedules have been queued, so a rerun queues them again until a scheduler has run (see
  the idempotency note below).
- `workflows/shared.py` — cross-product helpers: the form helpers `create_summary_form`/
  `modify_summary_form`, `raise_form_validation_error` and `fetch_for_form` (wraps a proxy fetch so a
  proxy error surfaces as a `FormValidationError` instead of a crashed step), and the subscription
  lookups by resource value (`subscribed_values`, `subscription_id_for_value`, and the bulk
  `subscription_ids_for_values`/`subscription_descriptions_for_values`), which tasks use too.
- `services/` — `dds_proxy.py` and `aggregator_proxy.py` (httpx clients returning pydantic models);
  `edge_auth.py` factors the shared mTLS / dev-header `client_kwargs` both use.
- `workflows/mdp2p/shared/fsm.py` — the python-statemachine connection FSM
  (`CREATED→RESERVED→ACTIVATED`, `terminate`→`TERMINATED`, any step→`FAILED`, `retry`→`CREATED` from
  `FAILED`), persisted on `vc.state`. Note this is the orchestrator's local view; the
  aggregator-proxy has its own, larger state machine (`RESERVING`, `TERMINATING`, … too)
  and knows nothing about `retry` — to it that is a terminate plus a new reserve.
- `templates/` — generator input YAMLs (data model only), one per product.
- `tests/` — unit tests (mocked proxies); `tests/workflows/` — DB-backed end-to-end tests.

## Patterns specific to this repo

- **Auth gate (`auth.py` + `wsgi.py`).** A coarse in-process check plugged into orchestrator-core's
  `AuthManager`, matching the token's `groups_claim` (default `eduperson_entitlement`) against two
  tiers: `settings.write_groups` for all of REST and the GraphQL mutations, `settings.read_groups`
  (unioned with the writers) for the GraphQL queries. `GroupGateGraphql` tells the two apart via
  oauth2-lib's `method` discriminator (see `auth.py`); anything that is not `"QUERY"` falls through
  to the write set, so a new discriminator fails closed. The gate fails closed and bypasses only
  when `OAUTH2_ACTIVE` is off. `wsgi.py` also disables the docs/GraphiQL/introspection schema surface
  and **refuses to boot** when `OAUTH2_ACTIVE` is on but `OAUTH2_AUTHORIZATION_ACTIVE` is off or
  `write_groups` is empty (orchestrator-core's GraphQL layer silently skips authz when that flag is
  off). `OAUTH2_ACTIVE` defaults on, so local dev runs with `OAUTH2_ACTIVE=false`; the real groups live
  in deployment config, never in the source default. Note oauth2-lib's `MUTATIONS_ENABLED` defaults to
  `False`, so today the mutation branch is never reached — it is the safety net for when that flips.
  Core 5.7.1 applies the same query checks to federation's `_service` and `_entities`.
  oauth2-lib 3.2.1 resolves authorization paths from schema field names regardless of aliases.
  `tests/test_auth.py` shares one Strawberry schema across query, mutation and federation cases,
  with a fresh recording gate per test. Only the deliberately unresolvable path uses synthetic
  resolver metadata.
- **Async aggregator operations use `callback_step`.** reserve/provision/release/terminate fire a
  request with a `callback_route` (`retry_reservation` chains a terminate and a reserve, the first
  behind a `conditional`), the aggregator-proxy POSTs the result back, and the validate step
  reads it from `callback_result` (terminate's logs it and sets a deadline, see below).
  `callback_step(...)` is a single `step_group` in `workflow.steps`
  (it is *not* expanded into sub-steps); the awaiting state carries
  `__sub_step == "<group> - Await callback"`. Each passes `timeout=settings.aggregator_callback_timeout`
  (540s) as a backstop. In core 5.7.1, manual resume returns HTTP 409 while `AWAITING_CALLBACK`;
  a valid callback can advance the process, and an operator can abort it. A missed callback
  becomes retryable only when `task_validate_awaiting_callbacks` marks the step failed.
  `load-initial-schedule` registers that sweep to run every 30 seconds. **Retrying a callback
  step replays the whole group, so the action step re-fires the request** — the aggregator-proxy
  handles that idempotently (reserve dedups on `globalReservationId`; provision/release/terminate
  re-deliver when already in the target state).
- **Workflow input pages** (list of form pages): create `[{product}, {fields}, {summary}]`; modify
  `[{subscription_id}, {fields}, {summary}]`; validate/reconcile `[{subscription_id}]`; terminate
  `[{subscription_id}, {}]`. The last page we define subclasses `SubmitFormPage` (`hasNext` false:
  the UI shows Start workflow), every earlier one `FormPage` (Next). The first page comes from core
  and carries no `meta`, which the UI reads as `hasNext` false too.
- **Read-only "show the subscription" field**: `SubscriptionId = Annotated[DisplaySubscription,
  Field(UUID(subscription_id))]`. Wrap the default in `UUID(...)` — `DisplaySubscription` is UUID-typed,
  and a raw `UUIDstr` default makes pydantic warn "Expected uuid" on serialization.
- **State-gating** (e.g. provision only when RESERVED) happens in the form generator via
  `raise_form_validation_error(...)`, not in a workflow step, so the user sees it before the run starts.

- **The version is the git tag; never edit it.** `pyproject.toml` is `dynamic = ["version"]` with
  setuptools-scm, so a tag builds `0.3.0` and any other commit builds `0.3.1.dev<n>+g<sha>`. The
  container build has no `.git`, so `container.yml` resolves the version on the runner and passes
  `--build-arg VERSION`, which the `Dockerfile` exports as
  `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_NSI_ORCHESTRATOR`. Omitting it fails the build by design. `uv.lock`
  records the project as `(dynamic)` and so does not churn per commit. See README **Versioning**.

- **The dependency cooldown is set twice.** `exclude-newer = "8 days"` in `pyproject.toml` and
  `minimumReleaseAge` in `.github/renovate.json` must stay equal. uv enforces it on indirect
  dependencies, which Renovate cannot. An urgent fix younger than that needs a temporary
  `exclude-newer-package = { <pkg> = false }`. Lock file maintenance sets `minimumReleaseAge` to
  `null`: it has no release timestamp, so Renovate would keep `renovate/stability-days` pending
  forever and never automerge it.

- **The scheduler queue is the Redis security boundary.** Core 5.7.1 checks that a queued schedule's
  `workflow_id` matches `workflow_name`. Scheduler jobs still run outside the OIDC group gate,
  so restrict Redis write access. `redis.passwordSecret` puts a password on the bundled Redis
  and into `CACHE_URI` (`redis://:$(REDIS_PASSWORD)@…`, built by the `redisEnv` helper, whose password
  entry must come before `CACHE_URI`). Keep the password a hex string so the URL stays valid.
- **Register a system task with `create_task`, not `create_workflow`.** It belongs to no product, so
  it must not be linked into `products_workflows`. `create_task` inserts `target='SYSTEM'` and
  `is_task=TRUE` itself, and requires a `description` (`workflows.description` is `NOT NULL`).
- **Every registered workflow and task needs an entry under `workflow` in
  `translations/en-GB.json`.** Core's nightly `task_validate_products` fails on any name missing
  there; `tests/test_translations.py` runs the same lookup.
- **`load-project-schedule` is only idempotent once a scheduler has run**, exactly as for core's
  `load-initial-schedule`: `add_unique_scheduled_task_to_queue` dedups against the
  `workflows_apscheduler_jobs` linker table, which is written when the scheduler drains the queue.
  Against a database whose scheduler has never run, each invocation queues the job again.
- **`terminate_mdp2p` accepts `TERMINATED`, and skips the aggregator when it sees it.** `reconcile_mdp2p`
  syncs `vc.state` to whatever the aggregator reports, `TERMINATED` included, so a connection ended
  outside this orchestrator lands there. While terminate refused that state there was no workflow able
  to close the subscription — core ships no force-terminate task — and reconcile, the natural response
  to the drift, was what stranded it. The FSM has no transition out of `TERMINATED` either, so the
  callback group is skipped rather than run.
- **Terminate trusts the aggregator's state, not the callback.** A child that never answers leaves the
  aggregator terminating, and the proxy's callback then says `TERMINATING`. So `terminate_at_aggregator`
  follows the callback group with the `confirm_terminated` retrystep, which reads the reservation
  back and, unless it is `TERMINATED`, sends terminate again without a `callbackURL` and raises; the
  process goes `waiting` and core's `task_resume_workflows` retries it hourly. It is a retrystep,
  not a failing validate step, because a failed process waits for a manual retry, which would replay
  the whole callback group (see above) and await a new callback. The wait is bounded:
  `process_terminate_result` puts a deadline (`terminate_confirm_timeout`, 24 h) in the state, since a
  retrystep that raises is rerun from the state before it and cannot count attempts. Past it,
  `fail_after_deadline` turns a `confirm_terminated` that is still waiting, whatever kept it from
  succeeding, into a failed step. The last attempt still reads and resends, and so does retrying the
  failed step, which sits outside the callback group and replays nothing.
- **A scheduled task that fails by design must not carry `run_predicate=no_uncompleted_instance`.**
  The predicate counts `failed` / `inconsistent_data` / `api_unavailable` as uncompleted, and
  `task_clean_up_tasks` only reaps `completed`, so the first failure would block every later run —
  silently, logged at INFO by the scheduler. A nightly cron cannot overlap a task that takes seconds.
- **A per-subscription check belongs in the product's `validate_*` workflow, not in a system task.**
  A failed validation takes the subscription out of sync, and core's `task_validate_subscriptions`
  skips those, so it fails once rather than every night. A system task adds a failed run each night
  until the drift is fixed; the aggregator and uPA tasks accept that, since their findings need not
  belong to one subscription.
- **Raise `InconsistentDataError` for drift, not `AssertionError`.** Since orchestrator-core 5.4.0
  (#1882) `_default_process_func` in `services/processes.py` maps only `InconsistentDataError` to
  `ProcessStatus.INCONSISTENT_DATA`; an `AssertionError` lands in plain `failed`, and the default
  handler no longer sets a NOC assignee at all. Before 5.4.0 it was the other way round. A proxy
  `RuntimeError` (`DdsProxyError` / `AggregatorProxyError`) lands in plain `failed` too; let it
  propagate rather than wrap it, so an outage is not reported as drift. Every `validate_*` workflow
  and every system task follows this (they are all registered with `is_task`, which the mapping
  requires); `test_tasks.py` pins core's mapping so an orchestrator-core upgrade that changes it
  fails the suite.

## Gotchas

- **Capacity is Mbit/s throughout; NML/DDS is bit/s.** `DdsServiceTerminationPoint.capacity_bits` is
  the raw wire value — always store and compare via `capacity_mbits`.

- **Don't name a product-block field `description` or `label`** — both collide with
  `ProductBlockModel`'s own fields (`description` is the editable block description; `label` is an
  instance field that makes `Block.new(label=...)` raise). The VC uses `circuit_description`; the SAP
  stores its VLAN as `vlan`.
- **Mocking proxies in tests**: patch the single `services.dds_proxy._fetch` for the DDS. For the
  aggregator, the workflow modules call `aggregator_proxy.<fn>` (module attribute → patch
  `aggregator_proxy.<fn>`), **but `workflows/mdp2p/shared/forms.py` does
  `from services.aggregator_proxy import list_reservations`** — an import-by-name binding that must be
  patched on the `forms` module, not on `aggregator_proxy`, or the create form hits the real aggregator.
- **The ERO names one STP per SDP, the end facing the source**, in the user's selection order. The
  PCE derives the far end itself. Naming the wrong end is *not* an error — it routes around the SDP
  and hairpins through the far domain — which is why `ero.py` searches for a route that never
  re-enters a network instead of picking by hop count. Selection order is path order and is never
  reordered.
- **An ERO STP without `?vlan=` lets the PCE pick the SDP's VLAN at random**, per leg, without
  regard to the legs after it. Into a `labelSwapping="false"` domain that can force a loop out and
  back in to swap labels, which uPAs refuse. The optional per-SDP VLAN (second create/retry page,
  `sdp_vlan_<n>` positional fields built with `create_model`, stored on `SdpConstraint.vlan`) pins
  it. The fields carry their SDP name as schema `title`, so don't add `sdp_vlan_*` translations:
  the UI prefers a translation over the title.
- **A pinned SDP VLAN is the only path VLAN a subscription stores.** An unpinned one is chosen by the
  PCE and lives only in the aggregator's segments, so a subscription alone cannot say which VLANs its
  path holds; the aggregator view is what decides in use. `validate_mdp2p` checks the stored side
  against it: a `RESERVED` or `ACTIVATED` path must hold each pinned VLAN on both STPs of its SDP.
  Earlier states and `FAILED` are skipped, since such a path may not exist (yet).
- **In-use VLANs are fetched once per form generator and shared by its pages.** `fetch_vlans_in_use`
  runs at the top of the create/retry generator and its result is passed to `connection_form` and
  `path_input`, which both workflows use for the pages after it. pydantic-forms replays the generator from the start on every page submit, so a
  fetch per page would multiply the aggregator calls, and each list costs the proxy one
  `queryNotificationSync` per live reservation. The list asks for `detail=full` because the SDP
  VLANs are only in the child segments; that costs the proxy no extra NSI call. Retry passes its own
  `connection_id` as `released_connection_id`: the failed reservation holds its VLANs until the
  terminate step, and the user must be able to keep them.
- **The ERO only has any effect under the `sequential` or `tree` PCE algorithm.** `chainPCE` is
  `reachabilityPCE` alone, which copies the ERO to every child segment without computing against it.
  nsi-safnari defaults to `chain`; the ANA deployment runs `SEQUENTIAL`.
- **Excluding SDPs is rejected, not ignored.** nsi-safnari's `pointToPointServiceFormat` drops the
  p2ps `<exclusion>` element and nsi-pce never applies it, so accepting it would silently route
  through the SDP the user asked to avoid. The field and `ConstraintType.EXCLUDE` remain in the model;
  the gate is one line in `create_mdp2p._check_endpoints`.
- **A retry mints a new `global_reservation_id`.** The aggregator-proxy dedups on it *before* reading
  the criteria, so reusing it would hand back the old failed connection and ignore every correction.
- **`vc.last_error` is declared on all three lifecycle classes.** orchestrator-core saves only the
  fields of the class the subscription is loaded as, and each lifecycle subclass redeclares the block's
  fields. A field on `VirtualCircuitBlockInactive` alone is set by the step and then silently dropped
  on save. The `process_*_result` steps set it from the callback's `lastError` on failure and clear it
  on success. Terminate leaves it, so a terminated circuit still shows why it failed.
- **The websocket upgrade has its own header line limit.** uvicorn hands `/api/ws/events` to `websockets`,
  which logs a 431 for a header line over 8192 bytes; the client gets no response and hangs. REST requests
  with the same headers pass. The `Dockerfile` raises the limit with `WEBSOCKETS_MAX_LINE_LENGTH`. The log
  line is `HTTP response sent (431 ...)`, with no access-log line.

## Conventions

- Apache-2.0 header `# Copyright 2026 SURF.` on every `.py` file.
- ruff line-length 120; mypy strict over the whole tree (tests included), `migrations/` excluded from both.
- Python style: prefer comprehensions / itertools over loops, `match`/`case` over `isinstance` chains,
  and `@pytest.mark.parametrize` (with `pytest.param(..., id=...)`) over near-duplicate test functions.
- Comments explain the code, not the process. Commit subjects ≤72 chars, body wrapped at 100, with a
  bulleted list of changes; no `Co-Authored-By` trailer.
- Outside contributions follow `CONTRIBUTING.md`. An agent working for an outside contributor must
  not open a pull request, issue or comment without that person's approval.
