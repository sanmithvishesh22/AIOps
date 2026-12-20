"""Shared config, env-driven. In-cluster defaults point at the service DNS names
the bootstrap installs; override via env for local/offline runs."""
import os
from urllib.parse import quote


def _timescale_dsn(environ):
    explicit = environ.get("TIMESCALE_DSN")
    if explicit:
        return explicit
    user = environ.get("POSTGRES_USER")
    password = environ.get("POSTGRES_PASSWORD")
    database = environ.get("POSTGRES_DB")
    if user and password and database:
        return (
            f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}"
            f"@timescaledb.aiops:5432/{quote(database, safe='')}"
        )
    raise ValueError(
        "TimescaleDB DSN is not configured: set TIMESCALE_DSN, or set all of "
        "POSTGRES_USER, POSTGRES_PASSWORD and POSTGRES_DB (fail-closed: there "
        "is no built-in credential fallback)"
    )

# Prometheus (raw metrics source of truth)
PROM_URL = os.environ.get("PROM_URL", "http://monitoring-kube-prometheus-prometheus.monitoring:9090")

# TimescaleDB (inference results). Resolved lazily (PEP 562) so that merely
# importing this module on a host without DB env (offline selftests, CI) does
# not fail — the ValueError above fires at first actual use (connect time).
def __getattr__(name):
    if name == "TIMESCALE_DSN":
        return _timescale_dsn(os.environ)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

# Services under test and the metric window defaults
SOCK_NS = os.environ.get("SOCK_NS", "sock-shop")
WINDOW_MIN = int(os.environ.get("WINDOW_MIN", "15"))   # ingest lookback per pull (minutes)
STEP_S = int(os.environ.get("STEP_S", "15"))            # sample step (seconds)
# §9 CONSTANTS — owner-ratified 2026-09-25 + advisor-signed 2026-09-26 (Guide Dhirbitri
# Bora); see experiment/DECISIONS.md. Both sign-off gates are closed, but the baseline
# characterization run is still pending, so the ⚙️ values remain PROVISIONAL: do not treat
# as final until that run freezes them. SLO_WINDOW_S is the SLO evaluation window (60 s) —
# deliberately SEPARATE from WINDOW_MIN (the 15-min ingest lookback); the two are different
# knobs and must not be conflated.
SLO_P95_MS = float(os.environ.get("SLO_P95_MS", "300"))      # ⚙️ recalibrate: nominal_p95 × 1.3–1.5
SLO_ERROR_RATE = float(os.environ.get("SLO_ERROR_RATE", "0.01"))
SLO_WINDOW_S = int(os.environ.get("SLO_WINDOW_S", "60"))     # SLO eval window (NOT WINDOW_MIN)
HORIZON_S = int(os.environ.get("HORIZON_S", "120"))          # ⚙️ must exceed measured pod-ready time
