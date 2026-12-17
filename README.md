# apython_lb

An async HTTP(S) load balancer and reverse proxy built on
[Quart](https://quart.palletsprojects.com/). It fronts a pool of backends with
round-robin or sticky routing, health checks with a circuit breaker, per-IP
rate limiting, a libmodsecurity-powered WAF, URL rewriting, Prometheus
metrics, and a live management web UI.

## Motivation

apython_lb was built on [Quart](https://quart.palletsprojects.com/) because it is a
low-cost (in engineering time) way to get a fully async application off the
ground. Quart is an industry-standard, Flask-compatible ASGI framework, so the
patterns are familiar and the ecosystem is mature — there is no bespoke runtime
to learn or maintain.

The biggest win is Quart's `@app.route` decorator. It turns URL configuration
into a first-class, declarative concern: routes, path parameters, and HTTP
methods are parsed and dispatched by the framework, which lets apython_lb layer its
own behavior (load balancing, rate limiting, the WAF, URL rewriting) on top as
composable decorators. Instead of hand-rolling a request router, apython_lb spends
its engineering budget on the proxy and traffic-management logic that actually
matters.

## Features

- **HTTP/3** — QUIC-based HTTP/3 support via Hypercorn's `h3` extra, alongside
  HTTP/1.1 and HTTP/2 on the same TLS certificate.
- **IP tracker** — watches per-IP behavior (e.g. bursts of 404s) and penalises
  abusive clients for a configurable window.
- **Local DNS cache** — resolves and caches backend hostnames so request hot
  paths avoid repeated lookups.
- **Rate limiter** — app-wide or per-route request limits with `429` +
  `Retry-After` responses.
- **Round robin** — distributes requests evenly across a backend's healthy IPs.
- **Sticky by IP** — pins a client IP to the same backend for session affinity
  without cookies.
- **Sticky by session** — pins a signed session to the same backend for
  cookie-based affinity.
- **Dynamic backends** — backend pools (which servers, which protocol, which
  `Host`) are configured in `apython_lb.toml`'s `[[backends]]` section or
  created live via `POST /v1/manage/configs` and the admin UI (see
  [Configuration file](#configuration-file)). File-defined pools hot-reload
  on change, so a whole deployment can be described declaratively by a
  mounted file or ConfigMap with no API call at all — and no code change or
  redeploy to add, change, or remove a backend either way.
- **Dynamic routing** — path → backend/policy/rewrite mappings are configured
  the same two ways: `apython_lb.toml`'s `[[routes]]` section or
  `POST /v1/manage/routes` (see [Configuration file](#configuration-file)),
  hot-reloaded on change — no code change or redeploy to add, change, or
  remove a route. Each path, like each backend name, is owned by exactly one
  of the two sources; collisions are rejected rather than silently shadowed.
- **URL rewriting** — match and rewrite request paths before forwarding (strip
  or inject prefixes, remap routes) via per-route `url_match`/`url_rewrite`
  regex patterns.
- **WAF** — libmodsecurity3-powered web application firewall, enabled by
  default, blocking SQLi/XSS/scanners and other malicious requests.
- **Circuit breaker** — when a request to a backend fails (timeout, connection,
  or request error), that backend is removed from the active backends list and
  the request is immediately retried against a freshly selected backend (up to
  `LB_MAX_ATTEMPTS`). Non-idempotent requests (POST) are only retried when the
  failure happened before the request was sent (connect errors) — an ambiguous
  failure mid-request is never replayed. A background health checker
  independently re-checks all backends and restores them to the active list
  once they recover.
- **Metrics** — Prometheus metrics exposed at `/metrics` (via
  `prometheus-client`): request counts, latency histograms, and in-progress
  gauges per endpoint, plus backend selections/retries/errors, healthy-server
  counts, rate-limit rejections, 404-tracker penalties, and WAF
  allowed/blocked inspections. All metric definitions live in `metrics.py`.
- **Management web UI** — a live admin page at `/v1/manage` (HTMX, restricted
  to internal/private network IPs) for adding and removing backends and
  routes, watching per-backend health, and viewing/resetting per-IP
  rate-limit usage. Entries defined in `apython_lb.toml` are listed too, but
  read-only — nothing ever writes back to the file, so they show no remove
  button; edit the file to change them.
  The page connects to a WebSocket at `/ws/configs`, and the backend manager
  broadcasts updated config and backend-health state to every connected admin
  session whenever configs change or a health check alters the pool — no
  manual refresh needed. When multiple API-created configs share a name, the
  last one in wins: the most recently created (or explicitly selected via
  the UI's "select" button) config controls the backend pool for that name.
  That tiebreak applies only among API-created configs — a name the config
  file defines can't be claimed through the API at all. The page also shows
  live sparkline graphs per backend (healthy-server count,
  retries, pool-exhaustion events) sampled directly from the in-process
  Prometheus metrics — no external Prometheus/Grafana needed, see
  [Metrics dashboard](#metrics-dashboard).

## Request Flow

A request is processed by a stack of composable decorators, each able to
short-circuit with an early response before it ever reaches a backend:

```mermaid
flowchart TD
    A([Client request]) --> B[Hypercorn<br/>TLS termination]
    B --> C["Quart @app.route<br/>URL match + metrics timer"]
    C --> D{"@rate_limit<br/>per-IP limit?"}
    D -->|exceeded| D1([429 Retry-After])
    D -->|ok| E{"@modsec_waf<br/>WAF inspection"}
    E -->|blocked| E1([403 / 400 / 414])
    E -->|allowed| F{"@dynamic_route<br/>match path in apython_lb.toml?"}
    F -->|no path match| F1([404 Not found])
    F -->|method not allowed| F2([405 + Allow header])
    F -->|matched| F3[/"_forward()"/]

    subgraph LB ["_forward() -- shared by @dynamic_route and @apython_lb"]
        F3 --> G[URL rewrite<br/>url_match / url_rewrite]
        G --> H{IP tracker<br/>penalised?}
        H -->|yes| H1([429 Retry-After])
        H -->|no| I{Healthy backend<br/>pool exists?}
        I -->|no| I1([503 No backend pool])
        I -->|yes| J["Select backend<br/>round_robin / sticky_ip / sticky_session"]
        J --> K{Healthy backend<br/>available?}
        K -->|no| K1([503 No healthy backends])
        K -->|yes| L[DNS cache<br/>resolve host to IP]
        L --> M[Forward via httpx]
        M --> N{Response?}
        N -->|success| O[Track 404s<br/>penalise over threshold]
        N -->|"timeout / connect /<br/>request error"| P[Circuit breaker:<br/>drop backend from<br/>active list]
        P --> Q{"Attempts left?<br/>&lt; LB_MAX_ATTEMPTS"}
        Q -->|yes| J
        Q -->|no| Q1([502 / 504 All backends failed])
    end

    O --> R[after_request<br/>record metrics]
    R --> S([Response to client])
```

## Configuration file

Backends and routes are both configured in `apython_lb.toml` (loaded from
`APYTHON_LB_CONFIG`, default `/app/apython_lb.toml`) — one file, two
sections, read by `classes/config_file.py`:

| Section | What it defines | Also settable via | Takes effect |
|---|---|---|---|
| `[[backends]]` | Pools of servers to forward traffic to | `POST /v1/manage/configs` | On reload |
| `[[routes]]` | Which path prefix goes to which backend | `POST /v1/manage/routes` | On reload |
| `[settings]` | Tunables (timeouts, limits, intervals) | Environment variables | **Next restart** |

Changes to `[[routes]]` and `[[backends]]` are picked up within one
`CONFIG_POLL_INTERVAL` (default 10s) with no restart. `[settings]` is
different and the table above says so: those values are resolved once at
startup, so editing them takes effect at the next restart. Changing one
that can *never* apply without a restart logs a warning naming the key,
rather than leaving you to wonder why nothing happened.

A complete minimal file — one pool of two servers, with everything under
`/api/` forwarded to it with the prefix stripped:

```toml
[[backends]]
name = "api_pool"
proto = "https"
host = "api.example.com"
servers = ["10.0.0.11", "10.0.0.12"]

[[routes]]
path = "/api/"
backend_name = "api_pool"
route_policy = "round_robin"
url_match = '^api/?(.*)$'
url_rewrite = '\1'
```

That's a working deployment with no API calls: mount the file, and requests
to `/api/users` reach `https://10.0.0.11/users` or `.12/users`.

**File or API?** The file suits anything you want in version control and
applied identically across replicas — it's the declarative option, and the
one to reach for when a ConfigMap or an image rebuild is already part of
how you deploy. The API suits changes you want to make right now without
touching a deployment, and is what the admin UI drives. They work side by
side; the only rule is that each backend name and each route path belongs
to exactly one of them.

> **Deprecated: `routes.toml` / `ROUTE_CONFIG_FILE`.** The image no longer
> ships a `routes.toml`, but one is still read if it exists — so a
> deployment mounting its own keeps working for this release, with a
> deprecation warning logged at startup. A mounted `routes.toml` takes
> precedence over `apython_lb.toml` deliberately: the image bakes in
> `apython_lb.toml`, so that file existing says nothing about intent,
> whereas a `routes.toml` only exists because someone put it there. If the
> modern path won instead, mounting your existing routes file would
> silently serve the image's defaults instead of your config. To migrate,
> rename the file to `apython_lb.toml` (the route syntax is unchanged) and
> move your backends into its `[[backends]]` section if you want them in
> the file too. `ROUTE_CONFIG_FILE` will stop being honoured in a future
> release.

### Settings

Tunables live in `[settings]`, and every one of them can also be set as an
environment variable — **the environment wins**:

```
environment variable  >  [settings] in apython_lb.toml  >  built-in default
```

That order exists so a deployment already setting env vars keeps its exact
behavior now that a file can supply the same values. It's also why the
Docker image sets almost nothing: an `ENV` line in the image would outrank
this file for every user of that image and make it inert. The image sets
only bootstrap paths; the defaults live in `lb_settings.py` and are listed,
commented out, in the shipped `apython_lb.toml`.

```toml
[settings]
rate_limit_requests = 250
lb_upstream_timeout_seconds = 10.0
health_ready_backends = ["canary"]   # or "canary,edge" as an env var
```

Every key in the [Variable Reference](#variable-reference) is available
here under its lowercase name, with these exceptions:

| Not settable in the file | Why |
|---|---|
| `APP_SECRET_KEY`, `MANAGE_BASIC_AUTH` | Secrets. This file is routinely mounted from a ConfigMap, which is not a secret store |
| `SQLITE_DB`, `APYTHON_LB_CONFIG` | Bootstrap — read before the file is parsed |
| `LOG_LEVEL` | Hypercorn re-applies its own logging config after the app's, so a file value would be clobbered for part of the process |
| `HYPERCORN_WORKERS`, `HYPERCORN_WORKER_CLASS` | Read by Hypercorn before the app is imported |

A typo'd key is logged as a warning at startup rather than ignored, and a
value that can't be coerced (`rate_limit_requests = "ten"`) fails the
startup loudly, naming the key and which source it came from.

### Backends

```toml
[[backends]]
name = "my_backend"
proto = "https"
host = "example.com"                      # Host header used for health checks
servers = ["1.2.3.4", "app.example.com"]  # IPs or hostnames
```

| Field | Required | Description |
|---|---|---|
| `name` | yes | What `[[routes]]` entries reference as `backend_name` |
| `proto` | yes | `http` or `https` — how to reach the servers below |
| `host` | yes | The `Host` header sent when health-checking these servers. Note this applies to health checks only — proxied requests forward the client's own `Host` header through to the backend |
| `servers` | yes | Array of IPs or hostnames. Hostnames are resolved via `DNS_NAMESERVERS`, and one hostname resolving to several addresses contributes all of them to the pool |
| `health_check_path` | no | Accepted and stored, but **reserved** — health checks always probe `/`. See [Health checks](#health-checks) |

Backends defined in the file are **read-only from the API and UI's point of
view** — nothing ever writes back to the file, so `/v1/manage` renders them
without a remove button. Edit the file (or its ConfigMap) to change them.

**A backend name may only be claimed by one source.** Creating a backend
whose name the file already defines is rejected outright, and a file edit
claiming a name an API-created backend owns is refused (the previously
loaded file config keeps serving). There's no precedence rule to reason
about: a name is either free or it isn't — the same rule routes follow
below.

### Routes

One `@app.route("/<path:path>")` dispatcher (`@dynamic_route`, in
`decorators/apython_lb.py`) handles every request, looking up the configured
mapping for the incoming path at request time via `classes/route_manager.py`.

```toml
[[routes]]
path = "/"
backend_name = "my_backend"
route_policy = "round_robin"
methods = ["GET", "POST"]

[[routes]]
path = "/v1/"
backend_name = "dns_backend"
route_policy = "sticky_ip"
url_match = '^v1/?(.*)$'
url_rewrite = '\1'
methods = ["GET", "POST"]

# This entry itself isn't part of the shipped default -- only "/" and
# "/v1/" above are. It's here to show `methods` narrowed to something
# other than the ["GET", "POST"] default shown on both entries above, e.g.
# a read-only path that should 405 on anything but GET.
[[routes]]
path = "/reports/"
backend_name = "reports_backend"
route_policy = "round_robin"
methods = ["GET"]
```

| Field | Required | Description |
|---|---|---|
| `path` | yes | Must start and end with `/` (e.g. `/`, `/v1/`) — prefix-matched against the request path, **longest match wins** (nginx `location`-block semantics), so a more specific path doesn't need to be listed before a shorter one it overlaps with |
| `backend_name` | yes | Must match a backend defined in `[[backends]]` above, or registered via `POST /v1/manage/configs` (see [Add backends via curl](#add-backends-via-curl)) |
| `route_policy` | yes | `round_robin`, `sticky_session`, or `sticky_ip` |
| `url_match` / `url_rewrite` | no | nginx-style rewrite, applied to the **full** forwarded path (no leading `/`, and **not** pre-stripped of the `path` prefix above — see the warning below) |
| `methods` | no | List of HTTP methods this mapping accepts. Omitted = `GET` and `POST`. A path match with a disallowed method gets a `405` with an `Allow` header, not a silent fallthrough to another route |

A request matching no configured `path` gets a `404`.

> **⚠️ Upgrading from `v0.5.2` or earlier: configuration moved into one file, and `url_match` semantics changed.**
>
> **One config file.** Backends and routes now live together in
> `apython_lb.toml` (`APYTHON_LB_CONFIG`), replacing the routes-only
> `routes.toml`. Backends no longer have to be created through the API —
> a `[[backends]]` section declares them, so a deployment can be described
> entirely by a mounted file. This is **not** a hard break: a `routes.toml`
> you already mount keeps being read (with a deprecation warning), and
> `hc_path` became optional rather than required. Migrating is a rename.
> See the deprecation note below for the precedence rule between the two
> filenames.
>
> **`url_match`/`url_rewrite` do not pre-strip the matched `path` prefix, and the shipped `/v1/` example's regex changed.**
> `path` above only decides *which route wins* — it never removes anything from the string `url_match` sees. That string is the full Werkzeug-captured path, with no leading `/` (a request to `/v1/foo` gives `url_match` the literal string `"v1/foo"`). To strip a prefix, your own regex has to match it explicitly and not capture it, the same way the `/v1/` entry above does.
>
> That regex also has to account for a request with **nothing after the prefix** — `/v1` or `/v1/` itself, not `/v1/something`. `raw_path` in that case is `"v1"` or `"v1/"`, with no trailing segment for a `(.+)` (one-or-more) group to capture, so a pattern like `^v1/(.+)$` silently fails to match and the path gets forwarded completely **unrewritten** instead of hitting the backend's root — found during real load-testing (it manifests as a 404 from the backend, which can cascade into the [IP tracker](#variable-reference) penalizing the client after a few of them). The shipped `/v1/` entry now uses `^v1/?(.*)$` (optional slash, `*` instead of `+`) to handle all three shapes — `v1`, `v1/`, `v1/foo` — correctly. **If you're running a routes file from an earlier build with a `(.+)$`-style pattern, update it** — a bare request to that prefix now forwards differently (to the backend's root) than it did before, which is itself a behavior change worth testing before you roll it out.
>
> This is specific to `apython_lb.toml` entries. A static `apython_lb()` route can register its own `@app.route("/v1/", defaults={"path": ""})` rule, which hands the bare-prefix case an empty path directly, regardless of what the regex does. That per-route `defaults=` mechanism doesn't exist for the one shared dynamic dispatcher, which is why entries in the file need a regex that handles the bare prefix itself.

**Hot reload**: the file is re-read whenever its mtime changes, polled every
`CONFIG_POLL_INTERVAL` seconds (the same interval `BackendManager` already
polls backend configs with) — editing a mounted file takes effect with no
restart. A bad edit (invalid `route_policy`, unparseable `url_match`, a
`path` missing its trailing slash, a duplicate `path`, …) is rejected and
logged; the *previously loaded, valid* table keeps serving traffic rather
than the app falling over on a typo. At startup, though, a missing or
invalid `apython_lb.toml` fails loud — the app won't come up silently unrouted.

**Overriding the default file**: the image bakes in `apython_lb.toml` from this
repo (same pattern as `MODSECURITY_RULES_FILE`/`modsecurity.conf`) —
reproducing the two routes above out of the box, with the `[[backends]]`
example commented out so a fresh install starts with nothing configured.
Mount your own file over `/app/apython_lb.toml`, or point
`APYTHON_LB_CONFIG` at a different path — a Docker volume locally, or a
Kubernetes `ConfigMap` mounted into the pod, which `kubelet` keeps in sync
with the file on disk automatically.

**Static, code-defined routes are still supported, and coexist with `apython_lb.toml`** —
`apython_lb()` (the original decorator, still in `decorators/apython_lb.py`)
takes `backend_name`/`route_policy`/`url_match`/`url_rewrite` as decorator
kwargs instead of resolving them from `apython_lb.toml`, for anyone who'd rather
wire a specific route in code. See
[Per-route rate limits](#per-route-rate-limits) for the one case that still
needs it. Register one alongside the generic dynamic dispatcher and both work
at once — confirmed directly, not just assumed: Werkzeug ranks routes by
specificity, not registration order, so a static route at a more specific
path (e.g. `/special/<path:path>`) is always tried before the fully-generic
`/<path:path>` dynamic catch-all, regardless of where either is registered.

One real gotcha from that: if a static route's path **overlaps** with a
`apython_lb.toml` entry (the same path, or a prefix of it), the static route
always wins for any URL it matches — Werkzeug never reaches `dynamic_route`
for those requests at all. `RouteManager` has no visibility into the static
side of the app, so an overlapping `apython_lb.toml` entry isn't an error, it's
just silently unreachable for that URL space. Keep static routes and
`apython_lb.toml` entries on non-overlapping paths unless shadowing part of a
dynamic entry is actually what you want.

**Routes can also be managed live, through the API or the `/v1/manage` dashboard** — `apython_lb.toml` isn't the only way to configure routing. Routes created this way are stored in the same SQLite database backend configs already use (`SQLITE_DB`), so they persist across restarts and are visible to every worker via the same poll loop that already watches `apython_lb.toml`.

```bash
curl -X POST https://your-host/v1/manage/routes \
  -H "Content-Type: application/json" \
  -d '{
    "path": "/v2/",
    "backend_name": "v2_backend",
    "route_policy": "round_robin",
    "url_match": "^v2/?(.*)$",
    "url_rewrite": "\\1",
    "methods": "GET,POST"
  }'

curl -X DELETE https://your-host/v1/manage/routes/1
```

`path`, `backend_name`, and `route_policy` are required; `url_match`/
`url_rewrite`/`methods` are optional, same meaning as the `apython_lb.toml`
fields above (`methods` is a comma-separated string here, e.g. `"GET,POST"`
— omit it for the same `GET`+`POST` default). Both endpoints are
`internal_only` like every other `/v1/manage/*` route.

**A route's path can only be defined by one source at a time.** Creating a
route at a path that's already covered — by an existing `apython_lb.toml`
entry *or* another API-created route — is rejected outright with a clear
error, rather than silently overriding or shadowing it. There's no
precedence rule to reason about between the two sources: a path is either
free or it isn't. The reverse direction is covered too — if `apython_lb.toml`
is edited to add a path an API-created route already owns, that reload is
rejected the same way a bad file edit always has been (logged, previous
valid table keeps serving).

API-created routes are also **frozen from `apython_lb.toml`'s side**: nothing
in this app ever writes back to the file. The admin UI reflects this —
routes it rendered from the file show no remove button at all (labelled
"from config file"); only API-created routes get one. To change or remove
a `apython_lb.toml`-sourced route, edit the file (or the mounted ConfigMap)
directly, same as before this existed.

## Variable Reference

Everything below can be set as an environment variable. Most can also be set
in `[settings]` in `apython_lb.toml` under the same name, lowercased — the
environment wins where both are present. See
[Settings](#settings) for the exceptions and the precedence rule.

| Variable | Default | Description |
|---|---|---|
| `IP_TRACKER_404_THRESHOLD` | `4` | Number of 404s within the window before an IP is penalised |
| `IP_TRACKER_WINDOW_SECONDS` | `120` | Rolling window (seconds) in which 404s are counted |
| `IP_TRACKER_PENALTY_DURATION` | `300` | How long (seconds) a penalised IP is blocked |
| `RATE_LIMIT_REQUESTS` | `100` | Max requests per IP within the rate limit window (app-wide limiter) |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Rolling window (seconds) for the rate limiter |
| `LOG_LEVEL` | `INFO` | Effectively a two-position switch (see [Logging](#logging)): `INFO` shows only hypercorn access/startup logs; `DEBUG` shows all app logs too. Config lives in `log_config.py`, applied by both `main.py` and `hypercorn_config.py` |
| `APP_SECRET_KEY` | *(auto-generated)* | Secret key used for sticky session signing. If unset, a random per-process key is generated at startup (logged as a WARNING) — sticky sessions then won't survive restarts or span replicas, so **set it explicitly in production** |
| `MANAGE_BASIC_AUTH` | *(unset)* | Optional `user:password` for HTTP Basic auth on the management UI, `/ws/configs`, and `/metrics`, on top of the internal-IP restriction. Set it in any deployment where the internal network is not fully trusted |
| `MAX_CONTENT_LENGTH` | `16777216` | Maximum request body size in bytes (bodies are buffered in memory for WAF inspection and forwarding) |
| `HEALTH_CHECK_INTERVAL` | `60` | How often (seconds) backends are health-checked. A backend is healthy only when it answers `GET /` with HTTP **200** (see [Health checks](#health-checks)) |
| `CONFIG_POLL_INTERVAL` | `10` | How often (seconds) the DB and `apython_lb.toml` are polled for backend and route changes (see [Configuration file](#configuration-file)) |
| `APYTHON_LB_CONFIG` | `/app/apython_lb.toml` | Path to the config file holding `[[backends]]` and `[[routes]]` — see [Configuration file](#configuration-file) |
| `ROUTE_CONFIG_FILE` | `/app/routes.toml` | **Deprecated.** Legacy routes-only file. Only consulted when a file actually exists at this path, which now only happens if you mounted one; it then takes precedence over `APYTHON_LB_CONFIG` and logs a deprecation warning — see [Configuration file](#configuration-file) |
| `METRICS_HISTORY_INTERVAL` | `5` | How often (seconds) the management UI's metrics sparklines are sampled — see [Metrics dashboard](#metrics-dashboard) |
| `METRICS_HISTORY_POINTS` | `180` | How many samples of history each metrics sparkline keeps (default: ~15 minutes at the 5s interval default) |
| `DNS_NAMESERVERS` | `8.8.8.8,1.1.1.1` | Comma-separated DNS nameservers for backend hostname resolution (the Docker image sets `1.1.1.1`) |
| `LB_MAX_ATTEMPTS` | `3` | Total tries per request before giving up (initial attempt + retries on timeout/connect/request errors) |
| `LB_UPSTREAM_HTTP2` | `true` | Whether the upstream httpx client negotiates HTTP/2 |
| `LB_UPSTREAM_VERIFY_TLS` | `true` | Whether the upstream httpx client (proxying **and** health checks) verifies backend TLS certificates. Only disable for backends with self-signed certs you cannot fix |
| `LB_UPSTREAM_TIMEOUT_SECONDS` | `30` | Per-request timeout (seconds) for forwarding to a backend |
| `STICKY_SESSION_MAX_ENTRIES` | `10000` | Maximum tracked session→backend pins; oldest pins are evicted at capacity |
| `STICKY_IP_MAX_ENTRIES` | `10000` | Maximum tracked IP→backend pins; oldest pins are evicted at capacity |
| `HEALTH_READY_MIN_BACKENDS` | *(unset = all)* | Minimum number of configured backend pools that must each have at least one verified-healthy server before `/health` returns `200`. Unset requires all of them; `0` makes `/health` ready as soon as any backend is configured, regardless of health state — a short circuit for fast rollouts. Clamped to the configured backend count, so an over-large value can't make `/health` permanently unready. Ignored if `HEALTH_READY_BACKENDS` is set (see [Health checks](#health-checks)) |
| `HEALTH_READY_BACKENDS` | *(unset)* | Comma-separated backend names that, if set, are the *only* ones `/health` waits on — point it at one canary backend during a rollout and let the rest catch up asynchronously. Overrides `HEALTH_READY_MIN_BACKENDS` |

## Health checks

A backend server is considered healthy **only when `GET /` (with the
configured `Host` header) returns HTTP `200`** — redirects, `204`, or any
other status mark it unhealthy. This is a deliberate, fixed contract: point
the backend's root at something that returns `200`, or terminate a
lightweight 200 responder on `/`. The `hc_path` config field is accepted and
stored but currently reserved — health checks always probe `/`. If your use
case needs a configurable path or status set, fork and adapt; if it becomes a
popular request we'll revisit with community input.

### `/health`

`/health` reports whether this container is actually ready to receive
traffic — the intended use is a Kubernetes readiness/liveness probe or a
Docker `HEALTHCHECK`, so a rolling deploy doesn't send requests to a
container whose backend pools haven't been verified healthy yet:

- **No backends configured** (fresh install, nothing rolled out yet):
  `200`. There's nothing to be unhealthy.
- **Backends configured:** `200` only once they've been verified healthy by
  the background health-check loop — being configured is not enough, a
  freshly-started container returns `503` until its first health-check pass
  confirms at least one healthy server per backend (or per the
  `HEALTH_READY_MIN_BACKENDS`/`HEALTH_READY_BACKENDS` tunables below).

The response body reports counts (never backend names/IPs, to avoid leaking
topology on a route that's typically not internal-only):

```json
{"status": "healthy", "backends_ready": 2, "backends_total": 2}
```

By default *every* configured backend pool must be healthy before `/health`
goes green. Two tunables loosen that for rollouts where waiting on every
backend isn't the right trade-off:

- `HEALTH_READY_MIN_BACKENDS=<n>` — ready once at least `n` configured
  backends are healthy, instead of all of them. `0` short-circuits
  entirely: `/health` goes green as soon as any backend exists, without
  waiting on health checks at all.
- `HEALTH_READY_BACKENDS=<name>[,<name>...]` — ready once every *named*
  backend is healthy, ignoring the rest. Useful when one backend is a
  reliable signal that the container is correctly configured and the others
  are slower to warm up.

## Metrics dashboard

The `/v1/manage` page renders live sparkline graphs per backend directly
from the metrics already defined in `metrics.py` — no external Prometheus
server or Grafana needed, and nothing leaves the process to produce them.
`classes/metrics_history.py` samples a curated set of metrics straight off
the in-process registry (`.collect()`, not even an internal HTTP call to
this app's own `/metrics`) on a fixed interval, keeping a short bounded
rolling window per backend in memory, and the management WebSocket pushes
updated sparklines to every connected admin session on that same cadence.

Three charts per backend, chosen because together they show a backend-pool
incident developing and resolving in real time:

| Chart | Metric | Shape |
|---|---|---|
| Healthy servers | `backend_healthy_servers{backend_name}` | Raw value over time |
| Retries / interval | `lb_retries_total{backend_name}` | Delta since the previous sample, not the cumulative total — a timeout storm should look like a spike, not a permanent plateau |
| Pool-exhausted events / interval | `lb_no_healthy_backends_total{backend_name}` | Same delta treatment — this is the direct signal for "requests are 503ing because the pool emptied" |

History resets on restart (it's a live-debugging aid, not an audit log) and
is capped at `METRICS_HISTORY_POINTS` samples, taken every
`METRICS_HISTORY_INTERVAL` seconds (defaults: 180 points at 5s intervals,
~15 minutes of history). This is a view onto data that already exists for
anyone scraping `/metrics` with a real Prometheus — it doesn't replace that
for long-term retention, alerting, or cross-instance aggregation, it just
means you don't need one stood up to *see* what's happening on this instance
right now.

## Deployment notes

- **Client identity is the TCP peer address.** Rate limiting, 404 penalties,
  sticky-IP routing, the WAF, and the internal-only restriction all key on
  `remote_addr` — `X-Forwarded-For` is deliberately not trusted. Run
  apython_lb as the first hop from clients. If you must front it with another
  proxy, every client collapses into the proxy's IP: shared rate limits,
  shared 404 penalties, and (for private proxy IPs) an internal-looking
  source for the management UI — so set `MANAGE_BASIC_AUTH`.
- **`/v1/manage`, `/ws/configs`, and `/metrics` are internal-only** (RFC1918 /
  loopback source IPs). IP checks alone are weak on shared networks; add
  `MANAGE_BASIC_AUTH` for real authentication.

## Logging

`LOG_LEVEL` behaves as a single two-position switch rather than a graduated
severity dial:

- **`INFO` (default):** only **hypercorn** access and startup logs are emitted.
  Hypercorn's own loggers are pinned at INFO in `log_config.py` so request
  access logs and startup messages always appear exactly once.
- **`DEBUG`:** everything above, **plus all application logs** (routing,
  health checks, rate limiting, WAF, DNS resolution, etc.).

All application log lines are emitted at `DEBUG` on purpose. This keeps normal
(`INFO`) operation to a clean hypercorn access log and means turning on app
diagnostics is a single, deliberate flip to `DEBUG` — there are no routine app
logs at `INFO`/`WARNING`/`ERROR` to reason about.

The one deliberate exception: **security-significant conditions are logged at
`WARNING`/`ERROR` so they are visible at the default level** — a requested WAF
that failed to initialise (engine load failure, `ERROR`), a per-request WAF
transaction failure (`WARNING`), and a missing `APP_SECRET_KEY` replaced by an
auto-generated key (`WARNING`). These indicate degraded protection, not
routine operation, and should never be hidden behind `DEBUG`.

`httpx` logs one `HTTP Request: ...` line per call at INFO — health checks and
proxied requests would otherwise flood the access log. It is pinned to `WARNING`
and only surfaces its per-request lines when `LOG_LEVEL=DEBUG`, following the
same rule as the app loggers.

Lower-level libraries are noisier still and bury the app's own logs even when
debugging: `httpcore` (connection internals), `hpack` (per-header HTTP/2
encoding), and `aiosqlite` (every query and operation) all emit at DEBUG. They
are pinned to `ERROR` at all levels, so only genuine failures appear.

**No sensitive data is logged at any level.** Request headers and bodies are
never logged. Session IDs are auth-equivalent tokens, so sticky-session logs
emit a non-reversible `sess-<8 hex>` tag (sha256-derived) instead of the raw
session ID — enough to correlate a session across log lines without exposing
the token. Client IPs are retained as core load-balancer operational data
(and are already present in hypercorn's access logs).

## Docker image

The image is based on [`rackitio/pythont`](https://github.com/rackitio/pythont),
a free-threaded (`--disable-gil`) build of CPython compiled on
`debian:trixie-slim` — no official Python image ships a free-threaded
variant for any version yet. Splitting that build out means this project's
own Dockerfile no longer carries the compile recipe, and `pythont` can be
versioned/released independently; see that repo to bump the pinned Python
version. `PYTHON_GIL=0` is set here so the container stays free-threaded
even though `aioquic` (Hypercorn's HTTP/3 dependency) hasn't declared
itself GIL-safe and would otherwise make CPython silently fall back to the
regular GIL the moment HTTP/3 starts. That override is safe specifically
because of how Hypercorn runs QUIC (single event-loop thread, no thread
pool in that path) — see the comment above `ENV PYTHON_GIL=0` in the
`Dockerfile` for the full reasoning, and revisit it if Hypercorn's or
aioquic's internals change.

The container listens on `443/tcp` (HTTP/1.1, HTTP/2) and `443/udp` (HTTP/3
over QUIC), both using the same `/app/cert.pem` / `/app/key.pem`.

### Workers and event loop

Two env vars, read by `hypercorn_config.py` (CLI flags don't expand env vars
in the Dockerfile's exec-form `CMD`, so this is where they're wired up):

| Variable | Default | Description |
|---|---|---|
| `HYPERCORN_WORKERS` | `1` | Number of worker **processes** (`multiprocessing`, `spawn`) sharing the bound ports via `SO_REUSEPORT`. Each is a completely independent process — its own interpreter, its own in-memory IP-tracker/rate-limiter state, its own connection to `/app/data/apython_lb.db` |
| `HYPERCORN_WORKER_CLASS` | `asyncio` | `asyncio` or `uvloop`. **Not** `trio`: `aiosqlite` calls `asyncio.get_event_loop()` internally, which doesn't exist under trio's runtime, so the app fails at startup regardless of GIL/free-threading — trio isn't installed and isn't offered as a choice |

The `PYTHON_GIL=0` safety argument above was verified against both options:
Hypercorn's `uvloop_worker` reuses the exact same single-threaded asyncio
QUIC code path (just a different loop underneath), and `uvloop` itself
ships real `cp314t`/`cp315t` wheels and doesn't trigger CPython's
GIL-reenable at all (confirmed empirically on both). See the Dockerfile
comment for the full breakdown, including why trio was ruled out
independent of any of this.

`HYPERCORN_WORKERS > 1` surfaced a real startup race, also fixed here:
every worker process opens `/app/data/apython_lb.db` and switches it into
WAL mode concurrently, and that transition takes a brief exclusive lock
that doesn't honor the connection's `busy_timeout` — a losing worker used
to crash outright on `database is locked` instead of just waiting.
`classes/sqlite_db.py` now retries that specific case with backoff.

## Performance

Load tested with [k6](https://k6.io/) against a live deployment, exercising
the full request path (WAF inspection, rate limiting, IP tracking, backend
selection, and a real proxied response) rather than just `/health`. The
script is at [`scripts/k6.js`](scripts/k6.js) — update the `BASE_URL` and
`HOST_HEADER` constants at the top (or pass them as `-e` flags) to point it
at your own deployment before running it.

1,500 virtual users, ramped up over 30s, held for 1m, ramped down over 30s:

| Metric | Result |
|---|---|
| Peak throughput | 925 req/s |
| p95 latency | 1.03s (threshold was `<2s`) |
| Failed requests | 0.00% (threshold was `<1%`) |
| Completed iterations | 56,775, zero interrupted |
| Checks passed | 113,550 / 113,550 (100%) |

```
k6 run -e BASE_URL=https://your-host -e HOST_HEADER=your.host.header scripts/k6.js
```

## Running Locally
Hypercorn serves TLS and expects `/app/cert.pem` and `/app/key.pem` inside the container. `*.pem` files are gitignored, so a fresh clone has none — without them every worker crashes at startup with `FileNotFoundError` from `create_ssl_context`. Generate a self-signed pair and mount it:

```bash
mkdir -p certs
openssl req -x509 -newkey rsa:2048 -keyout certs/key.pem -out certs/cert.pem \
  -days 365 -nodes -subj "/CN=localhost"

docker build --target final -t apython_lb:local .
docker run --rm -p 8443:443/tcp -p 8443:443/udp \
  -v "$PWD/certs/cert.pem":/app/cert.pem:ro \
  -v "$PWD/certs/key.pem":/app/key.pem:ro \
  apython_lb:local

curl -sSk https://localhost:8443/health   # -sS so a connection error is shown, not swallowed
```

### Kubernetes

The manifests in `docs/k8s/deploy/` mount a `apython-lb-tls` secret to `/app/cert.pem` and `/app/key.pem`. Both the `apython-lb` and `apython-lb-test` deployments share this one secret, so create it once per cluster from your ACME-issued cert/key before applying the manifests. The deployments also read `APP_SECRET_KEY` from an `app-secrets` secret (see [Variable Reference](#variable-reference)):

```bash
kubectl create secret tls apython-lb-tls \
  --cert=./fullchain.pem \
  --key=./privkey.pem \
  --namespace=default

kubectl create secret generic app-secrets \
  --from-literal=secret-key=<your-secret-key>

kubectl apply -f docs/k8s/deploy/dev-nodeport-apython-lb.yaml
kubectl apply -f docs/k8s/deploy/dev-nodeport-apython-lb-test.yaml
```

To rotate the TLS secret after renewing the cert:

```bash
kubectl create secret tls apython-lb-tls \
  --cert=./fullchain.pem \
  --key=./privkey.pem \
  --namespace=default \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl rollout restart deployment/apython-lb deployment/apython-lb-test --namespace=default
```

## Examples

Most of what this section used to show was wired up in code. It isn't any
more: routes, backends and rewrites all live in
[`apython_lb.toml`](#configuration-file), and `main.py` registers one
generic dispatcher that already applies the app-wide limiter
(`RATE_LIMIT_REQUESTS`/`RATE_LIMIT_WINDOW_SECONDS`) to every route in the
table. There is nothing to hand-write for the common case — so the
remaining code example is last, for the one thing config can't express yet.

### URL rewrite patterns

All three of these go in `apython_lb.toml`. Each was checked against a bare
prefix (`/v1`), a trailing slash (`/v1/`) and a real path
(`/v1/users/123`) — the `/?` and `*` are what make the first two rewrite to
the backend's root instead of being forwarded unrewritten, which is the
footgun described under [Configuration file](#configuration-file).

Strip a prefix — `/v1/users/123` → `/users/123`, and `/v1` or `/v1/` → `/`:

```toml
[[routes]]
path = "/v1/"
backend_name = "my_backend"
route_policy = "sticky_ip"
url_match = '^v1/?(.*)$'
url_rewrite = '\1'
```

Same thing with a named group, if you prefer reading it that way —
`/api/users/123` → `/users/123`:

```toml
[[routes]]
path = "/api/"
backend_name = "my_backend"
route_policy = "round_robin"
url_match = '^api/?(?P<rest>.*)$'
url_rewrite = '\g<rest>'
```

Inject a fixed prefix instead of stripping one — `/files/foo.txt` →
`/static/files/foo.txt`:

```toml
[[routes]]
path = "/files/"
backend_name = "my_backend"
route_policy = "round_robin"
url_match = '^files/?(.*)$'
url_rewrite = 'static/files/\1'
```

`url_match` runs on every request to its route, so keep it simple: a
pattern with nested quantifiers (`(a+)+`) can backtrack catastrophically on
a crafted path.

### Add backends via curl
Backends can also be declared in the config file's `[[backends]]` section
instead of through the API — see [Configuration file](#configuration-file);
a name may only be claimed by one of the two.

These examples use `-k` because the local cert is self-signed, `-sS`
(quiet progress, but **errors still shown** — plain `-s` hides connection
failures entirely), and `-w 'HTTP %{http_code}'` so a request that never
arrived is obvious rather than silent.

**Set `LB` to match the port you published**, not a fixed `8443` — the
[Running Locally](#running-locally) example maps `-p 8443:443`, but if you
ran `-p 443:443` it's `https://localhost` with no port at all:

```bash
LB=https://localhost:8443   # or https://localhost if you published -p 443:443
```

Backend IPs are comma-separated with no spaces; `name`, `proto`, `host` and
`ips` are required (`hc_path` is optional, and stored but not yet used —
see [Health checks](#health-checks)):
```bash
curl -sSk -w '\nHTTP %{http_code}\n' -X POST "$LB/v1/manage/configs" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "multi-backend",
    "proto": "https",
    "host": "example.com",
    "ips": "1.2.3.4,5.6.7.8,app.example.com",
    "hc_path": "/healthz"
  }'
```
A successful create prints `✓ Config saved` and `HTTP 201`.

Check it was saved (API-created backends are the ones carrying a `config
id:` — file-defined ones are listed by name only, since they have no
database row):
```bash
curl -sSk "$LB/v1/manage" | grep -o 'config id: [0-9]*'
```
Delete by ID:
```bash
curl -sSk -w '\nHTTP %{http_code}\n' -X DELETE "$LB/v1/manage/configs/1"
```

#### If curl prints nothing

Plain `curl -s` silences connection errors as well as progress output, so
a request to the wrong port prints **nothing at all** — indistinguishable
from one that was accepted and did nothing. That's why the examples above
use `-sS` instead.

If a request seems to do nothing, or `%{http_code}` comes back as `000`,
curl never reached the server. Check the port against your
`docker run -p` mapping, then check the access log: a request that
genuinely arrived is always logged, so **no log line means it never got
there** — look at the client, not the server.

### Per-route rate limits

A **per-route** limit is the one thing the dynamic table can't express yet,
so it's the remaining reason to reach for the static `@apython_lb`
decorator. Register it on a more specific path than the generic
dispatcher's `/<path:path>` and Werkzeug will prefer it (it ranks by
specificity, not registration order — see
[Configuration file](#configuration-file) for how the two coexist):

```python
# This route gets its own limiter; every other route keeps the app-wide one
@app.route("/api/<path:path>", methods=["GET", "POST"])
@rate_limit(limit=10, window=60)
@apython_lb(backend_name="my_backend", route_policy="round_robin")
def api_proxy(path): pass
```

Rejected requests get a `429` with a `Retry-After` header. Keep the path
off any `[[routes]]` prefix you also care about: a static route always wins
for the URLs it matches, so an overlapping entry in the file is silently
unreachable for those URLs.

## WAF rules

The WAF is powered by [libmodsecurity3](https://github.com/owasp-modsecurity/ModSecurity) and is **enabled by default** in the Docker image and the bundled Kubernetes manifests. The engine is implemented as a `ctypes` wrapper around the libmodsecurity C API — no compiled Python extension or build tools are required. The rules file shipped at `/app/modsecurity.conf` is loaded automatically on startup.

### WAF variables

| Variable | Docker default | Description |
|---|---|---|
| `MODSECURITY_ENABLED` | `true` | Set to `false` to disable the WAF |
| `MODSECURITY_RULES_FILE` | `/app/modsecurity.conf` | Path to the ModSecurity rules file |
| `MODSECURITY_FAIL_CLOSED` | `false` | When `true`, refuse to start (and reject requests on per-request engine failures with a 500) if the WAF was requested but cannot run. When `false`, such failures log at `ERROR`/`WARNING` and traffic continues **uninspected**. The `waf_engine_enabled` Prometheus gauge reports the live state |

### Phase 1 rules (URI and headers — checked before the request body is read)

| ID | Status | Description |
|---|---|---|
| `910001` | 400 | Null byte (`\x00`) in URI or request headers |
| `910002` | 400 | Path traversal pattern (`../`, `..\`) in URI or query args |
| `910003` | 400 | Ambiguous `Transfer-Encoding` value (request smuggling vector) |
| `910004` | 414 | Request URI longer than 2048 characters |
| `910010` | 403 | `User-Agent` matches a known security scanner (sqlmap, nikto, nmap, masscan, w3af, skipfish, dirbuster, gobuster, wfuzz, Burp Suite, Metasploit, Hydra, Havij, Acunetix, Nessus, OpenVAS) |
| `910020` | 403 | SQL injection detected in URI or query string (via libinjection `@detectSQLi`) |
| `910021` | 403 | XSS detected in URI or query string (via libinjection `@detectXSS`) |

### Phase 2 rules (request body — checked after the body is fully received)

| ID | Status | Description |
|---|---|---|
| `910030` | 403 | SQL injection detected in request body or parsed args (via libinjection `@detectSQLi`) |
| `910031` | 403 | XSS detected in request body or parsed args (via libinjection `@detectXSS`) |
| `910032` | 403 | Remote file inclusion — `http://`, `https://`, or `ftp://` URL found in request body or args |

> **Note on rule `910032`:** it blocks *any* request body containing a URL,
> which is a large false-positive surface for JSON APIs whose payloads
> legitimately carry links. If your backends accept URLs in request bodies,
> remove or tune this rule in `modsecurity.conf`.

### Decorator usage

```python
@app.route("/<path:path>", methods=["GET", "POST"])
@rate_limit
@modsec_waf
@apython_lb(backend_name="my_backend", route_policy="round_robin")
def proxy(path): pass
```

`@modsec_waf` is a no-op when `app.modsec` is not configured, so it is safe to leave on routes even when the WAF is disabled.

### Smoke testing

A script at `tests/smoke_waf.sh` exercises all testable rules against a running container. No backends are needed — the WAF blocks requests before they reach the load balancer.

```bash
# Start the container
docker run --rm -p 8443:443 \
  -e MODSECURITY_ENABLED=true \
  -v "$PWD/certs/cert.pem":/app/cert.pem:ro \
  -v "$PWD/certs/key.pem":/app/key.pem:ro \
  apython_lb:local

# In a second terminal (defaults to https://localhost:8443)
bash tests/smoke_waf.sh

# Or against a remote host
bash tests/smoke_waf.sh https://your-host:443
```

The script exits non-zero if any check fails, making it CI-safe.

**Rule 910003 (Transfer-Encoding smuggling)** is not covered by the smoke test. Hypercorn processes the `Transfer-Encoding` header at the transport layer before the ASGI app sees the request, so it never reaches the application-layer WAF. The rule is still worth keeping for deployments where a reverse proxy or different server forwards the raw headers through.

**Path traversal (rule 910002)** is tested via a query parameter (`?file=../../etc/passwd`) rather than the URL path because curl normalises `/../` segments before sending.

## Linting & Formatting
The project uses [ruff](https://docs.astral.sh/ruff/) for linting and formatting, configured in `ruff.toml`.

```bash
python3 -m pip install --user -r requirements-dev.txt   # installs ruff
ruff check .        # lint
ruff check --fix .  # lint + autofix
ruff format .       # format
```

### Git hook (run once per clone)
A pre-commit hook in `.githooks/` runs `ruff check --fix` and `ruff format` on staged
Python files, re-stages the results, and blocks the commit only if unfixable lint
errors remain. Enable it after cloning:

```bash
git config core.hooksPath .githooks
```

That's all teammates need — the hook is tracked in the repo, so it stays in sync.
Requires `ruff` on your `PATH` or importable via `python3 -m ruff` (installed by
`requirements-dev.txt`).

## Running Tests
The project uses `pytest` and includes a dedicated Docker test stage. The production image does not include the `tests/` directory.

Build and run only the test stage from Docker:
```bash
docker build --target test -t apython_lb-test .
```

If the tests fail, the build will fail immediately.

If you want to run tests locally instead of in Docker:
```bash
python3 -m pip install --user -r requirements-dev.txt
python3 -m pytest -q tests
```

## Releases

See [CHANGELOG.md](CHANGELOG.md) for what's changed since the last tag,
including any breaking changes — check it before upgrading.

Releases are cut by pushing a semver tag. The `release` GitHub Actions
workflow ([.github/workflows/release.yml](.github/workflows/release.yml))
then:

1. runs the Docker `test` stage (pytest) — a failure stops the release before
   anything is published;
2. builds the `final` stage for `linux/amd64` and `linux/arm64`;
3. pushes it to Docker Hub as `<DOCKERHUB_USERNAME>/apython_lb` tagged
   `X.Y.Z`, `X.Y`, and `latest`.

One-time setup: add two repository secrets under **Settings → Secrets and
variables → Actions** — `DOCKERHUB_USERNAME` (also used as the image
namespace) and `DOCKERHUB_TOKEN` (a [Docker Hub access
token](https://hub.docker.com/settings/security) with Read & Write scope).

To cut a release:

```bash
git tag -a v0.1.0 -m "v0.1.0"
git push origin v0.1.0
```

Then pull the published image:

```bash
docker pull <dockerhub-username>/apython_lb:0.1.0
```

## Contribution Expectations

- New features must include new or updated tests.
- Bug fixes must include regression tests.
- If a change touches existing behavior, existing tests should be updated to reflect the new contract.
- Pull requests should pass `pytest` before merge.
- The Docker `test` stage is the canonical verification path and should be used in CI if possible.

Test coverage is the best way to keep the project reliable as it grows.
