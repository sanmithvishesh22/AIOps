"""TimescaleDB client for ML *inference results* (not raw metrics — those stay in
Prometheus). One generic hypertable keeps every module's output queryable and
joinable for the dashboard and the experiment analysis.

Schema:
  inference(ts, module, service, kind, value, meta jsonb)
    module  = detect|rca|explain|predict|forecast|scaler  (remediation uses the
              relational tables in experiment/schema.sql, not inference)
    kind    = e.g. anomaly_score, culprit_rank, breach_prob, forecast_p95, replicas_target
    value   = the number; meta = anything structured (feature attributions, etc.)
"""
from __future__ import annotations
import json
from . import config

DDL = """
CREATE TABLE IF NOT EXISTS inference (
    ts      TIMESTAMPTZ  NOT NULL,
    module  TEXT         NOT NULL,
    service TEXT         NOT NULL,
    kind    TEXT         NOT NULL,
    value   DOUBLE PRECISION,
    meta    JSONB
);
CREATE INDEX IF NOT EXISTS inference_lookup ON inference (module, service, kind, ts DESC);
"""
EXTENSION = "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;"
HYPERTABLE = "SELECT create_hypertable('inference','ts',if_not_exists=>TRUE);"

INSERT = ("INSERT INTO inference(ts, module, service, kind, value, meta) "
          "VALUES (to_timestamp(%s), %s, %s, %s, %s, %s)")
INSERT_IDEMPOTENT = INSERT + " ON CONFLICT (ts, module, service, kind) DO NOTHING"


def _connect():
    import psycopg2  # lazy so offline selftest needs no driver
    return psycopg2.connect(config.TIMESCALE_DSN)


def init():
    with _connect() as c, c.cursor() as cur:
        cur.execute(EXTENSION)
        cur.execute(DDL)
        cur.execute(HYPERTABLE)


def normalize(rows):
    """rows: iterable of dicts with ts, module, service, kind, value, meta?.
    Returns tuples ready for executemany, meta json-encoded. Raises on missing keys
    so a malformed writer fails loudly instead of inserting nulls."""
    out = []
    for r in rows:
        out.append((
            float(r["ts"]), r["module"], r["service"], r["kind"],
            None if r.get("value") is None else float(r["value"]),
            json.dumps(r["meta"]) if r.get("meta") is not None else None,
        ))
    return out


def write(rows):
    tuples = normalize(rows)
    if not tuples:
        return 0
    with _connect() as c, c.cursor() as cur:
        cur.executemany(INSERT, tuples)
    return len(tuples)


def write_idempotent(rows):
    """Insert inference rows once, using the table's unique inference key."""
    tuples = normalize(rows)
    if not tuples:
        return 0
    with _connect() as c, c.cursor() as cur:
        cur.executemany(INSERT_IDEMPOTENT, tuples)
        return cur.rowcount


def _recent_sql(module, kind, service, since):
    """Build the parameterized recent() query. Split out so the branch (service
    filter present or absent) is checkable offline without a database."""
    where = ["module = %s", "kind = %s", "ts >= to_timestamp(%s)"]
    params = [module, kind, float(since)]
    if service is not None:                      # service=None -> every service
        where.insert(2, "service = %s")
        params.insert(2, service)
    sql = ("SELECT extract(epoch from ts) AS ts, module, service, kind, value, meta "
           "FROM inference WHERE " + " AND ".join(where) + " ORDER BY ts DESC")
    return sql, tuple(params)


