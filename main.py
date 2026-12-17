# Configure logging
import logging
import os
import secrets
import time

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from quart import Quart, Response, request

from classes import (
    AsyncDb,
    BackendManager,
    ConfigFile,
    IPTracker,
    MetricsHistory,
    ModSecurityEngine,
    RateLimiter,
    RouteManager,
)
from decorators import dynamic_route, internal_only, modsec_waf, rate_limit
from lb_settings import settings
from log_config import configure_logging
from metrics import (
    HTTP_REQUEST_DURATION_SECONDS,
    HTTP_REQUESTS_IN_PROGRESS,
    HTTP_REQUESTS_TOTAL,
)
from modules import broadcast_metrics_update
from routes.v1_manage import v1_manage
from routes.ws_configs import ws_configs

logger = logging.getLogger(__name__)

# Apply logging config before any app objects are created. LOG_LEVEL is
# environment-only (not a [settings] key): Hypercorn re-applies its own
# logging dict after this one, so a file-sourced level would be clobbered
# for part of the process -- see lb_settings.py.
configure_logging()

app = Quart(__name__)
db = AsyncDb()
# One reader for apython_lb.toml, shared by both managers so the file is
# parsed once per change and they can never see different versions of it.
config_file = ConfigFile()
app.config_file = config_file

# Resolve [settings] before constructing anything that reads a setting.
# Order is load-bearing: every class below resolves its defaults from
# `settings` at construction time, so a value the file provides has to be in
# place first. Loading here also means a missing or malformed config file
# fails the import rather than the first request.
config_file.load()
settings.load(config_file.settings)
app.settings = settings
backend_manager = BackendManager(db, config_file=config_file)
app.backend_manager = backend_manager
route_manager = RouteManager(config_file=config_file, db=db)
app.route_manager = route_manager
# These take their tunables from `settings` (ip_tracker_404_threshold,
# rate_limit_requests, …) rather than being passed here -- one default per
# setting, defined once in lb_settings.py.
app.ip_tracker = IPTracker()
app.rate_limiter = RateLimiter()
app.modsec = ModSecurityEngine()
app.metrics_history = MetricsHistory()

# blueprints
app.register_blueprint(v1_manage)
app.register_blueprint(ws_configs)

app.config["PROVIDE_AUTOMATIC_OPTIONS"] = True

# Explicit request-body cap. The WAF and proxy buffer bodies in memory, so the
# bound should be deliberate, not an implicit framework default.
app.config["MAX_CONTENT_LENGTH"] = settings.max_content_length

# Secret key for sticky-session cookie signing. Never ship a hardcoded
# default: if unset, generate a random per-process key (sticky sessions then
# won't survive restarts or span replicas — set APP_SECRET_KEY for that).
app.secret_key = os.environ.get("APP_SECRET_KEY")
if not app.secret_key:
    app.secret_key = secrets.token_hex(32)
    logger.warning(
        "APP_SECRET_KEY not set — generated a random per-process secret key. "
        "Sticky sessions will not survive restarts or be shared across replicas."
    )


async def _run_metrics_history():
    # Broadcasting needs current_app, which add_background_task provides by
    # running this within the app context -- same as backend_manager.start's
    # own background broadcast calls elsewhere in this codebase.
    await app.metrics_history.start(on_sample=broadcast_metrics_update)


@app.before_serving
async def startup():
    await db.initialize()
    app.add_background_task(backend_manager.start)
    app.add_background_task(_run_metrics_history)

    # Already loaded at import for [settings]; this revalidates the route
    # table and is a cheap no-op when the file hasn't changed since.
    # Loaded synchronously (and fail loud if the config file is missing/invalid)
    # so the route table is populated before the app accepts its first
    # request -- route_manager.start() below only handles reloading after
    # this, not the initial load. reload_db() is awaited here too (db is
    # already initialized above) so API-created routes are live from the
    # first request as well, not just after the first poll tick.
    route_manager.load_now()
    await route_manager.reload_db()
    app.add_background_task(route_manager.start)


@app.after_serving
async def shutdown():
    await backend_manager.close()


