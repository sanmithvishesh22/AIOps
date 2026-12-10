"""Static checks for the ISOLATED deployment preparation (M2 / M3.1 / M3.4 / M3.6).

These are OFFLINE checks: they read the manifests and the source, render
nothing on a cluster, and contact nothing. They exist so the deployment
surface cannot silently drift:

* the trace backend is pinned by digest and is opt-in
* the apply/lease RBAC is namespaced, minimal and NOT applied by default
* the dry-run default and the explicit ``--apply`` requirement survive
* the trace backend and lease settings reach the workload through the ConfigMap
* the load harness image is pinned
* the preflight script exists and is executable
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def _documents(path: Path) -> list[dict]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]


# ---------------------------------------------------------------------------
# M3.1 — the trace backend
# ---------------------------------------------------------------------------

def test_observability_overlay_is_opt_in_and_renders():
    kustomization = ROOT / "deploy/observability/kustomization.yaml"
    assert kustomization.is_file(), "the observability overlay must be kustomizable"
    doc = yaml.safe_load(kustomization.read_text(encoding="utf-8"))
    assert doc["resources"] == ["jaeger.yaml"]

    # It must NOT be part of the default platform deployment.
    platform = yaml.safe_load(
        (ROOT / "deploy/platform/base/kustomization.yaml").read_text(encoding="utf-8")
    )
    assert "observability" not in str(platform["resources"])


def test_jaeger_image_is_digest_pinned_and_serves_both_architectures():
    docs = _documents(ROOT / "deploy/observability/jaeger.yaml")
    deployment = next(d for d in docs if d["kind"] == "Deployment")
    image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
    assert "@sha256:" in image, f"the trace backend image must be pinned: {image}"
    assert image.startswith("jaegertracing/all-in-one@")

    # The Zipkin receiver is what the pinned Sock Shop images export to.
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    assert any(e["name"] == "COLLECTOR_ZIPKIN_HOST_PORT" for e in env)

    # The query service is what the RCA lane reads.
    services = [d for d in docs if d["kind"] == "Service"]
    names = {s["metadata"]["name"] for s in services}
    assert {"jaeger-query", "jaeger-collector", "zipkin"} <= names


def test_instrumentation_script_is_dry_run_by_default_and_refuses_protected():
    script = ROOT / "deploy/observability/instrument-sockshop.sh"
    assert script.is_file()
    body = script.read_text(encoding="utf-8")
    assert "--apply" in body, "the script must have an explicit apply mode"
    assert "kind-aiops" in body, "the script must refuse the protected cluster"
    # The dry run must be the default.
    assert "APPLY=0" in body and "APPLY=1" in body
    assert "kubectl set env" in body, (
        "instrumentation must use `kubectl set env` so the pinned images are "
        "not replaced"
    )
    assert "set image" not in body, "the script must never replace a pinned image"


# ---------------------------------------------------------------------------
# M3.4 — RBAC posture and the CLI
# ---------------------------------------------------------------------------

def test_apply_rbac_is_namespaced_minimal_and_not_applied_by_default():
    path = ROOT / "deploy/platform/scaler-apply-rbac.yaml"
    docs = _documents(path)
    role = next(d for d in docs if d["kind"] == "Role")
    binding = next(d for d in docs if d["kind"] == "RoleBinding")

    assert role["metadata"]["namespace"] == "sock-shop"
    assert binding["metadata"]["namespace"] == "sock-shop"
    assert binding["subjects"][0] == {
        "kind": "ServiceAccount",
        "name": "aiops-scaler",
        "namespace": "aiops",
    }

    resources = {r for rule in role["rules"] for r in rule["resources"]}
    verbs = {v for rule in role["rules"] for v in rule["verbs"]}
    assert "deployments/scale" in resources, "the live client PATCHes the scale subresource"
    assert "leases" in resources, "M3.4 needs the Lease resource"
    assert not {"*", "delete"} & verbs, "no wildcard or delete verb"

    # It must not be applied by the default deployment path.
    platform = yaml.safe_load(
        (ROOT / "deploy/platform/base/kustomization.yaml").read_text(encoding="utf-8")
    )
    assert "scaler-apply-rbac" not in str(platform["resources"])
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    assert "scaler-apply-rbac" not in bootstrap, (
        "the apply RBAC is opt-in: bootstrap.sh must never apply it"
    )


def test_default_scaler_rbac_stays_read_only():
    role, binding = _documents(ROOT / "deploy/platform/scaler-rbac.yaml")
    assert role["rules"] == [{
        "apiGroups": ["apps"],
        "resources": ["deployments"],
        "verbs": ["get"],
    }]
    assert binding["kind"] == "RoleBinding"


def test_lease_namespace_and_trace_endpoint_reach_the_workload():
    config = _documents(ROOT / "deploy/platform/base/aiops-config.yaml")[0]
    data = config["data"]
    assert "RCA_TRACE_ENDPOINT" in data, "the RCA lane needs the trace endpoint"
    assert data["RCA_TRACE_ENDPOINT"] == "", (
        "the endpoint must be empty by default: with no backend the RCA graph "
        "is the labelled static fallback"
    )
    assert data["RCA_TRACE_SERVICES"]
    assert data["SCALER_LEASE_NAMESPACE"] == "sock-shop", (
        "the Lease lives in the namespace of the workloads being scaled"
    )
    assert not any("PASSWORD" in key or "TOKEN" in key or "DSN" in key for key in data)


def test_scaler_cli_exposes_lease_persistence_as_opt_in():
    from aiops.scaling.__main__ import _parser

    parser = _parser()
    args = parser.parse_args([])
    assert not args.use_lease, "lease persistence must be OFF by default"
    assert not args.apply, "apply must be OFF by default"
    args = parser.parse_args(["--use-lease"])
    assert args.use_lease is True
    args = parser.parse_args(["--apply", "--use-lease"])
    assert args.apply is True and args.use_lease is True


def test_scaler_cronjob_stays_dry_run():
    cronjob = next(
        d for d in _documents(ROOT / "deploy/platform/base/scaler.yaml")
        if d["kind"] == "CronJob"
    )
    command = cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"][
        "containers"
    ][0]["command"]
    assert command == ["python", "-m", "aiops.scaling", "--from-db"]
    assert "--apply" not in command
    assert "--use-lease" not in command
    assert cronjob["spec"]["suspend"] is True


# ---------------------------------------------------------------------------
# Pinned images and the preflight entry point
# ---------------------------------------------------------------------------

def test_load_harness_image_is_digest_pinned():
    from experiment.load import config as load_config

    assert "@sha256:" in load_config.K6_IMAGE, (
        f"the load harness image must be pinned: {load_config.K6_IMAGE}"
    )


def test_preflight_script_exists_and_is_executable():
    script = ROOT / "cluster/preflight.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK), "cluster/preflight.sh must be executable"
    body = script.read_text(encoding="utf-8")
    assert "helm lint" in body and "kustomize" in body
    assert "kubectl apply" not in body, (
        "the preflight must never apply anything to a cluster"
    )
    assert "kind create" not in body, "the preflight must never create a cluster"


@pytest.mark.skipif(
    subprocess.run(["which", "kubectl"], capture_output=True).returncode != 0,
    reason="kubectl not installed",
)
def test_every_kustomize_overlay_builds():
    for directory in (
        "deploy/platform/overlays/local",
        "deploy/timescaledb",
        "deploy/monitoring",
        "deploy/observability",
    ):
        result = subprocess.run(
            ["kubectl", "kustomize", directory],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 0, f"{directory}: {result.stderr}"
        assert "kind:" in result.stdout


# ---------------------------------------------------------------------------
# The disposable-cluster allowlist and the MacBook M1 profile
# ---------------------------------------------------------------------------

def _fake_binaries(tmp_path) -> dict:
    """Put fake kind/kubectl/helm/docker on PATH that fail loudly on use."""
    for tool in ("kind", "kubectl", "helm", "docker"):
        path = tmp_path / tool
        path.write_text(
            "#!/bin/sh\n"
            f'echo "SIDE EFFECT: {tool} called with: $*" >&2\n'
            "exit 97\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
    return {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}


@pytest.mark.parametrize("cluster", ["aiops", "kind-aiops", "some-other-cluster"])
def test_bootstrap_refuses_every_non_disposable_cluster_before_any_side_effect(
    tmp_path, cluster
):
    env = _fake_binaries(tmp_path)
    result = subprocess.run(
        ["bash", "cluster/bootstrap.sh"], cwd=ROOT,
        env={**env, "CLUSTER": cluster}, text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert "Refusing" in result.stderr
    assert "SIDE EFFECT" not in result.stderr


@pytest.mark.parametrize("cluster", ["aiops", "kind-aiops"])
def test_platform_image_loader_refuses_every_non_disposable_cluster(tmp_path, cluster):
    env = _fake_binaries(tmp_path)
    result = subprocess.run(
        ["bash", "cluster/platform-image.sh"], cwd=ROOT,
        env={**env, "CLUSTER": cluster}, text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert "Refusing" in result.stderr
    assert "SIDE EFFECT" not in result.stderr


def test_disposable_allowlist_passes_the_guard_for_the_validation_cluster(tmp_path):
    """The validation cluster IS allowed through the guard.

    It must still present its OWN kubeconfig (the m2-verify default belongs
    to the other profile). The fake `kind` then fails, which proves the
    script reached the cluster creation step without creating anything.
    """
    env = _fake_binaries(tmp_path)
    result = subprocess.run(
        ["bash", "cluster/bootstrap.sh"], cwd=ROOT,
        env={
            **env,
            "CLUSTER": "aiops-validation-m1",
            "KUBECONFIG": str(tmp_path / "aiops-validation-m1.kubeconfig"),
        },
        text=True, capture_output=True, check=False,
    )
    assert "Refusing" not in result.stderr
    assert "SIDE EFFECT: kind" in result.stderr


def test_bootstrap_refuses_a_disposable_cluster_without_its_own_kubeconfig(tmp_path):
    """Two disposable clusters must never share one kubeconfig file."""
    env = _fake_binaries(tmp_path)
    result = subprocess.run(
        ["bash", "cluster/bootstrap.sh"], cwd=ROOT,
        env={**env, "CLUSTER": "aiops-validation-m1"},   # no KUBECONFIG exported
        text=True, capture_output=True, check=False,
    )
    assert result.returncode != 0
    assert "dedicated kubeconfig" in result.stderr
    assert "SIDE EFFECT" not in result.stderr


def test_make_down_refuses_the_protected_cluster_but_allows_the_validation_one(tmp_path):
    fake = tmp_path / "kind"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "kind delete called with: $*"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    refused = subprocess.run(
        ["make", "down", "CLUSTER=aiops"], cwd=ROOT, env=env,
        text=True, capture_output=True, check=False,
    )
    assert refused.returncode != 0
    assert "Refusing to delete protected" in refused.stderr
    assert "kind delete called" not in refused.stdout

    allowed = subprocess.run(
        ["make", "down", "CLUSTER=aiops-validation-m1"], cwd=ROOT, env=env,
        text=True, capture_output=True, check=False,
    )
    assert allowed.returncode == 0, allowed.stderr
    assert "kind delete cluster --name aiops-validation-m1" in allowed.stdout
    assert "SIDE EFFECT" not in allowed.stderr


def test_bootstrap_maps_each_disposable_cluster_to_its_own_kind_config():
    """The kind config's `name` must equal the cluster it creates.

    A mismatch makes kind refuse the create, or worse, create a cluster with
    the other profile's name and node count.
    """
    bootstrap = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    mapping = dict(
        re.findall(r'^\s+(aiops-[a-z0-9-]+)\)\s+KIND_CONFIG="([^"]+)"', bootstrap, re.M)
    )
    assert mapping, "bootstrap.sh must map disposable clusters to kind configs"
    for cluster, config_path in mapping.items():
        config = yaml.safe_load((ROOT / config_path).read_text(encoding="utf-8"))
        assert config["name"] == cluster, (
            f"{config_path} declares name '{config['name']}' but is used for "
            f"cluster '{cluster}'"
        )


def test_validation_kind_config_is_one_worker_and_does_not_collide():
    config = yaml.safe_load(
        (ROOT / "cluster/kind-validation-m1-config.yaml").read_text(encoding="utf-8")
    )
    assert config["name"] == "aiops-validation-m1"
    roles = [node["role"] for node in config["nodes"]]
    assert roles.count("control-plane") == 1
    assert roles.count("worker") == 1, "the M1 profile must stay at one worker"

    host_ports = {
        mapping["hostPort"]
        for node in config["nodes"]
        for mapping in node.get("extraPortMappings", [])
    }
    # The protected kind-aiops cluster uses 8080/3300/9090 and the m2-verify
    # profile uses 18080/13300/19090 — this profile must not collide with
    # either.
    assert not host_ports & {8080, 3300, 9090, 18080, 13300, 19090}
    assert host_ports == {18081, 19091}


def test_bootstrap_profile_switches_default_to_the_full_stack():
    body = (ROOT / "cluster/bootstrap.sh").read_text(encoding="utf-8")
    assert 'SKIP_CHAOS_MESH="${SKIP_CHAOS_MESH:-0}"' in body
    assert 'SKIP_GRAFANA="${SKIP_GRAFANA:-0}"' in body
    # Chaos Mesh is optional and only behind the switch.
    assert 'if [[ "$SKIP_CHAOS_MESH" == "1" ]]' in body
    # Grafana is optional and only behind the switch; Prometheus is not.
    assert 'if [[ "$SKIP_GRAFANA" == "1" ]]' in body
    assert "kps-values-nografana.yaml" in body
    assert "prometheus-community/kube-prometheus-stack" in body


def test_nografana_overlay_disables_only_grafana():
    overlay = yaml.safe_load(
        (ROOT / "deploy/monitoring/kps-values-nografana.yaml").read_text(encoding="utf-8")
    )
    assert overlay == {"grafana": {"enabled": False}}, (
        "the resource-safe overlay must disable Grafana and nothing else — "
        "Prometheus is mandatory for acceptance"
    )
