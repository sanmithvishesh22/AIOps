"""Entry point: ``python -m aiops.explainability [--selftest|--from-db]``.

The selftest is offline. ``--from-db`` reads persisted detect, ingest and RCA rows.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        from .attribution import _selftest as attribution_selftest
        from .summary import _selftest as summary_selftest

        attribution_selftest()
        summary_selftest()
        print("explainability selftest OK")
        return 0
    if "--from-db" in argv:
        parser = argparse.ArgumentParser(description="Explain persisted detection and RCA records")
        parser.add_argument("--from-db", action="store_true", required=True)
        parser.add_argument("--window-min", type=int, default=60,
                            help="source detection lookback (1-1440 minutes; default 60)")
        args = parser.parse_args(argv)
        from .from_db import run_from_db

        try:
            result = run_from_db(args.window_min)
        except Exception as exc:
            print(f"Explainability database run failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return 1
        start = datetime.fromtimestamp(result["source_since"], timezone.utc).isoformat()
        end = datetime.fromtimestamp(result["source_until"], timezone.utc).isoformat()
        print(
            f"Explain input: scores={result['score_records']} flags={result['flag_records']} "
            f"RCA={result['rca_records']} features={result['feature_records']} "
            f"flagged_pairs={result['flagged_pairs']} "
            f"window={start}..{end}"
        )
        print(
            f"Explain output: rows={result['output_rows']} "
            f"inserted={result['inserted_rows']} (feature_deviation; not SHAP or causal proof)"
        )
        for reason, count in result["omitted"].items():
            print(f"Omitted {reason}: {count}")
        if result.get("baseline_since") is not None:
            baseline_start = datetime.fromtimestamp(result["baseline_since"], timezone.utc).isoformat()
            print(
                f"Baseline: median per service; prior 24h; min_samples=20; "
                f"earliest_start={baseline_start}; "
                f"detection_pairs={result['baseline_score_records']}/"
                f"{result['baseline_flag_records']}; "
                f"observed_min={result['baseline_samples_min']}"
            )
        return 0
    print(__doc__)
    print("usage: python -m aiops.explainability --selftest | --from-db [--window-min N]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
