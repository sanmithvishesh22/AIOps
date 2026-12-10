from pathlib import Path
import os
import subprocess

import yaml


ROOT = Path(__file__).resolve().parents[1]
POSTGRES_KEYS = {"POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"}


def _documents(path):
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def _pod_specs(document):
    spec = document.get("spec", {})
    kind = document.get("kind")
    if kind == "CronJob":
        return [spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})]
    if kind == "Job":
        return [spec.get("template", {}).get("spec", {})]
    if kind in {"Deployment", "StatefulSet", "DaemonSet"}:
        return [spec.get("template", {}).get("spec", {})]
    return []


def test_platform_kustomization_resources_exist_and_config_is_nonsecret():
    kustomization = yaml.safe_load(
        (ROOT / "deploy/platform/base/kustomization.yaml").read_text(encoding="utf-8")
    )
    for resource in kustomization["resources"]:
        assert (ROOT / "deploy/platform/base" / resource).is_file()

    config = _documents(ROOT / "deploy/platform/base/aiops-config.yaml")[0]
    assert config["kind"] == "ConfigMap"
    assert "TIMESCALE_DSN" not in config["data"]
    assert not any("PASSWORD" in key or "TOKEN" in key for key in config["data"])


def test_ingestion_cronjob_uses_namespaced_config_and_retries_failures():
    cronjob = _documents(ROOT / "deploy/platform/base/ingest-cronjob.yaml")[0]
    assert cronjob["kind"] == "CronJob"
    assert cronjob["spec"]["schedule"] == "*/5 * * * *"
    assert cronjob["spec"]["concurrencyPolicy"] == "Forbid"
    assert cronjob["spec"]["jobTemplate"]["spec"]["backoffLimit"] == 1
    pod = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["containers"][0]["command"] == [
        "python", "-m", "aiops.ingestion.pipeline"
    ]
    kustomization = yaml.safe_load(
        (ROOT / "deploy/platform/base/kustomization.yaml").read_text(encoding="utf-8")
    )
    assert kustomization["namespace"] == "aiops"


def test_database_secret_references_have_external_creation_path():
    secret_file = ROOT / ".gitignore"
    dockerignore = ROOT / ".dockerignore"
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    assert "deploy/timescaledb/local-secrets.env" in secret_file.read_text(encoding="utf-8")
    assert "deploy/timescaledb/local-secrets.env" in dockerignore.read_text(encoding="utf-8")
    assert "TIMESCALE_SECRET_FILE" in bootstrap
    assert "kube create secret generic timescaledb" in bootstrap

    paths = [
        ROOT / "deploy/timescaledb/resources.yaml",
        ROOT / "deploy/platform/base/ingest-cronjob.yaml",
        ROOT / "deploy/platform/base/database-bootstrap-cronjob.yaml",
        ROOT / "deploy/platform/base/workflow-cronjobs.yaml",
        ROOT / "deploy/platform/base/scaler.yaml",
        ROOT / "deploy/platform/base/dashboard.yaml",
    ]
    configmap_refs = []
    for path in paths:
        for doc in _documents(path):
            pod_spec = doc.get("spec", {}).get("template", {}).get("spec", {})
            containers = pod_spec.get("containers", [])
            for container in containers:
                configmap_refs.extend(
                    item.get("configMapRef", {}).get("name")
                    for item in container.get("envFrom", [])
                    if item.get("configMapRef")
                )
                env = container.get("env", [])
                secret_refs = [
                    item.get("valueFrom", {}).get("secretKeyRef")
                    for item in env
                    if item.get("valueFrom", {}).get("secretKeyRef")
                ]
                for ref in secret_refs:
                    assert ref["name"] == "timescaledb"
                    assert ref["key"] in POSTGRES_KEYS
    assert set(configmap_refs) == {"aiops-config"}


