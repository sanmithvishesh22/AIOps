# Platform manifests

`base/` contains the local configuration, suspended CLI CronJob templates,
TimescaleDB bootstrap template and live-mode dashboard. `overlays/local/` renders
the base for Kind. Rendering is local and non-mutating:

```bash
kubectl kustomize deploy/platform/overlays/local
```

Apply the platform to an already bootstrapped cluster with `make deploy`. It
applies the overlay and `scaler-rbac.yaml`. Full fresh-environment sequencing,
external Secret provisioning, build/load commands, bootstrap and recovery are in
[`docs/DEPLOYMENT.md`](../../docs/DEPLOYMENT.md).

All workflow CronJobs are suspended. Ingestion runs on its configured five-minute
schedule; detection, RCA, explainability, forecasting, prediction and scaling are
manual templates and start only when an operator creates a Job from the template.
The scaler has only namespaced `get deployments` permission and the template does
not pass `--apply` or `--write`.

The dashboard API and UI share one Pod: the API binds `127.0.0.1:8081`, and the
Nginx UI proxies `/api/` to that loopback endpoint. The UI is built with
`VITE_API_MODE=live`; the Service exposes only the UI on Kind's existing NodePort.

The `aiops-config` ConfigMap contains non-secret runtime values only. Each
database-using Pod receives `POSTGRES_USER`, `POSTGRES_PASSWORD`, and
`POSTGRES_DB` from the external `timescaledb` Secret. It does not contain a DSN.
The Secret's creation and reuse behavior is documented in the deployment guide.
