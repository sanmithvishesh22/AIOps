"""Static checks for deployment source, dependency, image and manifest integrity."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
SOCK_SHOP_REVISION = "9dff06fae4981921caec6a62393a6ebfce4b3e3f"


def documents(path: Path):
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


def test_sock_shop_source_is_immutable_and_documents_same_revision():
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    docs = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    assert f"SOCK_SHOP_REVISION={SOCK_SHOP_REVISION}" in bootstrap
    assert f"${{SOCK_SHOP_REVISION}}/deploy/kubernetes/complete-demo.yaml" in bootstrap
    assert "microservices-demo/microservices-demo" in docs
    assert SOCK_SHOP_REVISION in docs
    assert "/master/" not in bootstrap


def test_python_requirements_are_exact_pins():
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    entries = [line.strip() for line in requirements
               if line.strip() and not line.lstrip().startswith(("#", "--"))]
    assert entries
    assert all(re.match(r"^[A-Za-z0-9_.-]+==[^;\s]+(?:\s*;\s*.+)?$", line)
               for line in entries)
    assert "numpy==2.3.2" in entries
    assert "torch==2.15.0+cpu ; sys_platform == \"linux\"" in entries
    assert "torch==2.15.0 ; sys_platform == \"darwin\"" in entries
    assert not any(line.startswith(("fastapi", "uvicorn", "prophet")) for line in entries)
    pinned_names = {line.split("==", 1)[0].lower().replace("_", "-") for line in entries}
    assert pinned_names >= {
        "numpy", "pandas", "scikit-learn", "requests", "psycopg2-binary",
        "kubernetes", "pyyaml", "torch", "shap", "aiohappyeyeballs",
        "aiohttp", "aiohttp-retry", "aiosignal", "annotated-types", "attrs",
        "certifi", "charset-normalizer", "cloudpickle", "durationpy", "filelock",
        "frozenlist", "fsspec", "idna", "jinja2", "joblib", "llvmlite",
        "markupsafe", "mpmath", "multidict", "networkx", "numba", "oauthlib",
        "packaging", "propcache", "pydantic", "pydantic-core", "python-dateutil",
        "pytz", "requests-oauthlib", "scipy", "setuptools", "six", "slicer",
        "sympy", "threadpoolctl", "tqdm", "typing-extensions", "typing-inspection",
        "tzdata", "urllib3", "websocket-client", "yarl",
    }


def test_image_contexts_contain_required_runtime_and_schema_files():
    root_dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    api_dockerfile = (ROOT / "aiops/dashboard/Dockerfile").read_text(encoding="utf-8")
    ui_dockerfile = (ROOT / "aiops/dashboard/ui/Dockerfile").read_text(encoding="utf-8")
    image_script = (ROOT / "cluster/platform-image.sh").read_text(encoding="utf-8")
    root_ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    ui_ignore = (ROOT / "aiops/dashboard/ui/.dockerignore").read_text(encoding="utf-8")

    for line in (
        "COPY aiops ./aiops",
        "COPY migrations ./migrations",
        "COPY experiment/schema.sql ./experiment/schema.sql",
    ):
        assert line in root_dockerfile
    assert (ROOT / "aiops/ingest_watcher/__main__.py").is_file()
    assert "COPY aiops ./aiops" in api_dockerfile
    assert "COPY requirements.txt ./requirements.txt" in api_dockerfile
    assert "COPY package.json package-lock.json ./" in ui_dockerfile
    assert "npm ci" in ui_dockerfile
    assert "VITE_API_MODE=live" in ui_dockerfile
    assert "node_modules" in root_ignore and "deploy/timescaledb/local-secrets.env" in root_ignore
    assert "node_modules" in ui_ignore

    expected = ("aiops:dev", "aiops-dashboard-api:dev", "aiops-dashboard-ui:dev")
    for image in expected:
        assert f"-t {image}" in image_script
        assert f"kind load docker-image {image}" in image_script
        assert f"record_image_id {image}" in image_script
    assert "docker build -f aiops/dashboard/Dockerfile -t aiops-dashboard-api:dev ." in image_script
    assert "-f aiops/dashboard/ui/Dockerfile" in image_script
    assert "-t aiops-dashboard-ui:dev aiops/dashboard/ui" in image_script


def test_deployment_image_references_match_build_tags_and_required_resources():
    build_script = (ROOT / "cluster/platform-image.sh").read_text(encoding="utf-8")
    expected_images = {
        "aiops:dev", "aiops-dashboard-api:dev", "aiops-dashboard-ui:dev"
    }
    seen = set()
    for path in (ROOT / "deploy/platform/base").glob("*.yaml"):
        for doc in documents(path):
            spec = doc.get("spec", {})
            if doc.get("kind") == "CronJob":
                pod_spec = spec.get("jobTemplate", {}).get("spec", {}).get(
                    "template", {}
                ).get("spec", {})
            else:
                pod_spec = spec.get("template", {}).get("spec", {})
            seen.update(c.get("image") for c in pod_spec.get("containers", []))
    assert expected_images <= seen
    assert all(image in build_script for image in expected_images)
    assert "aiops:dev" in (ROOT / "deploy/timescaledb/resources.yaml").read_text(
        encoding="utf-8"
    ) or "aiops:dev" in (ROOT / "deploy/platform/base/database-bootstrap-cronjob.yaml").read_text(
        encoding="utf-8"
    )


def test_configmap_and_secret_references_have_bootstrap_sources():
    config = documents(ROOT / "deploy/platform/base/aiops-config.yaml")[0]
    assert config["metadata"]["name"] == "aiops-config"
    assert "TIMESCALE_DSN" not in config["data"]
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    assert "kube create secret generic timescaledb" in bootstrap
    assert 'CLUSTER="${CLUSTER:-aiops-m2-verify}"' in bootstrap
    assert 'KUBE_CONTEXT="kind-${CLUSTER}"' in bootstrap
    assert 'KUBECONFIG="${KUBECONFIG:-$HOME/.kube/aiops-m2-verify.kubeconfig}"' in bootstrap
    assert 'kubectl --context "$KUBE_CONTEXT" "$@"' in bootstrap
    assert 'export KUBECONFIG' in bootstrap
    assert 'helm --kube-context "$KUBE_CONTEXT"' in bootstrap


def test_isolated_cluster_has_a_dedicated_non_conflicting_kind_config():
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    image_script = (ROOT / "cluster/platform-image.sh").read_text(encoding="utf-8")
    config = documents(ROOT / "cluster/kind-m2-verify-config.yaml")
    assert "CLUSTER ?= aiops-m2-verify" in makefile
    assert "KUBECONFIG ?= $(HOME)/.kube/aiops-m2-verify.kubeconfig" in makefile
    assert "Refusing shared default kubeconfig" in bootstrap
    assert "kind-m2-verify-config.yaml" in bootstrap
    assert "${CLUSTER:-aiops-m2-verify}" in image_script
    assert "Refusing to load platform images" in image_script
    assert config[0]["name"] == "aiops-m2-verify"
    ports = {mapping["hostPort"] for mapping in config[0]["nodes"][0]["extraPortMappings"]}
    assert ports == {18080, 13300, 19090}

    for path in (ROOT / "deploy/platform/base").glob("*.yaml"):
        for doc in documents(path):
            pod_spec = doc.get("spec", {}).get("template", {}).get("spec", {})
            for container in pod_spec.get("containers", []):
                for source in container.get("envFrom", []):
                    if "configMapRef" in source:
                        assert source["configMapRef"]["name"] == "aiops-config"
                for env in container.get("env", []):
                    ref = env.get("valueFrom", {}).get("secretKeyRef")
                    if ref:
                        assert ref["name"] == "timescaledb"
                        assert ref["key"] in {
                            "POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"
                        }


def test_database_bootstrap_precedes_jobs_and_is_in_rendered_kustomize():
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    positions = [
        bootstrap.index("kube apply -k deploy/timescaledb"),
        bootstrap.index("rollout status statefulset/timescaledb"),
        bootstrap.index("kube -n aiops apply -f deploy/platform/base/database-bootstrap-cronjob.yaml"),
        bootstrap.index('create job "$bootstrap_job"'),
        bootstrap.index("kube apply -k deploy/platform/overlays/local"),
    ]
    assert positions == sorted(positions)

    for path, expected in (
        ("deploy/timescaledb", {"timescaledb", "aiops"}),
        ("deploy/platform/overlays/local", {
            "aiops-config", "database-bootstrap", "ingest", "dashboard",
            "aiops-detect", "aiops-rca", "aiops-explainability",
            "aiops-forecast", "aiops-predict", "aiops-scaler",
        }),
        ("deploy/monitoring", {"sock-shop"}),
    ):
        result = subprocess.run(
            ["kubectl", "kustomize", path], cwd=ROOT, check=True,
            capture_output=True, text=True,
        )
        names = {doc.get("metadata", {}).get("name")
                 for doc in yaml.safe_load_all(result.stdout) if doc}
        assert expected <= names


def test_migration_is_included_and_experiment_schema_is_not_modified_by_task():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    bootstrap = (ROOT / "aiops/db_bootstrap.py").read_text(encoding="utf-8")
    assert (ROOT / "migrations/001_inference_unique_constraint.sql").is_file()
    assert "COPY migrations ./migrations" in dockerfile
    assert "COPY experiment/schema.sql ./experiment/schema.sql" in dockerfile
    assert "INFERENCE_MIGRATION" in bootstrap and "EXPERIMENT_SCHEMA" in bootstrap


def test_base_images_are_digest_pinned_for_supported_registry_platforms():
    dockerfiles = (
        ROOT / "Dockerfile",
        ROOT / "aiops/dashboard/Dockerfile",
        ROOT / "aiops/dashboard/ui/Dockerfile",
    )
    content = "\n".join(path.read_text(encoding="utf-8") for path in dockerfiles)
    for reference in (
        "python:3.11.18-slim-bookworm@sha256:a83ba18aef0f865b1a4a611c2cf460fe446f2795673bbb9fe43be570439e3b39",
        "node:22.22.2-bookworm-slim@sha256:9f6d5975c7dca860947d3915877f85607946403fc55349f39b4bc3688448bb6e",
        "nginx:1.31.8-alpine3.24@sha256:fed7e14be83cbd2661a75cdc5b872d936cf155d46c327084d30b8df19ae88d72",
    ):
        assert reference in content


def test_sock_shop_images_are_pinned_to_verified_registry_digests():
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    for reference in (
        "carts=weaveworksdemos/carts@sha256:434d2f5a6e0e8beef1f253fe96f45b8437a703125fc003434c5282ecf8969a4f",
        "catalogue=weaveworksdemos/catalogue@sha256:0147a65b7116569439eefb1a6dbed455fe022464ef70e0c3cab75bc4a226b39b",
        "catalogue-db=weaveworksdemos/catalogue-db@sha256:7ba74ec9adf88f6625b8d85d3323d1ee5232b39877e1590021ea485cf9457251",
        "front-end=weaveworksdemos/front-end@sha256:26a2d9b6b291dee2dca32fca3f5bff6c2fa07bb5954359afcbc8001cc70eac71",
        "orders=weaveworksdemos/orders@sha256:b622e40e83433baf6374f15e076b53893f79958640fc6667dff597622eff03b9",
        "payment=weaveworksdemos/payment@sha256:5ab1c9877480a018d4dda10d6dfa382776e6bca9fc1c60bacbb80903fde8cfe0",
        "queue-master=weaveworksdemos/queue-master@sha256:6292d3095f4c7aeed8d863527f8ef6d7a75d3128f20fc61e57f398c100142712",
        "rabbitmq=rabbitmq@sha256:0297618bd60270f03665448b02b3b1110dfc51fae60a3c6804005169f0904dad",
        "shipping=weaveworksdemos/shipping@sha256:983305c948fded487f4a4acdeab5f898e89d577b4bc1ca3de7750076469ccad4",
        "user=weaveworksdemos/user@sha256:2ffccc332963c89e035fea52201012208bf62df43a55fe461ad6598a5c757ab7",
        "user-db=weaveworksdemos/user-db@sha256:695bc22c11396c7ae747118c56e619f3b3295d9d4cbec999d30230b3f399a389",
        "session-db=redis@sha256:3811787313eba226a2ef38658c6ccb91cd5e110edc89c37767de373120a0e5a0",
        "carts-db=mongo:4.4@sha256:4be76f674fc4b27859816811b8baa3c51830eb1dbf4ca81a51e26b79edd662ef",
        "orders-db=mongo:4.4@sha256:4be76f674fc4b27859816811b8baa3c51830eb1dbf4ca81a51e26b79edd662ef",
        "rabbitmq-exporter=kbudde/rabbitmq-exporter@sha256:12f27d6d84e6dbdd72c6bc2605e48af9910517394483c1dfa3230e49d3e32107",
    ):
        assert reference in bootstrap


def test_timescaledb_uses_the_verified_multiarch_index_digest():
    manifest = (ROOT / "deploy/timescaledb/resources.yaml").read_text(encoding="utf-8")
    assert (
        "timescale/timescaledb:2.17.2-pg16@sha256:"
        "4e459e217f00cbb09920c34d245501e63427e6767a495de57ce76823ff280f12"
    ) in manifest


def test_pinned_helm_values_cover_every_enabled_chart_image():
    monitoring = yaml.safe_load(
        (ROOT / "deploy/monitoring/kps-values.yaml").read_text(encoding="utf-8")
    )
    assert monitoring["grafana"]["testFramework"]["enabled"] is False
    assert monitoring["grafana"]["image"]["sha"] == (
        "540b8afb775bf34aefce417e4329039daa5d44b6f2fbda6881397b1b247ca7df"
    )
    assert monitoring["grafana"]["sidecar"]["image"]["sha"] == (
        "52d311dcedd587421a236c4d6c621f05614c40a51386e955e0699dca97ec0880"
    )
    assert monitoring["kube-state-metrics"]["image"]["sha"] == (
        "sha256:42cfe3723a5f058171c627537fb57a3ea0f26e4380fa18555a95cb1a1b4cfc5b"
    )
    assert monitoring["prometheus-node-exporter"]["image"]["digest"] == (
        "sha256:8c9bac11973b94b59be88d6e11fee4429aa743c8846cdc75d65b18db33f6a106"
    )
    assert monitoring["prometheusOperator"]["image"]["sha"] == (
        "c7edf0379b7271ef1705dce258d2bb73820e299cc95559369e9f6fc3321639ec"
    )
    assert monitoring["prometheusOperator"]["prometheusConfigReloader"]["image"]["sha"] == (
        "a1897c67478bc23434534e91ad3855280771196b1daf17144db9dbcb655bef71"
    )
    assert monitoring["prometheusOperator"]["admissionWebhooks"]["patch"]["image"]["sha"] == (
        "8009b04dc924da9921e863c33aafad3c1fc2fb1bc33d2f6ff77523babc21c9a1"
    )
    assert monitoring["prometheus"]["prometheusSpec"]["image"]["sha"] == (
        "9764044e09eb2c9e1abdb12d0f0188d4efb7384b0262d3c080f0fc59045c89ba"
    )

    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    for digest in (
        "b617afa786a654eb6ba3a947a40d9e20db2bae8f17ded71947d5744dceea2ae4",
        "87d5d2091bc134b857dba1e391b4bd3148a670e05243fe75b2e944cda166a92e",
        "7dfce19003e4f72e9cd48b453312c515b17262f18c08cdf0f67cfcaa1e2ac2fa",
    ):
        assert f"@sha256:{digest}" in bootstrap
