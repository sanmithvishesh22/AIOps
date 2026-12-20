"""P0-1 regression tests for the experiment-lane cluster-context guard.

Every refusal must happen *before* any kubectl mutation: merged/shared
kubeconfigs, the protected kind-aiops context, unknown contexts, missing
files, and kubectl failures all fail closed. Disposable contexts pass.
"""
import pytest

from experiment.cluster_guard import (
    ClusterContextRefusal,
    assert_disposable_cluster_context,
    clear_validated_context,
    kubectl_env,
    kubectl_flags,
    validated_context,
    validated_kubeconfig,
)


def _env(home, kubeconfig=None):
    env = {"HOME": str(home)}
    if kubeconfig is not None:
        env["KUBECONFIG"] = str(kubeconfig)
    return env


def _runner(context, rc=0):
    calls = []

    def run(argv, env):
        calls.append((argv, env))
        return rc, context

    run.calls = calls
    return run


def _kubeconfig(home, name="dedicated.kubeconfig"):
    path = home / ".kube" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("apiVersion: v1\nkind: Config\n")
    return path


def test_disposable_contexts_pass(tmp_path):
    kc = _kubeconfig(tmp_path)
    for ctx in ("kind-aiops-m2-verify", "kind-aiops-validation-m1"):
        run = _runner(ctx)
        assert assert_disposable_cluster_context(_env(tmp_path, kc), run) == ctx
        argv, env = run.calls[0]
        assert argv == ["kubectl", "config", "current-context"]
        assert env["KUBECONFIG"] == str(kc)


def test_default_kubeconfig_path_is_the_dedicated_file(tmp_path):
    kc = _kubeconfig(tmp_path, "aiops-m2-verify.kubeconfig")
    # KUBECONFIG unset -> Makefile/bootstrap default dedicated file is used.
    assert assert_disposable_cluster_context(
        _env(tmp_path), _runner("kind-aiops-m2-verify")) == "kind-aiops-m2-verify"
    assert kc.exists()


@pytest.mark.parametrize("ctx", ["kind-aiops", "kind-production", "default", ""])
def test_non_disposable_contexts_refused(tmp_path, ctx):
    kc = _kubeconfig(tmp_path)
    with pytest.raises(ClusterContextRefusal):
        assert_disposable_cluster_context(_env(tmp_path, kc), _runner(ctx))


def test_merged_kubeconfig_refused(tmp_path):
    kc = _kubeconfig(tmp_path)
    with pytest.raises(ClusterContextRefusal, match="merged"):
        assert_disposable_cluster_context(
            _env(tmp_path, f"{kc}:{kc}"), _runner("kind-aiops-m2-verify"))


def test_shared_default_kubeconfig_refused(tmp_path):
    shared = _kubeconfig(tmp_path, "config")
    with pytest.raises(ClusterContextRefusal, match="shared default"):
        assert_disposable_cluster_context(
            _env(tmp_path, shared), _runner("kind-aiops-m2-verify"))


def test_missing_kubeconfig_refused(tmp_path):
    with pytest.raises(ClusterContextRefusal, match="not found"):
        assert_disposable_cluster_context(
            _env(tmp_path, tmp_path / ".kube" / "absent.kubeconfig"),
            _runner("kind-aiops-m2-verify"))


def test_kubectl_failure_refused(tmp_path):
    kc = _kubeconfig(tmp_path)
    with pytest.raises(ClusterContextRefusal, match="could not determine"):
        assert_disposable_cluster_context(
            _env(tmp_path, kc), _runner("kind-aiops-m2-verify", rc=1))


# --- P0 amendment: env pinning + explicit per-command targeting --------------

