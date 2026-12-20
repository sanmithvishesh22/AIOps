"""D3-006.1 — namespace hard guard: the first line of every fault path.

Chaos against the wrong namespace would poison the platform itself, so the
guard resolves the target namespace and REFUSES unless it is exactly the
ratified workload namespace ``sock-shop`` (Contract G; §9 Decision 5 "scoped
hard to ``SOCK_NS`` only … must refuse to run"). The authorized value is the
ratified literal, NOT the env-overridable ``SOCK_NS`` setting: comparing
against the configured value itself would authorize whatever the environment
happens to say (probe-verified bypass: ``SOCK_NS=kube-system`` built faults
for ``kube-system``). Empty/unset namespaces are refused too (fail-closed).

The guard runs BEFORE any schedule/chaos object is built.
"""
from __future__ import annotations

from aiops.core import config as common

# The one namespace §9 Decision 5 ratifies for fault injection. Deliberately
# NOT env-driven: an env override must never widen the blast radius.
RATIFIED_NAMESPACE = "sock-shop"


class NamespaceRefusal(Exception):
    """The requested fault target is out of scope — refuse loudly (PS-3)."""


def resolve_namespace(namespace: str | None = None) -> str:
    """Resolve the target namespace; empty/unset → refuse."""
    candidate = common.SOCK_NS if namespace is None else namespace
    if candidate is None or not str(candidate).strip():
        raise NamespaceRefusal(
            "namespace guard: no target namespace resolved (empty/unset) — "
            "refusing to touch the cluster (fail-closed, PS-3)"
        )
    return str(candidate).strip()


def assert_target_namespace(namespace: str | None = None) -> str:
    """HARD scope check: the target must be exactly the ratified namespace.

    With no argument the candidate is the configured ``SOCK_NS`` — which is
    then still checked against the literal, so an env override cannot widen
    scope. (This is the check ``build_fault`` runs before building.)
    """
    resolved = resolve_namespace(namespace)
    if resolved != RATIFIED_NAMESPACE:
        raise NamespaceRefusal(
            f"namespace guard: target namespace {resolved!r} != ratified "
            f"{RATIFIED_NAMESPACE!r} — refuse (rationale: §9 Decision 5 hard "
            "scoping; the env SOCK_NS value does not widen this scope)"
        )
    return resolved


__all__ = [
    "NamespaceRefusal",
    "RATIFIED_NAMESPACE",
    "resolve_namespace",
    "assert_target_namespace",
]