def _endpoint_label() -> str:
    """
    Used for HTTP_REQUESTS_IN_PROGRESS, which is inc()'d in _start_request_timer
    (before routing resolves which dynamic route matched) and dec()'d in
    _record_request_metrics (after). Both calls must use the same label or the
    gauge drifts out of sync per-label, so this always uses the Werkzeug rule
    -- known before the view runs -- never dynamic_route's more specific
    per-entry label. See _metrics_endpoint_label() for that.
    """
    return request.url_rule.rule if request.url_rule else "unmatched"


def _metrics_endpoint_label() -> str:
    """
    Used by HTTP_REQUEST_DURATION_SECONDS/HTTP_REQUESTS_TOTAL, both recorded
    exactly once per request in _record_request_metrics -- no paired inc/dec
    to keep consistent, so unlike _endpoint_label() above this can safely
    prefer the specific route dynamic_route resolved (decorators/apython_lb.py
    stashes it on request._route_entry_path), so dashboards keep per-route
    labels instead of every dynamic route collapsing into one generic
    "/<path:path>" bucket. Falls back to the Werkzeug rule for static routes
    (/health, /metrics) and unmatched requests, same as before this existed.
    """
    return getattr(request, "_route_entry_path", None) or _endpoint_label()


@app.before_request
async def _start_request_timer():
    request._metrics_start = time.monotonic()
    HTTP_REQUESTS_IN_PROGRESS.labels(method=request.method, endpoint=_endpoint_label()).inc()


@app.after_request
async def _record_request_metrics(response):
    HTTP_REQUESTS_IN_PROGRESS.labels(method=request.method, endpoint=_endpoint_label()).dec()
    endpoint = _metrics_endpoint_label()
    duration = time.monotonic() - getattr(request, "_metrics_start", time.monotonic())
    HTTP_REQUEST_DURATION_SECONDS.labels(method=request.method, endpoint=endpoint).observe(duration)
    HTTP_REQUESTS_TOTAL.labels(
        method=request.method, endpoint=endpoint, status=response.status_code
    ).inc()
    return response


# Every proxied route is configured dynamically via routes.toml
# (ROUTE_CONFIG_FILE, default /app/routes.toml) -- see classes/route_manager.py
# and README.md for the file format. One generic dispatcher here, fanning out
# at request time to however many [[routes]] entries are configured, matched
# by longest path prefix; dynamic_route (decorators/apython_lb.py) does the
# lookup and 404s/405s before any backend is ever selected.
#
# Both rules below register the same broad method set at the Werkzeug level,
# including the "/" rule -- a RouteEntry's own `methods` field is what
# actually narrows things down per path, in dynamic_route. If "/" registered
# a narrower set here (e.g. the GET/HEAD/OPTIONS Werkzeug defaults to when
# methods= is omitted), Werkzeug itself would reject anything else with its
# own 405 before dynamic_route ever got a chance to consult routes.toml --
# which would make a routes.toml entry for path "/" with, say,
# methods = ["POST"] silently impossible to satisfy.
_PROXY_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


# The "/" below and routes.toml's own `path = "/"` entry are two different
# things that happen to share a spelling, not a duplicate or redundant
# route:
#   - This "/" is Werkzeug plumbing. <path:path> alone never matches a bare
#     "/" request (its converter requires at least one non-slash
#     character), so defaults={"path": ""} is the standard idiom to cover
#     that gap -- both rules below call the exact same proxy() function.
#     This line doesn't know or care what's in routes.toml.
#   - routes.toml's "/" is the actual routing decision: the least-specific
#     (catch-all) entry RouteManager.match() falls back to once a request
#     has already reached dynamic_route, when nothing more specific (like
#     "/v1/") claims the path. Exactly nginx's `location /` block.
@app.route("/", defaults={"path": ""}, methods=_PROXY_METHODS, endpoint="proxy")
@app.route("/<path:path>", methods=_PROXY_METHODS, endpoint="proxy")
@rate_limit
@modsec_waf
@dynamic_route
def proxy(path):
    pass


@app.route("/health")
async def health_check():
    ready, healthy, total = backend_manager.readiness()
    body = {
        "status": "healthy" if ready else "unhealthy",
        "backends_ready": healthy,
        "backends_total": total,
    }
    return body, 200 if ready else 503


# Prometheus metrics leak operational detail (backend pool names, health
# counts), so scraping is restricted to internal networks like /v1/manage.
@app.route("/metrics")
@internal_only
async def metrics():
    return Response(generate_latest(), content_type=CONTENT_TYPE_LATEST)


if __name__ == "__main__":
    app.run()