def test_unset_kubeconfig_pinned_to_dedicated_file(tmp_path, monkeypatch):
    """Fresh shell (KUBECONFIG unset): after validation the process env must
    point at the dedicated file, so no later kubectl/client can fall back
    to ambient ~/.kube/config."""
    clear_validated_context()
    kc = _kubeconfig(tmp_path, "aiops-m2-verify.kubeconfig")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KUBECONFIG", raising=False)
    ctx = assert_disposable_cluster_context(run_command=_runner("kind-aiops-m2-verify"))
    assert ctx == "kind-aiops-m2-verify"
    import os
    assert os.environ["KUBECONFIG"] == str(kc)
    assert validated_kubeconfig() == str(kc)
    assert validated_context() == "kind-aiops-m2-verify"
    assert kubectl_flags() == ["--kubeconfig", str(kc), "--context", "kind-aiops-m2-verify"]


def test_flags_empty_before_any_validation():
    clear_validated_context()
    assert kubectl_flags() == []
    assert validated_kubeconfig() is None
    assert validated_context() is None


def test_failed_validation_pins_nothing(tmp_path):
    clear_validated_context()
    kc = _kubeconfig(tmp_path)
    env = _env(tmp_path, kc)
    with pytest.raises(ClusterContextRefusal):
        assert_disposable_cluster_context(env, _runner("kind-aiops"))
    assert env["KUBECONFIG"] == str(kc)  # caller's explicit value untouched
    assert kubectl_flags() == []


def test_custom_environ_dict_is_pinned(tmp_path):
    clear_validated_context()
    kc = _kubeconfig(tmp_path, "aiops-m2-verify.kubeconfig")  # the default-name file
    env = _env(tmp_path)  # KUBECONFIG unset in the mapping
    assert_disposable_cluster_context(env, _runner("kind-aiops-validation-m1"))
    assert env["KUBECONFIG"] == str(kc)


def test_kubectl_env_carries_validated_file(tmp_path, monkeypatch):
    clear_validated_context()
    kc = _kubeconfig(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KUBECONFIG", str(kc))
    assert_disposable_cluster_context(run_command=_runner("kind-aiops-m2-verify"))
    monkeypatch.delenv("KUBECONFIG", raising=False)
    assert kubectl_env()["KUBECONFIG"] == str(kc)


def test_scaling_client_uses_explicit_kubeconfig_and_context(tmp_path, monkeypatch):
    """The Python k8s client must receive the validated file/context
    explicitly (load_kube_config kwargs), never ambient resolution."""
    import sys, types

    captured = {}

    def _boom():
        raise RuntimeError("no in-cluster config")

    fake_cfg = types.ModuleType("kubeconfig")
    fake_cfg.load_incluster_config = _boom

    def _load(config_file=None, context=None, **kw):
        captured["config_file"] = config_file
        captured["context"] = context

    fake_cfg.load_kube_config = _load
    fake_client = types.ModuleType("client")
    fake_client.AppsV1Api = object
    fake_pkg = types.ModuleType("kubernetes")
    fake_pkg.config = fake_cfg
    fake_pkg.client = fake_client
    monkeypatch.setitem(sys.modules, "kubernetes", fake_pkg)
    monkeypatch.setitem(sys.modules, "kubernetes.config", fake_cfg)
    monkeypatch.setitem(sys.modules, "kubernetes.client", fake_client)

    from aiops.scaling.k8s import K8sScaleClient

    kc = _kubeconfig(tmp_path)
    c = K8sScaleClient(namespace="sock-shop", kubeconfig_file=str(kc),
                       kube_context="kind-aiops-m2-verify")
    c._api()
    assert captured == {"config_file": str(kc), "context": "kind-aiops-m2-verify"}


def test_all_guarded_kubectl_sites_use_explicit_flags():
    """Every kubectl argv in the guarded files must carry kubectl_flags();
    a single bare site would re-open the ambient-fallback gap."""
    from pathlib import Path

    root = Path(__file__).parent.parent
    for rel in ("experiment/runner/live.py", "experiment/controller.py",
                "experiment/characterization.py"):
        src = (root / rel).read_text()
        total = src.count('["kubectl",')
        pinned = src.count('["kubectl", *kubectl_flags(),')
        assert total == pinned, f"{rel}: {total - pinned} unpinned kubectl site(s)"
