# nsi-orchestrator

The NSI orchestrator, based on the
[Workflow Orchestrator framework](https://github.com/workfloworchestrator/orchestrator-core),
maintains the lifecycle of network topologies, switching
services, Service Termination Points (STP), Service Demarcation Points (SDP),
and the Multi Domain Point-to-Point (MDP2P) services across a NSI
infrastructure, using the
[NSI DDS Proxy](https://github.com/workfloworchestrator/nsi-dds-proxy)
as source of information and the
[NSI Aggregator Proxy](https://github.com/workfloworchestrator/nsi-aggregator-proxy)
as its Network Resource Manager (NRM).

## Project ANA-GRAM

This software is being developed by the 
[Advanced North-Atlantic Consortium](https://www.anaeng.global/), 
a cooperation between National Education and Research Networks (NRENs) and 
research partners to provide network connectivity for research and education 
across the North-Atlantic, as part of the ANA-GRAM (ANA Global Resource Aggregation Method) project. 

The goal of the ANA-GRAM project is to federate the ANA trans-Atlantic links through
[Network Service Interface (NSI)](https://ogf.org/documents/GFD.237.pdf)-based automation.
This will enable the automated provisioning of L2 circuits spanning different domains 
between research parties on other sides of the Atlantic. The ANA-GRAM project is 
spearheaded by the ANA Platform & Requirements Working Group, under guidance of the 
ANA Engineering and ANA Planning Groups.  

<p align="center" width="50%">
    <img width="50%" src="/artwork/ana-logo-scaled-ab2.png">
</p>

## Architecture

The diagram below shows the ANA-GRAM automation stack and how the NSI Orchestrator fits into the broader architecture.

<p align="center">
    <img src="/artwork/ana-automation-stack.drawio.svg">
</p>

**Color legend:**

| Color | Meaning |
|-------|---------|
| Purple | Existing software deployed in every participating network |
| Green | Existing NSI infrastructure software |
| Orange | Software developed as part of ANA-GRAM |

**Components:**

- [**AMISS**](https://github.com/workfloworchestrator/nsi-mgmt-info) — The NSI Management Information Service, a read-only management portal giving an overview of the services configured on the ANA infrastructure and their operational status. It queries the NSI Orchestrator as its source of truth, the DDS Proxy to reconcile the known topology against it, and the NSI Aggregator Proxy for multi-domain circuit paths.
- [**NSI Orchestrator**](https://github.com/workfloworchestrator/nsi-orchestrator) (this repository) — Central orchestration layer that manages the lifecycle of topologies, switching services, STPs, SDPs, and multi-domain connections. It uses the DDS Proxy for topology visibility and the NSI Aggregator Proxy as its Network Resource Manager.
- [**DDS Proxy**](https://github.com/workfloworchestrator/nsi-dds-proxy) — Fetches NML topology documents from the upstream DDS, parses them, and exposes the data as a JSON REST API. The NSI Orchestrator uses this to discover and synchronize topologies, switching services, STPs, and SDPs.
- [**NSI Aggregator Proxy**](https://github.com/workfloworchestrator/nsi-aggregator-proxy) — Translates simple REST/JSON calls into NSI Connection Service v2 SOAP messages toward the NSI Aggregator, abstracting NSI protocol complexity behind a linear state machine. The NSI Orchestrator uses this as its Network Resource Manager to provision and manage multi-domain connections.
- [**DDS**](https://github.com/BandwidthOnDemand/nsi-dds) — The NSI Document Distribution Service, a distributed registry where networks publish and discover NML topology documents and NSA descriptions.
- [**PCE**](https://github.com/BandwidthOnDemand/nsi-pce) — The NSI Path Computation Element, which computes end-to-end paths across multiple network domains using topology information from the DDS.
- [**NSI Aggregator (Safnari)**](https://github.com/BandwidthOnDemand/nsi-safnari) — An NSI Connection Service v2.1 Aggregator that coordinates connection requests across multiple provider domains, using the PCE for path computation.
- [**SuPA**](https://github.com/workfloworchestrator/SuPA) — The SURF ultimate Provider Agent, an NSI Provider Agent that manages circuit reservation, creation, and removal within a single network domain. Uses gRPC instead of SOAP, and is always deployed together with [**PolyNSI**](https://github.com/workfloworchestrator/PolyNSI), a bidirectional SOAP-to-gRPC translation proxy.

## Products and Product Blocks

```mermaid
classDiagram
    namespace MDP2P {
        class VirtualCircuitBlock {
            +circuit_description
            +saps
            +service_speed
            +sdp_constraints
            +state
            +global_reservation_id
            +connection_id
            +last_error
        }
        class ServiceAccessPointBlock {
            +vlan
            +stp
        }
        class SdpConstraintBlock {
            +constraint_type
            +sdp
        }
    }
    namespace STP {
        class ServiceTerminationPointBlock {
            +stp_id
            +stp_name
            +capacity
            +label_group
            +switching_service
        }
    }
    namespace SDP {
        class ServiceDemarcationPointBlock {
            +sdp_name
            +stps
        }
    }
    namespace SwitchingService {
        class SwitchingServiceBlock {
            +switching_service_id
            +switching_service_name
            +topology
        }
    }
    namespace Topology {
        class TopologyBlock {
            +topology_id
            +topology_name
        }
    }

    VirtualCircuitBlock "1" -- "2" ServiceAccessPointBlock
    ServiceAccessPointBlock "n" -- "1" ServiceTerminationPointBlock
    ServiceTerminationPointBlock "n" -- "1" SwitchingServiceBlock
    SwitchingServiceBlock "n" -- "1" TopologyBlock
    VirtualCircuitBlock "n"  -- "n" SdpConstraintBlock
    SdpConstraintBlock "1"  -- "1" ServiceDemarcationPointBlock
    ServiceDemarcationPointBlock "1"  -- "2" ServiceTerminationPointBlock
```

The product blocks and their fields are defined in [`templates/`](templates), one YAML per product
(`topology`, `switchingservice`, `stp`, `sdp`, `mdp2p`). These are the configuration templates the
orchestrator-core generator reads (`python main.py generate product-blocks|product|workflows|migration
--config-file templates/<product>.yaml`); they describe the data model only — workflows, the connection
state machine, and the proxy services are hand-written on top.

## Topology product

The topology product tracks the NSI topologies discovered through the
[DDS Proxy](https://github.com/workfloworchestrator/nsi-dds-proxy). Each subscription represents a
single topology, identified by its `topology_id` and described by a `topology_name`. Four workflows
manage its lifecycle:

- **Create** — presents a dropdown of the topologies returned by the DDS Proxy `GET /topologies`
  endpoint that do not yet have a subscription, and initialises `topology_name` from the name the
  topology operator set in the DDS.
- **Modify** — change the `topology_name` (`topology_id` is read-only).
- **Validate** — assert the subscription's `topology_id` is still advertised by the DDS Proxy.
- **Terminate** — remove the subscription. The DDS is the authoritative, read-only source of
  topologies, so nothing is deprovisioned in an external system.

## Switching service product

The switching service product tracks the NSI switching services advertised in the DDS. Each
subscription represents a single switching service, identified by its `switching_service_id`, named
by a `switching_service_name`, and linked to the subscribed `Topology` it belongs to. Four workflows
manage its lifecycle:

- **Create** — presents a dropdown of the switching services the DDS Proxy returns whose topology is
  already subscribed (so the topology link always resolves), and links the new subscription to that
  topology.
- **Modify** — change the `switching_service_name` (`switching_service_id` is read-only).
- **Validate** — assert the subscription's `switching_service_id` is still advertised by the DDS Proxy
  and that the DDS still places it under the linked topology (the editable `switching_service_name` is
  deliberately not checked).
- **Terminate** — remove the subscription; the DDS is read-only, so nothing is deprovisioned.

## Service termination point product

The service termination point (STP) product tracks the NSI STPs advertised in the DDS. Each
subscription holds an `stp_id`, an editable `stp_name`, the `capacity` and `label_group` (the set of
VLANs the STP allows) read from the DDS, and a link to the subscribed `SwitchingService` it belongs
to. `capacity` is stored in **Mbit/s**, the unit every capacity here uses; the DDS advertises it in
bit/s. Five workflows manage its lifecycle:

- **Create** — presents a dropdown of the STPs the DDS Proxy returns whose switching service is
  already subscribed; `capacity`, `label_group`, and the initial `stp_name` come straight from the DDS.
- **Modify** — change the `stp_name` (the rest is DDS-derived and read-only).
- **Validate** — assert the STP is still advertised by the DDS Proxy and that its stored `capacity`,
  `label_group` and parent switching service still match the DDS; drift fails the validation and
  signals that a reconcile is needed (the editable `stp_name` is deliberately not checked). Reconcile
  repairs `capacity` and `label_group`, but never re-parents an STP, so that drift needs an operator.
  It also fails when an MDP2P subscription stores a VLAN on the STP (a SAP VLAN, or a pinned SDP
  VLAN) outside its `label_group`, naming those subscriptions.
- **Terminate** — remove the subscription; the DDS is read-only, so nothing is deprovisioned.
- **Reconcile** — re-read the STP from the DDS Proxy and update its DDS-derived `capacity` and
  `label_group` (VLAN range) if they changed; if the STP is no longer advertised the stored values
  are left untouched. A range that would leave out a VLAN an MDP2P subscription stores is refused
  and nothing is updated; move or terminate those subscriptions and retry.

## Service demarcation point product

The service demarcation point (SDP) product represents a link between two STPs in different domains.
Each subscription holds an `sdp_name` and exactly two subscribed `ServiceTerminationPoint`s. Four
workflows manage its lifecycle:

- **Create** — presents a dropdown of the STP pairs the DDS Proxy returns whose *both* STPs are
  already subscribed, and links the two STP blocks into the SDP.
- **Modify** — change the `sdp_name`.
- **Validate** — assert the SDP's STP pair is still advertised by the DDS Proxy, and that both STPs
  allow exactly the same VLANs, since a VLAN only one end allows cannot cross the SDP. It reports
  each STP's range and the VLANs only that end allows, also in the step's `details`.
- **Terminate** — remove the subscription; the DDS is read-only, so nothing is deprovisioned.

## Multi domain point-to-point product

The multi domain point-to-point (MDP2P) product represents a connection reserved through the
[NSI Aggregator Proxy](https://github.com/workfloworchestrator/nsi-aggregator-proxy). A subscription
holds a `VirtualCircuit` block with two `ServiceAccessPoint`s (each a subscribed STP plus a VLAN
carried as the SAP `vlan`), an ordered list of `SdpConstraint`s (the SDPs the path must traverse, each with an optional VLAN,
sent to the aggregator as an Explicit Route Object — see [Path constraints](#path-constraints)), the
requested `service_speed`, the orchestrator-generated `global_reservation_id`, the aggregator-assigned
`connection_id`, the reservation `state`, and the `last_error`: the aggregator-proxy's `lastError` for the
last failed reserve, provision or release, cleared when one succeeds. Reconcile copies the aggregator's
`lastError` whenever the aggregator reports a stable state, which also fills it in on circuits that
failed before the field existed.

The reservation `state` is driven by a small [python-statemachine](https://pypi.org/project/python-statemachine/)
connection state machine (`CREATED → RESERVED → ACTIVATED`, with `terminate` to `TERMINATED`, any
step able to end in `FAILED`, and `retry` back from `FAILED` to `CREATED` once the failed connection
has been terminated at the aggregator). The aggregator owns the detailed NSI lifecycle and rejects illegal
operations itself; this state machine is the orchestrator's local view, persisted on the block. The
reserve, provision, release and terminate operations are asynchronous: each fires a request and the
aggregator POSTs the result back to a `callback_step`. The wait has a backstop timeout
(`AGGREGATOR_CALLBACK_TIMEOUT`); if no callback arrives within it the step is failed so it can be
retried or aborted. A retried step re-fires the request, which the Aggregator Proxy handles
idempotently.

- **Create** — form for a description, source/destination STP and VLAN, the service speed, and SDPs
  to include in the path, each with an optional VLAN. Each STP option is labelled with its still-free VLANs (its DDS range minus
  the VLANs the aggregator reports in use), and STPs already part of an SDP are gated behind a
  checkbox; each VLAN is validated against its STP (within range and not already in use). Reserves
  the connection via `POST /reservations` with a freshly generated global reservation id; the state
  ends up `RESERVED` or `FAILED`.
- **Retry reservation** — available while the connection holds nothing (`CREATED` or `FAILED`).
  Prefills every create field from the subscription so nothing is retyped, terminates the failed
  connection, and reserves again with a fresh global reservation id. Use it when a reserve failed for
  a reason the user can fix: an unroutable path, unavailable capacity, or a VLAN taken en route.
- **Provision** — `RESERVED → ACTIVATED` via `POST /reservations/{connectionId}/provision`.
- **Release** — `ACTIVATED → RESERVED` via `POST /reservations/{connectionId}/release`.
- **Modify** — edit the local virtual circuit `circuit_description` (not pushed to the aggregator).
- **Validate** — assert the connection's stored capacity, STPs, VLANs, global reservation id and
  state still match `GET /reservations/{connectionId}?detail=full`, and that a `RESERVED` or
  `ACTIVATED` connection's path holds every SDP VLAN the user pinned, on both STPs of that SDP.
- **Terminate** — `RESERVED` or `FAILED` → `TERMINATED` via `DELETE /reservations/{connectionId}`.
  The subscription closes only once the aggregator itself reports `TERMINATED`; until then the
  process shows `waiting` and sends the terminate again every hour. After `TERMINATE_CONFIRM_TIMEOUT`
  (24 hours) the process fails instead; retrying it sends the terminate once more and closes the
  subscription if the aggregator has terminated by then. Retry reservation terminates the failed
  connection the same way.
- **Reconcile** — re-read `GET /reservations/{connectionId}` and, if `state` drifted from the
  aggregator's stable state (e.g. a callback was missed after a network problem), update it;
  transient states (such as RESERVING or TERMINATING) are logged and left for a later run.

### Path constraints

SDPs picked in `include_sdps` are sent to the aggregator as an NSI Explicit Route Object (the p2ps
`<ero>` element), which the Path Computation Engine uses to steer the path.

**Selection order is path order**, from the source towards the destination. An ERO is explicit by
definition, so the orchestrator does not reorder it — in a mesh "via X then Y" and "via Y then X" are
different paths. An order that cannot be walked between the chosen endpoints is rejected by the
create form, before the workflow starts.

What the orchestrator does compute is *orientation*. An ERO names one STP per SDP, and it must be the
end facing the source; the PCE derives the far end from the SDP itself. Naming the wrong end does not
raise an error — the PCE routes around the SDP and returns a path that hairpins through the far
domain — so `workflows/mdp2p/shared/ero.py` searches the SDP topology for a route that never
re-enters a network and takes the source-facing end of each SDP from it.

**Each included SDP can carry a VLAN.** When SDPs are included, a second form page asks for an
optional VLAN per SDP. It must be one both ends of the SDP advertise and that neither end has in use.
In-use VLANs come from the aggregator's reservations with their path segments (`GET
/reservations?detail=full`). A VLAN is sent as
`?vlan=<n>` on that SDP's ERO STP and stored on the `SdpConstraint` block; retry prefills it by SDP.
Leave it empty to let the PCE choose. Pin it when the VLAN on the SDP matters: keeping the VLANs of an
existing circuit when migrating it, or when the next domain cannot swap labels. In the second case the
PCE picks the SDP's VLAN at random, independently of the legs after it, and an unlucky pick makes it
route out of the non-swapping domain and back in, which the uPAs refuse.

Two preconditions:

- **The aggregator must run the `sequential` or `tree` PCE algorithm.** Under `chain` the pathfinder
  chain is `reachabilityPCE` alone, which copies the ERO onto every child segment without ever
  computing against it, so the constraint is silently inert. nsi-safnari ships `algorithm = chain` as
  its default; re-check this before enabling path constraints against a new deployment.
- **Excluding SDPs is not supported.** The field remains on the form but a non-empty `exclude_sdps`
  is rejected. nsi-safnari drops the p2ps `<exclusion>` element before path computation and nsi-pce
  never applies it, so honouring it would silently produce a path through the SDP the user asked to
  avoid. Tracked upstream against nsi-pce and nsi-safnari.

## Configuration

Configuration is read from environment variables.

| Variable | Default | Description |
|---|---|---|
| `DATABASE_URI` | _orchestrator-core default_ | PostgreSQL connection string for the orchestrator database. |
| `TRANSLATIONS_DIR` | `translations` _(set by the app)_ | Directory of project translation files (workflow names and form-field labels) served at `/api/translations/{lang}`. |
| `DDS_PROXY_BASE_URL` | `http://localhost:8080` | Base URL of the nsi-dds-proxy REST API. |
| `DDS_PROXY_TIMEOUT` | `30.0` | HTTP timeout (seconds) for DDS Proxy requests. |
| `DDS_PROXY_MTLS_ENABLED` | `false` | Authenticate to the DDS Proxy with mutual TLS. Enable in deployments. |
| `DDS_PROXY_CLIENT_CERT` | _(unset)_ | Path to the PEM client certificate (used when mTLS is enabled). |
| `DDS_PROXY_CLIENT_KEY` | _(unset)_ | Path to the PEM private key (used when mTLS is enabled). |
| `DDS_PROXY_CA_BUNDLE` | _(unset)_ | Path to a CA bundle used to verify the DDS Proxy server (used when mTLS is enabled). |
| `DDS_PROXY_AUTH_METHOD` | `x509` | Local-dev only: value of the `X-Auth-Method` header sent when mTLS is disabled. |
| `DDS_PROXY_CLIENT_DN` | `CN=...` | Local-dev only: value of the `X-Client-DN` header sent when mTLS is disabled. |

When `DDS_PROXY_MTLS_ENABLED` is `false`, the orchestrator authenticates to the DDS Proxy by
sending the `X-Auth-Method` / `X-Client-DN` identity headers it trusts at its edge — a development
shortcut only. In a deployment, enable mTLS and configure the certificate, key, and CA bundle.

The Aggregator Proxy is configured the same way, with `AGGREGATOR_PROXY_*` variables that mirror the
`DDS_PROXY_*` ones above (`AGGREGATOR_PROXY_BASE_URL`, `AGGREGATOR_PROXY_TIMEOUT`,
`AGGREGATOR_PROXY_MTLS_ENABLED`, `AGGREGATOR_PROXY_CLIENT_CERT`, `AGGREGATOR_PROXY_CLIENT_KEY`,
`AGGREGATOR_PROXY_CA_BUNDLE`, `AGGREGATOR_PROXY_AUTH_METHOD`, `AGGREGATOR_PROXY_CLIENT_DN`). In
addition:

| Variable | Default | Description |
|---|---|---|
| `REQUESTER_NSA` | `urn:ogf:network:example.net:2026:nsa:nsi-orchestrator` | NSA URN this orchestrator presents as the requester. |
| `PROVIDER_NSA` | `urn:ogf:network:example.net:2026:nsa:safnari` | NSA URN of the target aggregator; must match the Aggregator Proxy's configured provider NSA. |
| `ORCHESTRATOR_CALLBACK_BASE_URL` | `http://localhost:8080` | This orchestrator's externally reachable base URL; the Aggregator Proxy POSTs reservation results to `<base>/api/processes/{id}/callback/{token}`. Override in every deployment. |
| `AGGREGATOR_CALLBACK_TIMEOUT` | `540` | Backstop timeout (seconds) for aggregator callback steps. The [scheduled callback sweep](#scheduled-tasks) marks steps still awaiting a callback after this deadline as failed so they can be retried. Sized above the proxy's worst case, the longer of `NSI_TIMEOUT` + `DATAPLANE_TIMEOUT` (provision, release) and 2 × `NSI_TIMEOUT` (reserve, terminate), plus the ~30s sweep granularity. |
| `TERMINATE_CONFIRM_TIMEOUT` | `86400` | How long (seconds) a terminate waits for the aggregator to report `TERMINATED` before the process fails. Counted from the terminate callback and checked on hourly resumes, so accurate to about an hour. Between 1 and 31536000 (a year). |

### Access control

orchestrator-core authenticates the OIDC bearer token; the in-process gate in `auth.py` then matches
the token's groups claim against two coarse tiers. It is not per-workflow policy: read access is
all-or-nothing over the GraphQL query surface.

| Variable | Default | Description |
|---|---|---|
| `WRITE_GROUPS` | `[]` | JSON list of groups granted the full REST API (starting, resuming and retrying workflows) and the GraphQL mutations. Required — the app refuses to start without it when authentication is on. |
| `READ_GROUPS` | `[]` | JSON list of groups granted the GraphQL queries only. Writers are implicitly readers, so an operator group is listed in `WRITE_GROUPS` alone. |
| `GROUPS_CLAIM` | `eduperson_entitlement` | Token claim carrying group membership; depends on the identity provider. |

`READ_GROUPS` is what lets a read-only consumer such as
[AMISS](https://github.com/workfloworchestrator/nsi-mgmt-info) — which forwards the end user's token
and only ever queries — serve users who must not be able to change anything.

Federation's `_service` and `_entities` queries are subject to the same reader group gate as other
GraphQL queries. GraphQL aliases do not change the field path used for authorization.

While a process is in `AWAITING_CALLBACK`, manual resume returns HTTP 409. A valid callback can
advance the process, and an operator can abort it while it waits. If the callback never arrives,
the process becomes retryable only after the [scheduled callback sweep](#scheduled-tasks) marks the
step as failed. The default timeout is 540 seconds; without a running sweep, waiting past that
deadline does not change the process status.

### Default customer

This orchestrator has no CRM, so subscriptions are created against orchestrator-core's
built-in default customer (the create forms do not ask for one). Its identity is configured through
the standard orchestrator-core environment variables — no application-specific settings are needed:

| Variable | Default | Description |
|---|---|---|
| `DEFAULT_CUSTOMER_IDENTIFIER` | `59289a57-70fb-4ff5-9c93-10fe67b12434` | UUID stored as each subscription's customer id. |
| `DEFAULT_CUSTOMER_FULLNAME` | `Default::Orchestrator-Core Customer` | Display name shown for the customer. |
| `DEFAULT_CUSTOMER_SHORTCODE` | `default-cust` | Short code shown for the customer. |

## Development

The project targets Python 3.13 and is managed with [uv](https://docs.astral.sh/uv/). It needs a
PostgreSQL database with the [pgvector](https://github.com/pgvector/pgvector) extension (required by
orchestrator-core 5.0).

```shell
uv sync                                                   # install runtime + dev dependencies
createdb nsi && export DATABASE_URI=postgresql+psycopg://nsi:nsi@localhost/nsi
uv run python main.py db upgrade heads                    # create the schema
OAUTH2_ACTIVE=false uv run uvicorn wsgi:app --host 0.0.0.0 --port 8080  # run the API (auth off locally)
```

## Scheduled tasks

Alongside the per-subscription validators, two system tasks run on a schedule:

- **`task_validate_aggregator_against_subscriptions`** (nightly) — compares the aggregator's live
  reservations against the MDP2P subscriptions in both directions, reporting reservations with no
  subscription and subscriptions with no live reservation. This is the direction the per-subscription
  validator cannot see, since it starts from a subscription. If the aggregator cannot be read the
  task fails without reporting drift, rather than flagging the whole estate.
- **`task_validate_upas_against_vlans`** (nightly) — asks every uPA the aggregator peers with for
  all the reservations it holds, whatever the requester, and compares the VLANs they hold on each
  subscribed STP against the VLANs the aggregator's reservations hold. These are all the aggregator
  reservations of the proxy's requester NSA, subscription or not, the same set the create form treats
  as in use. It reports VLANs a uPA holds that no aggregator reservation does (e.g. after an error
  that never reached the aggregator), VLANs an aggregator reservation holds that no uPA does, and,
  separately, VLANs held only by a `FAILED`
  aggregator reservation that the uPA has already released and VLANs held outside the STP's current
  DDS range (left over from before a range change, since a uPA only grants VLANs within it). Each
  finding names the reservation holding the VLANs: the uPA's connection id, or the aggregator's
  connection id, the child connection id of the segment (the id the uPA knows it by) and the MDP2P
  subscription id; plus the global reservation id. The same findings are in the step's `details`. The uPAs
  are the ones the aggregator-proxy lists at `GET /providers` (those in the aggregator's DDS
  `peersWith`); STPs on a network none of them serves are listed as unchecked. Needs
  nsi-aggregator-proxy's `GET /providers` and `GET /providers/{nsaId}/reservations`.

Core's `task_validate_subscriptions` starts the per-subscription validators nightly, for in-sync
subscriptions only. A failed validation leaves its subscription out of sync, so it is not validated
again, and does not fail again, until that process is retried and passes.

Drift found by these tasks, or by a subscription's validate workflow, ends the run as
`inconsistent_data`; an unreachable dds-proxy or aggregator-proxy ends it as plain `failed`.

Core's own schedules (validate subscriptions, validate products, resume workflows, clean up tasks,
awaiting-callback sweep) are loaded by `scheduler load-initial-schedule`; this project's live in
`schedules.py` and are loaded by `scheduler load-project-schedule`. The chart's scheduler init
container runs both. Both require Redis (`CACHE_URI`) and the singleton scheduler deployment.

The scheduler starts whatever workflow the queue in Redis names, so anything that can write to
Redis can start workflows without passing the API's group check. Set `redis.passwordSecret.name`
to a Secret holding the password (key `REDIS_PASSWORD`, or `redis.passwordSecret.key`), for example
the CSI-synced `<release>-secret`. Redis then requires it and the app and scheduler get it in
`CACHE_URI`, so use a URL-safe password such as `openssl rand -hex 32`. After the password changes,
restart Redis, the app and the scheduler together.

```shell
uv run python main.py scheduler load-project-schedule   # register this project's schedules
uv run python main.py scheduler show-schedule           # list what is registered
```

`main.py` exposes the orchestrator-core CLI (`db`, `scheduler`, `generate`, …); `wsgi:app` is the
FastAPI/`OrchestratorCore` application served in the container (see the `Dockerfile`). The app gates
REST and the GraphQL mutations on `WRITE_GROUPS` and the GraphQL queries on `READ_GROUPS` as well
(see [Access control](#access-control)); with the orchestrator-core default `OAUTH2_ACTIVE=true` it
refuses to start unless `WRITE_GROUPS` is configured, so local runs set `OAUTH2_ACTIVE=false`.

A process records its initiator as `Full Name <email>` in the **Created By** field, from the `name`
and `email` claims returned by the provider's userinfo endpoint. The email is only present when the
token was minted with the `email` scope — that is set in the OIDC client registration at the
provider, not in this repo; without it the field falls back to the name alone.

### Adding or changing a product

Products are scaffolded from the [`templates/`](templates) YAML with the orchestrator-core generator,
then the business logic is filled in by hand:

```shell
uv run python main.py generate product-blocks --config-file templates/<product>.yaml
uv run python main.py generate product       --config-file templates/<product>.yaml
uv run python main.py generate workflows     --config-file templates/<product>.yaml
uv run python main.py generate migration     --config-file templates/<product>.yaml
```

New products and workflows are registered by importing `products` and `workflows` in `main.py` /
`wsgi.py`; the per-product workflow instances live in [`workflows/__init__.py`](workflows/__init__.py).

### Versioning

The release git tag is the only place a version is written by hand. `pyproject.toml` declares
`dynamic = ["version"]` and setuptools-scm derives it: a tag builds `0.3.0`, any other commit builds
the next patch as a dev release with its commit, `0.3.1.dev3+g868d64b`. The app reports that version
at startup and via `importlib.metadata.version("nsi-orchestrator")`.

The container build has no `.git` (it is excluded by `.dockerignore`), so `.github/workflows/container.yml`
checks out with `fetch-depth: 0`, resolves the version on the runner, and passes it to the build as
`--build-arg VERSION=...`, which the `Dockerfile` hands to setuptools-scm as
`SETUPTOOLS_SCM_PRETEND_VERSION_FOR_NSI_ORCHESTRATOR`. A build without that argument fails rather
than producing a mislabelled image:

```shell
docker build --build-arg VERSION="$(uvx --from setuptools-scm python -m setuptools_scm)" .
```

The Helm chart is versioned the same way from the same tag, but independently — see
`.github/workflows/chart.yml` and the `0.0.0` placeholders in `chart/Chart.yaml`.

### Tests, linting, and types

```shell
uv run ruff check .            # lint
uv run ruff format --check .   # formatting
uv run mypy .                  # static types (strict, whole tree except migrations)
uv run pytest                  # unit + integration tests
```

The suite has two layers. The unit tests under `tests/` mock the proxy clients and exercise the form
helpers, the connection state machine, the `description` builders, and the individual workflow steps.
The integration tests under `tests/workflows/` run the real workflows end-to-end against a throwaway
`nsi-test` database: a session fixture recreates and migrates it (pgvector required), each test runs in
a transaction that is rolled back afterwards, and the DDS and Aggregator proxies are mocked at the
service boundary. With `DATABASE_URI` unset, the tests use
`postgresql+psycopg://nsi:nsi@localhost/nsi-test`, the URI the CI job sets against a
`pgvector/pgvector:pg16` service. The fixture drops whatever database `DATABASE_URI` names, so never run
the tests with it pointing at a database you want to keep.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Contributions made with AI tools are welcome, but a human
must review, test and stand behind them.