def test_every_rendered_platform_pod_resolves_config_and_secret_dependencies():
    config = _documents(ROOT / "deploy/platform/base/aiops-config.yaml")[0]
    assert set(config["data"]) >= {
        "PROM_URL", "SOCK_NS", "WINDOW_MIN", "STEP_S", "SLO_P95_MS",
        "SLO_ERROR_RATE", "SLO_WINDOW_S", "HORIZON_S", "SLO_MAJOR_P95_MS",
    }
    assert not any("PASSWORD" in key or "DSN" in key for key in config["data"])

    pod_specs = []
    for path in (ROOT / "deploy/platform/base").glob("*.yaml"):
        for document in _documents(path):
            pod_specs.extend(_pod_specs(document))
    assert pod_specs

    for pod in pod_specs:
        for container in pod.get("containers", []):
            assert {
                source["configMapRef"]["name"]
                for source in container.get("envFrom", [])
                if "configMapRef" in source
            } <= {config["metadata"]["name"]}
            for env in container.get("env", []):
                ref = env.get("valueFrom", {}).get("secretKeyRef")
                if ref:
                    assert ref["name"] == "timescaledb"
                    assert ref["key"] in POSTGRES_KEYS

        if pod.get("serviceAccountName") == "aiops-scaler":
            assert pod["serviceAccountName"] == "aiops-scaler"
        else:
            assert pod.get("automountServiceAccountToken") is False

    timescaledb = _documents(ROOT / "deploy/timescaledb/resources.yaml")
    service = next(document for document in timescaledb if document["kind"] == "Service")
    statefulset = next(document for document in timescaledb if document["kind"] == "StatefulSet")
    assert service["metadata"]["name"] == "timescaledb"
    pod = _pod_specs(statefulset)[0]
    assert pod["automountServiceAccountToken"] is False
    assert {env["valueFrom"]["secretKeyRef"]["key"] for env in pod["containers"][0]["env"]} == POSTGRES_KEYS
    assert {claim["metadata"]["name"] for claim in statefulset["spec"]["volumeClaimTemplates"]} == {"data"}
    assert {mount["name"] for mount in pod["containers"][0]["volumeMounts"]} == {"data"}


def test_scaler_rbac_is_namespaced_and_read_only():
    role, binding = _documents(ROOT / "deploy/platform/scaler-rbac.yaml")
    assert role["kind"] == "Role"
    assert role["metadata"]["namespace"] == "sock-shop"
    assert role["rules"] == [{
        "apiGroups": ["apps"],
        "resources": ["deployments"],
        "verbs": ["get"],
    }]
    assert binding["kind"] == "RoleBinding"
    assert binding["metadata"]["namespace"] == "sock-shop"
    assert binding["subjects"][0]["namespace"] == "aiops"


def test_workflow_cronjobs_are_suspended_and_have_expected_image_modules():
    cronjobs = []
    for path in (
        ROOT / "deploy/platform/base/database-bootstrap-cronjob.yaml",
        ROOT / "deploy/platform/base/workflow-cronjobs.yaml",
        ROOT / "deploy/platform/base/scaler.yaml",
    ):
        cronjobs.extend(doc for doc in _documents(path) if doc["kind"] == "CronJob")
    by_name = {job["metadata"]["name"]: job for job in cronjobs}
    assert by_name.keys() >= {
        "database-bootstrap", "aiops-detect", "aiops-rca", "aiops-explainability",
        "aiops-forecast", "aiops-predict", "aiops-scaler",
    }
    for name, job in by_name.items():
        assert job["spec"]["suspend"] is True, name

    scaler_container = by_name["aiops-scaler"]["spec"]["jobTemplate"]["spec"][
        "template"
    ]["spec"]["containers"][0]
    assert scaler_container["command"] == ["python", "-m", "aiops.scaling", "--from-db"]
    assert "--apply" not in scaler_container["command"]
    assert "--write" not in scaler_container["command"]

    for path in (
        ROOT / "deploy/platform/base/workflow-cronjobs.yaml",
        ROOT / "deploy/platform/base/scaler.yaml",
    ):
        for doc in _documents(path):
            if doc["kind"] != "CronJob":
                continue
            command = doc["spec"]["jobTemplate"]["spec"]["template"]["spec"][
                "containers"
            ][0]["command"]
            module = command[2]
            assert (ROOT / Path(*module.split(".")) / "__main__.py").exists()


