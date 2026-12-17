# Changelog

All notable changes to apython_lb are documented here, starting from this
file's creation. Format loosely follows [Keep a
Changelog](https://keepachangelog.com/en/1.0.0/). Releases are cut as
annotated git tags (see [Releases](README.md#releases) in the README) —
entries here aren't retroactively populated for `v0.1.0`–`v0.5.2`, which
predate this file; see `git log <tag>` or the repo's tag list for that
history.

## [Unreleased]

### Added

- **Settings in the config file**: a `[settings]` table in `apython_lb.toml`
  now supplies the tunables that were previously environment-only, resolved
  as `environment > file > built-in default`. The environment still wins so
  an existing deployment keeps its exact behavior; for that to mean
  anything the image had to stop setting them, so the Dockerfile's `ENV`
  block shrank to bootstrap paths only (an `ENV` there would outrank the
  file for every user of the image). `lb_settings.py` became the single
  place a default is defined. Secrets (`APP_SECRET_KEY`,
  `MANAGE_BASIC_AUTH`) and bootstrap values (`SQLITE_DB`, `LOG_LEVEL`,
  `HYPERCORN_*`) stay environment-only by design, and the README lists why.
  Unlike routes and backends, `[settings]` is resolved once at startup, so
  edits apply at the next restart — and changing a key that can never apply
  without one logs a warning naming it instead of silently doing nothing.
  A typo'd key warns; an uncoercible value fails startup naming the source.

### Fixed

- `IP_TRACKER_404_THRESHOLD` and `IP_TRACKER_WINDOW_SECONDS` had two
  different defaults each — `10`/`60` in `classes/ip_tracker.py` and
  `4`/`120` in `main.py` — and which applied depended on which caller
  constructed the tracker. `main.py` won in practice, so the live values
  (`4`/`120`) are now the single documented default. The same duplication
  existed for `RATE_LIMIT_*` and `CONFIG_POLL_INTERVAL`, read in two places
  each.

### ⚠️ Breaking

- `routes.toml`'s shipped `/v1/` entry's `url_match` changed from
  `^v1/(.+)$` to `^v1/?(.*)$`. A bare request to a configured path prefix
  (e.g. `/v1` or `/v1/`, with nothing after it) now rewrites to the
  backend's root instead of forwarding completely unrewritten. If you're
  running a `routes.toml` based on an earlier build with the old pattern,
  update it and verify the new behavior before rolling out.
  ([#9](https://github.com/rackitio/apython_lb/pull/9))

### Added

- **Dynamic route configuration** (`routes.toml`, `ROUTE_CONFIG_FILE`): path
  → backend/policy/rewrite/methods mappings, hot-reloaded on change (no
  restart), replacing routes hardcoded in `main.py`. One generic dispatcher
  (`@dynamic_route`) matches by longest path prefix (nginx
  `location`-block semantics); a per-route `methods` field returns `405` +
  `Allow` for a disallowed method instead of falling through. Static,
  code-defined routes (`apython_lb()`) still work and coexist with
  `routes.toml` in the same app — confirmed a more specific static route
  always wins over the generic dynamic catch-all (Werkzeug ranks by
  specificity, not registration order); the corresponding gotcha is that an
  overlapping `routes.toml` entry is silently shadowed if a static route
  also covers that path. The `docs/k8s/deploy/` example manifests now show
  (commented out, opt-in) how to mount a ConfigMap over the image's
  baked-in default `routes.toml`, matching the existing TLS-secret
  `subPath` mount pattern already used there.
  ([#9](https://github.com/rackitio/apython_lb/pull/9))
- **Live metrics dashboard** on `/v1/manage`: per-backend sparkline graphs
  sampled directly from the in-process Prometheus registry (`metrics.py`)
  on a fixed interval (`METRICS_HISTORY_INTERVAL`/`METRICS_HISTORY_POINTS`)
  — no external Prometheus/Grafana needed. Three metrics per backend, one
  chart each:
  - `backend_healthy_servers{backend_name}` — raw gauge value over time
  - `lb_retries_total{backend_name}` — delta since the previous sample (a
    per-interval rate, not the raw cumulative counter)
  - `lb_no_healthy_backends_total{backend_name}` — same delta treatment;
    the direct signal for "requests are 503ing because the pool emptied"

  Pushed to every connected admin session over the existing `/ws/configs`
  WebSocket on the sampler's own interval.
  ([#10](https://github.com/rackitio/apython_lb/pull/10))
- **Programmable route API**: routes can now be created and removed live,
  via `POST`/`DELETE /v1/manage/routes` or a new "Add Route"/"Routes"
  section on the `/v1/manage` dashboard — `routes.toml` is no longer the
  only way to configure routing. API-created routes persist in the same
  SQLite database backend configs already use, and are polled/broadcast
  the same way. A path can only be defined by one source (file or API) at
  a time — creating a route at a path either source already owns is
  rejected outright, and `routes.toml`-sourced routes stay read-only from
  the API/UI's side (nothing writes back to the file).
  ([#11](https://github.com/rackitio/apython_lb/pull/11))

- **Backends in the config file**, closing the parity gap with routes:
  a `[[backends]]` section in the new unified `apython_lb.toml`
  (`APYTHON_LB_CONFIG`) declares backend pools without any API call, so a
  deployment can be described entirely by a mounted file or ConfigMap.
  `servers` is a native TOML array rather than a delimited string. The
  same one-owner rule routes already follow applies: a backend name may be
  claimed by the file or by `POST /v1/manage/configs`, never both, and
  collisions are rejected in either direction instead of one silently
  shadowing the other. File-defined backends render read-only in
  `/v1/manage` — nothing ever writes back to the file. Both sections are
  read through one shared `ConfigFile` (`classes/config_file.py`), so the
  file is parsed once per change and both managers always see the same
  version of it.
  ([#12](https://github.com/rackitio/apython_lb/pull/12))

### Deprecated

- `routes.toml` and `ROUTE_CONFIG_FILE`, superseded by `apython_lb.toml`
  and `APYTHON_LB_CONFIG`. The image no longer ships a `routes.toml`, but
  one is still read when it exists so deployments mounting their own keep
  working for this release, with a deprecation warning at startup; a
  mounted legacy file deliberately takes precedence over the image's baked
  in default (see the README for why). Rename the file to migrate — the
  route syntax is unchanged. ([#12](https://github.com/rackitio/apython_lb/pull/12))

### Fixed

- `routes.toml`'s own inline comment incorrectly claimed `url_match` runs
  against the path *after* the `path` prefix is stripped — it never did.
  Corrected to describe the real contract: the full forwarded path, no
  leading slash, not pre-stripped of whatever `path` prefix matched the
  route. ([#9](https://github.com/rackitio/apython_lb/pull/9))
- The metrics dashboard's per-backend Counters (retries, pool-exhausted
  events) reported a delta of `0` on a series' first-ever observation
  instead of the real value — a backend's first failure, exactly the case
  the dashboard exists to catch, was invisible on the chart. Caught by
  replaying a real incident end-to-end against a live container before
  shipping, not just in unit tests.
  ([#10](https://github.com/rackitio/apython_lb/pull/10))

## [v0.5.2] and earlier

Not tracked in this file. See `git log v0.5.2` (or any earlier tag) and the
repository's tag list for history up to this point.
