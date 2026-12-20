"""Cluster-context guard for the experiment lane (P0-1).

The live experiment path (runner, controller, characterization) mutates
Kubernetes state through kubectl. Before this guard existed it used whatever
context the ambient shell happened to point at. This module ports the same
discipline ``cluster/bootstrap.sh`` already enforces:

* a single, dedicated kubeconfig file (never a merged ``:``-separated path,
  never the shared ``~/.kube/config``);
* the current context must belong to a disposable verification cluster
  (default allowlist: ``kind-aiops-m2-verify``, ``kind-aiops-validation-m1``);
  the protected ``kind-aiops`` context is therefore refused.
* on success, ``KUBECONFIG`` is pinned to the validated file and every
  guarded kubectl/Python-client call targets the validated file+context
  explicitly (``--kubeconfig``/``--context``), eliminating ambient fallback
  and context-switch (TOCTOU) gaps.

Threat model is operator accident (wrong shell, stale export), matching the
bootstrap guards. Any refusal raises :class:`ClusterContextRefusal` before a
single mutating command runs (fail-closed).

The checker is injectable (``environ``/``run_command``) so offline tests can
prove every refusal without a cluster.
"""
from __future__ import annotations

import os
import subprocess

DEFAULT_DISPOSABLE_CLUSTERS = ("aiops-m2-verify", "aiops-validation-m1")
DEFAULT_KUBECONFIG_NAME = "aiops-m2-verify.kubeconfig"


class ClusterContextRefusal(RuntimeError):
    """The ambient Kubernetes context is not an authorized disposable testbed."""


def _default_run_command(argv, env):
    res = subprocess.run(argv, capture_output=True, text=True, env=env)
    return res.returncode, res.stdout


def resolve_kubeconfig(environ=None) -> str:
    """Resolve the one dedicated kubeconfig file path, refusing shared/merged."""
    environ = os.environ if environ is None else environ
    home = environ.get("HOME") or os.path.expanduser("~")
    raw = environ.get("KUBECONFIG") or os.path.join(home, ".kube", DEFAULT_KUBECONFIG_NAME)
    if ":" in raw:
        raise ClusterContextRefusal(
            "refusing merged KUBECONFIG paths; use one dedicated file "
            "(cluster guard, fail-closed)"
        )
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        path = os.path.join(os.getcwd(), path)
    default_config = os.path.join(home, ".kube", "config")
    same_as_default = path == default_config
    if not same_as_default and os.path.exists(path) and os.path.exists(default_config):
        same_as_default = os.path.samefile(path, default_config)
    if same_as_default:
        raise ClusterContextRefusal(
            "refusing the shared default kubeconfig (~/.kube/config); "
            "export KUBECONFIG to a dedicated disposable-cluster file"
        )
    return path


def allowed_contexts(environ=None) -> tuple[str, ...]:
    environ = os.environ if environ is None else environ
    names = (environ.get("DISPOSABLE_CLUSTERS") or "").split() or list(DEFAULT_DISPOSABLE_CLUSTERS)
    return tuple(f"kind-{name}" for name in names)


# Process-local record of the last successful validation: (kubeconfig, context).
# Set ONLY after every check passes; consumed by kubectl_flags()/kubectl_env()
# and by guarded callers constructing Python k8s clients.
_validated: tuple[str, str] | None = None


def clear_validated_context() -> None:
    """Forget any validated (kubeconfig, context) — for tests."""
    global _validated
    _validated = None


def validated_kubeconfig() -> str | None:
    return _validated[0] if _validated else None


def validated_context() -> str | None:
    return _validated[1] if _validated else None


def kubectl_flags() -> list[str]:
    """Explicit kubectl targeting flags for the validated cluster.

    Every guarded kubectl invocation must use these so the command targets
    the validated file/context even if the ambient KUBECONFIG is unset
    (kubectl would otherwise fall back to ~/.kube/config) or the file's
    current-context is switched after validation (TOCTOU). Empty before any
    successful validation — guarded entry points validate first.
    """
    if not _validated:
        return []
    kubeconfig, context = _validated
    return ["--kubeconfig", kubeconfig, "--context", context]


def kubectl_env(environ=None) -> dict:
    """Environment for guarded subprocesses: KUBECONFIG pinned to validated."""
    env = dict(os.environ if environ is None else environ)
    if _validated:
        env["KUBECONFIG"] = _validated[0]
    return env


def assert_disposable_cluster_context(environ=None, run_command=None) -> str:
    """Validate kubeconfig + current context; return the validated context.

    On success ONLY: pins ``KUBECONFIG`` in the target environ to the
    validated dedicated file (so child processes and the Python k8s client
    can never fall back to ambient ~/.kube/config) and records the validated
    (kubeconfig, context) pair for explicit per-command pinning.

    Raises ClusterContextRefusal on any problem (missing file, kubectl
    failure, non-disposable context). Performs no mutation itself.
    """
    global _validated
    environ = os.environ if environ is None else environ
    run_command = run_command or _default_run_command
    kubeconfig = resolve_kubeconfig(environ)
    if not os.path.exists(kubeconfig):
        raise ClusterContextRefusal(
            f"dedicated kubeconfig not found: {kubeconfig} — bootstrap the "
            "disposable cluster (make up) before running live experiments"
        )
    env = dict(environ)
    env["KUBECONFIG"] = kubeconfig
    rc, out = run_command(["kubectl", "config", "current-context"], env)
    context = (out or "").strip() if rc == 0 else ""
    if not context:
        raise ClusterContextRefusal(
            "could not determine the current kubectl context "
            f"(kubeconfig={kubeconfig}); refusing to run against an unknown cluster"
        )
    allowed = allowed_contexts(environ)
    if context not in allowed:
        raise ClusterContextRefusal(
            f"refusing to run against context {context!r}: only disposable "
            f"verification contexts {allowed} are authorized for the experiment "
            "lane (the protected kind-aiops cluster is never a target)"
        )
    _validated = (kubeconfig, context)
    environ["KUBECONFIG"] = kubeconfig
    return context


__all__ = [
    "ClusterContextRefusal",
    "DEFAULT_DISPOSABLE_CLUSTERS",
    "allowed_contexts",
    "assert_disposable_cluster_context",
    "clear_validated_context",
    "kubectl_env",
    "kubectl_flags",
    "resolve_kubeconfig",
    "validated_context",
    "validated_kubeconfig",
]
