# TimescaleDB local deployment

`kustomization.yaml` creates the `aiops` namespace and the `timescaledb` Service
and StatefulSet. The StatefulSet expects an externally supplied Secret named
`timescaledb` with non-empty `POSTGRES_USER`, `POSTGRES_PASSWORD`, and
`POSTGRES_DB` keys. No credentials are checked into the resource manifests.

For fresh Kind setup, create the ignored local secret file as described in
[`docs/DEPLOYMENT.md`](../../docs/DEPLOYMENT.md) and run `make up`. The bootstrap
creates the Secret only if absent; it never replaces an existing Secret. The
database configuration code constructs the in-cluster DSN from the three
Secret-backed variables unless `TIMESCALE_DSN` is explicitly supplied to that
process.

## Schema lifecycle

`aiops.core.store.init()` is the canonical idempotent initializer for the
`inference` hypertable. The in-cluster `database-bootstrap` Job runs
`python -m aiops.db_bootstrap`, which calls that initializer, executes the
unchanged `experiment/schema.sql`, and then executes
`migrations/001_inference_unique_constraint.sql`. The migration preserves the
unique key `(ts, module, service, kind)`, detects duplicate keys before adding
the constraint, and refuses an incompatible existing constraint. It does not
delete, truncate, or rewrite data.

The bootstrap Job is a suspended CronJob template and is run once by
`cluster/bootstrap.sh` after TimescaleDB is ready. Re-running the initializer
and migration is intended to be safe; an existing duplicate-key condition is a
stop-and-investigate error, not an automatic cleanup operation. No live database
migration was run as part of the static repository work.