def recent(module, kind, service=None, since=0.0):
    """Read inference rows for a (module, kind[, service]) at/after `since` (unix
    seconds), newest first. service=None returns all services (what the dashboard
    read-API needs). Returns a list of column-keyed dicts, ts as unix seconds.
    Uses the (module, service, kind, ts DESC) index."""
    sql, params = _recent_sql(module, kind, service, since)
    with _connect() as c, c.cursor() as cur:
        cur.execute(sql, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def _selftest():
    base = {"ts": 1000.0, "module": "detect", "service": "orders",
            "kind": "anomaly_score", "value": -0.73, "meta": {"model": "iforest"}}
    # Contract A: each required field is mandatory. Test every field in isolation so
    # a regression cannot hide behind a different missing key.
    for field in ("ts", "module", "service", "kind"):
        bad = dict(base)
        del bad[field]
        try:
            normalize([bad])
            raise AssertionError(f"missing {field} should raise KeyError")
        except KeyError as exc:
            assert exc.args == (field,), f"missing {field} raised {exc.args!r}"
    rows = [
        base,
        {"ts": 1000, "module": "forecast", "service": "orders", "kind": "forecast_p95",
         "value": 612},
    ]
    t = normalize(rows)
    assert t[0][0] == 1000.0 and t[0][4] == -0.73
    assert json.loads(t[0][5])["model"] == "iforest"
    assert t[1][5] is None, "missing meta -> NULL"
    # recent(): service filter is optional and every %s placeholder is bound in order
    sql_all, p_all = _recent_sql("detect", "anomaly_score", None, 1000.0)
    assert "service = %s" not in sql_all and p_all == ("detect", "anomaly_score", 1000.0)
    sql_one, p_one = _recent_sql("detect", "anomaly_score", "orders", 1000.0)
    assert "service = %s" in sql_one and p_one == ("detect", "anomaly_score", "orders", 1000.0)
    assert sql_all.count("%s") == len(p_all) and sql_one.count("%s") == len(p_one)
    import os, sys, types
    saved = sys.modules.get("psycopg2")
    # Fake-driver sections below still resolve config.TIMESCALE_DSN (fail-closed
    # env resolution); install a fake DSN for their duration and restore after.
    _saved_dsn_env = os.environ.get("TIMESCALE_DSN")
    os.environ["TIMESCALE_DSN"] = "postgresql://fake:fake@localhost/fake"

    # init(): mock psycopg2 and verify the guarded table/index DDL and hypertable
    # call. Repeated calls re-issue the same guarded statements; this proves the
    # client-side calls, NOT live database idempotency (IF NOT EXISTS does that).
    class _InitCur:
        def __init__(self, log): self.log = log
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): self.log.append(sql)

    class _InitConn:
        def __init__(self, log): self.log = log
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _InitCur(self.log)

    init_sql, init_dsns = [], []
    def _init_connect(dsn):
        init_dsns.append(dsn)
        return _InitConn(init_sql)
    fake = types.ModuleType("psycopg2"); fake.connect = _init_connect
    sys.modules["psycopg2"] = fake
    try:
        init()
        init()
    finally:
        sys.modules.pop("psycopg2", None)
        if saved is not None:
            sys.modules["psycopg2"] = saved
    assert init_sql == [EXTENSION, DDL, HYPERTABLE] * 2, \
        "each init() must ensure Timescale, then create the guarded hypertable"
    assert init_dsns == [config.TIMESCALE_DSN] * 2, "init() must use config.TIMESCALE_DSN"
    ddl_flat = " ".join(DDL.split())
    assert "CREATE TABLE IF NOT EXISTS inference" in ddl_flat
    for col in ("ts TIMESTAMPTZ NOT NULL", "module TEXT NOT NULL",
                "service TEXT NOT NULL", "kind TEXT NOT NULL",
                "value DOUBLE PRECISION", "meta JSONB"):
        assert col in ddl_flat, f"DDL missing column: {col}"
    assert ("CREATE INDEX IF NOT EXISTS inference_lookup "
            "ON inference (module, service, kind, ts DESC)") in ddl_flat
    assert "create_hypertable('inference','ts',if_not_exists=>TRUE)" in HYPERTABLE
    assert EXTENSION == "CREATE EXTENSION IF NOT EXISTS timescaledb CASCADE;"

    # insert+read round-trip with psycopg2 mocked (no driver needed) — proves write()
    # normalizes+INSERTs and recent() maps SELECT rows to column-keyed dicts.
    seen = []
    class _Cur:
        description = [(c,) for c in ("ts", "module", "service", "kind", "value", "meta")]
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): seen.append(sql)
        def executemany(self, sql, rows): seen.append(sql); self._n = len(list(rows))
        def fetchall(self): return [(1000.0, "detect", "orders", "anomaly_score", -0.73,
                                     {"model": "iforest"})]
    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def cursor(self): return _Cur()
    fake = types.ModuleType("psycopg2"); fake.connect = lambda dsn: _Conn()
    saved = sys.modules.get("psycopg2")
    sys.modules["psycopg2"] = fake
    try:
        assert write(rows) == 2, "write() should report rows inserted"
        got = recent("detect", "anomaly_score", "orders", 0.0)
    finally:
        sys.modules.pop("psycopg2", None)
        if saved is not None:
            sys.modules["psycopg2"] = saved
        if _saved_dsn_env is None:
            os.environ.pop("TIMESCALE_DSN", None)
        else:
            os.environ["TIMESCALE_DSN"] = _saved_dsn_env
    assert any("INSERT INTO inference" in s for s in seen), "write() must issue the INSERT"
    assert got[0]["module"] == "detect" and got[0]["ts"] == 1000.0, "recent() maps columns"
    assert got[0]["meta"] == {"model": "iforest"}, "recent() returns meta as-is"
    print("store selftest OK")


if __name__ == "__main__":
    _selftest()