def test_image_build_contexts_include_bootstrap_files_and_dashboard_contract():
    root_dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY aiops ./aiops" in root_dockerfile
    assert "COPY migrations ./migrations" in root_dockerfile
    assert "COPY experiment/schema.sql ./experiment/schema.sql" in root_dockerfile

    image_script = (ROOT / "cluster/platform-image.sh").read_text(encoding="utf-8")
    for image in ("aiops:dev", "aiops-dashboard-api:dev", "aiops-dashboard-ui:dev"):
        assert image in image_script
    for image in ("aiops:dev", "aiops-dashboard-api:dev", "aiops-dashboard-ui:dev"):
        assert f"kind load docker-image {image}" in image_script

    ui_dockerfile = (ROOT / "aiops/dashboard/ui/Dockerfile").read_text(encoding="utf-8")
    assert "VITE_API_MODE=live" in ui_dockerfile
    assert "npm ci" in ui_dockerfile
    assert "aiops-dashboard/api" not in ui_dockerfile
    nginx = (ROOT / "aiops/dashboard/ui/nginx.conf").read_text(encoding="utf-8")
    assert "proxy_pass http://127.0.0.1:8081/api/;" in nginx


def test_bootstrap_order_and_idempotent_migration_contract_are_explicit():
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    positions = [
        bootstrap.rindex("ensure_timescale_secret"),
        bootstrap.index("bash cluster/platform-image.sh"),
        bootstrap.index("kube apply -k deploy/timescaledb"),
        bootstrap.index("create job \"$bootstrap_job\""),
        bootstrap.index("kube apply -k deploy/platform/overlays/local"),
    ]
    assert positions == sorted(positions)

    migration = (ROOT / "migrations/001_inference_unique_constraint.sql").read_text(
        encoding="utf-8"
    ).upper()
    assert "UNIQUE (TS, MODULE, SERVICE, KIND)" in migration
    assert "HAVING COUNT(*) > 1" in migration
    assert "DROP TABLE" not in migration
    assert "TRUNCATE" not in migration
    assert "DELETE FROM" not in migration


def test_make_deploy_refuses_a_different_current_kube_context(tmp_path):
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        "#!/bin/sh\n"
        "case \" $* \" in\n"
        "  *' config current-context '*) echo kind-other; exit 0 ;;\n"
        "esac\n"
        "echo unexpected kubectl call: $* >&2; exit 97\n",
        encoding="utf-8",
    )
    kubectl.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"

    result = subprocess.run(
        ["make", "deploy"], cwd=ROOT, env=env, text=True,
        capture_output=True, check=False,
    )

    assert result.returncode != 0
    assert "expected 'kind-aiops-m2-verify'" in result.stderr
    assert "unexpected kubectl call" not in result.stderr


def test_make_down_refuses_protected_cluster_before_kind_call(tmp_path):
    kind = tmp_path / "kind"
    kind.write_text(
        "#!/bin/sh\n"
        "echo unexpected kind call: $* >&2\n"
        "exit 97\n",
        encoding="utf-8",
    )
    kind.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"

    result = subprocess.run(
        ["make", "down", "CLUSTER=aiops"], cwd=ROOT, env=env, text=True,
        capture_output=True, check=False,
    )

    assert result.returncode != 0
    assert "Refusing to delete protected or non-verification cluster 'aiops'" in result.stderr
    assert "unexpected kind call" not in result.stderr


def test_make_deploy_refuses_shared_default_kubeconfig_before_kubectl(tmp_path):
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        "#!/bin/sh\necho unexpected kubectl call: $* >&2\nexit 97\n",
        encoding="utf-8",
    )
    kubectl.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{tmp_path}{os.pathsep}{env['PATH']}"
    env["KUBECONFIG"] = f"{Path.home()}/.kube/config"

    result = subprocess.run(
        ["make", "deploy"], cwd=ROOT, env=env, text=True,
        capture_output=True, check=False,
    )

    assert result.returncode != 0
    assert "Refusing shared default kubeconfig" in result.stderr
    assert "unexpected kubectl call" not in result.stderr


def test_bootstrap_and_image_loader_refuse_protected_cluster_before_side_effects():
    for script in ("cluster/bootstrap.sh", "cluster/platform-image.sh"):
        result = subprocess.run(
            ["bash", script], cwd=ROOT,
            env={**os.environ, "CLUSTER": "aiops"}, text=True,
            capture_output=True, check=False,
        )
        assert result.returncode != 0
        assert "Refusing" in result.stderr
