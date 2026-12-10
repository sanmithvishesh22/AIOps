"""CLI: ``python -m aiops.scaling [--selftest]``.

Offline gate: ``--selftest`` (mock k8s). Normal execution reports proposed
targets; ``--apply`` is required to patch deployments. ``--write`` only persists
the ``scaler/replicas_target`` rows. Cooldown state is process-local and does not
protect separate CLI runs.

M3.4: ``--use-lease`` turns on the Kubernetes Lease-backed cooldown store, so
the cooldown and the recovery marker survive the process. It is OFF by default
and is only meaningful with ``--apply``: without a Lease, two runs cannot
coordinate and a crash leaves no marker. The Lease RBAC it needs lives in
``deploy/platform/scaler-apply-rbac.yaml`` (opt-in, never applied by default).
"""
from __future__ import annotations

import argparse
import sys

from . import config


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aiops.scaler",
        description="D3-003: forecast-assisted hybrid scaler (live needs a cluster).",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="run the offline mock-k8s assert-based check (no cluster, no DB)",
    )
    parser.add_argument(
        "--services",
        default=",".join(config.SERVICES),
        help="comma-separated services to manage (default: %(default)s)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="write replicas_target Contract-A rows (needs TimescaleDB)",
    )
    parser.add_argument(
        "--from-db",
        action="store_true",
        help="read the ingestion window from TimescaleDB instead of Prometheus",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="explicitly apply proposed targets (cooldowns reset between runs)",
    )
    parser.add_argument(
        "--use-lease",
        action="store_true",
        help="M3.4: persist cooldown/recovery state in a Kubernetes Lease "
             "(needs Lease RBAC; only meaningful together with --apply)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        from .selftest import run_selftest

        run_selftest()
        return 0

    args = _parser().parse_args(argv)
    from .controller import ScalerController
    from .k8s import K8sReadOnlyScaleClient, K8sScaleClient

    if args.from_db:
        from ..core import config as common_config
        from ..forecasting.from_db import fetch_frame, latest_contiguous_frame

        frame, history = latest_contiguous_frame(
            fetch_frame(common_config.WINDOW_MIN), "rps"
        )
        for service, info in history.items():
            if info["status"] != "ready":
                print(
                    f"db history: {service} status={info['status']} "
                    f"selected={info['selected_rows']}",
                    file=sys.stderr,
                )
        if frame.empty:
            print(
                "no finite RPS history in the selected database window",
                file=sys.stderr,
            )
            return 2
    else:
        from ..ingestion import fetch

        frame = fetch()

    controller = ScalerController(
        K8sScaleClient() if args.apply else K8sReadOnlyScaleClient(),
        anchor_rps=config.CAPACITY_RPS,
        anchor_provenance="env:SCALER_CAPACITY_RPS" if config.CAPACITY_RPS else None,
        services=tuple(s.strip() for s in args.services.split(",") if s.strip()),
        use_lease=bool(args.use_lease),
    )
    run = controller.run(frame, apply=args.apply)
    for outcome in run.outcomes:
        line = (
            f"{outcome.service}: current={outcome.current} "
            f"target={outcome.target} reason={outcome.reason}"
        )
        print(line)
    for err in run.errors:
        print(f"error: {err}", file=sys.stderr)
    if config.CAPACITY_RPS is None:
        print(
            "note: ⚙️ per-replica capacity anchor absent (D3-000.5 pending) — "
            "fail-closed scored mode, no replica targets applied",
            file=sys.stderr,
        )
    note = (
        "scaler actions are mechanics-provisional until D3-000.7 freezes the "
        "anchors; this is not a validity claim"
    )
    print(f"note: {note}", file=sys.stderr)

    if args.write:
        count = controller.write_rows(run)
        print(f"wrote {count} replicas_target inference rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
