"""Database-backed feature-deviation explanations for persisted incidents."""
from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from statistics import median

from ..core import store
from .attribution import FEATURES, build_attribution

BASELINE_SECONDS = 24 * 60 * 60
MIN_BASELINE_SAMPLES = 20


def _index_numeric_rows(rows, module, kind, valid_value):
    values, errors = {}, {}
    unkeyed_errors = 0
    for row in rows:
        try:
            ts = float(row["ts"])
            service = row["service"]
            if not service or not math.isfinite(ts):
                raise ValueError
            key = (ts, str(service))
        except (KeyError, TypeError, ValueError):
            unkeyed_errors += 1
            continue

        if row.get("module") != module or row.get("kind") != kind:
            errors[key] = f"invalid_{module}_{kind}_record"
            values.pop(key, None)
            continue
        if key in values or key in errors:
            errors[key] = f"duplicate_{module}_{kind}_record"
            values.pop(key, None)
            continue
        try:
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            errors[key] = f"invalid_{module}_{kind}_value"
            continue
        if not math.isfinite(value) or not valid_value(value):
            errors[key] = f"invalid_{module}_{kind}_value"
            continue
        values[key] = value
    return values, errors, unkeyed_errors


def _index_rca_rows(rows):
    by_key, errors, incident_ids, invalid_timestamps = {}, {}, defaultdict(set), set()
    unkeyed_errors = 0
    for row in rows:
        try:
            ts = float(row["ts"])
            service = row["service"]
            if not service or not math.isfinite(ts):
                raise ValueError
            key = (ts, str(service))
        except (KeyError, TypeError, ValueError):
            unkeyed_errors += 1
            continue

        meta = row.get("meta")
        incident_id = meta.get("incident_id") if isinstance(meta, dict) else None
        try:
            rank = float(row["value"])
        except (KeyError, TypeError, ValueError):
            rank = float("nan")
        if (row.get("module") != "rca" or row.get("kind") != "culprit_rank"
                or not isinstance(incident_id, str) or not incident_id
                or not math.isfinite(rank) or rank < 1 or not rank.is_integer()):
            errors[key] = "invalid_rca_record"
            by_key.pop(key, None)
            invalid_timestamps.add(ts)
            continue
        if key in by_key or key in errors:
            errors[key] = "duplicate_rca_record"
            by_key.pop(key, None)
            invalid_timestamps.add(ts)
            continue
        by_key[key] = (int(rank), incident_id)
        incident_ids[ts].add(incident_id)
    inconsistent_ts = {ts for ts, ids in incident_ids.items() if len(ids) != 1}
    return by_key, errors, inconsistent_ts | invalid_timestamps, unkeyed_errors


def _index_feature_rows(rows):
    values = defaultdict(dict)
    errors = {}
    unkeyed_errors = 0
    feature_set = set(FEATURES)
    for row in rows:
        kind = row.get("kind")
        if kind not in feature_set:
            continue
        try:
            ts = float(row["ts"])
            service = row["service"]
            if not service or not math.isfinite(ts):
                raise ValueError
            key = (ts, str(service))
        except (KeyError, TypeError, ValueError):
            unkeyed_errors += 1
            continue
        if row.get("module") != "ingest":
            errors[key] = "invalid_feature_record"
            continue
        if key in errors:
            continue
        if kind in values[key]:
            errors[key] = "duplicate_feature_record"
            values.pop(key, None)
            continue
        try:
            value = float(row["value"])
        except (KeyError, TypeError, ValueError):
            errors[key] = "invalid_feature_value"
            values.pop(key, None)
            continue
        if not math.isfinite(value):
            errors[key] = "invalid_feature_value"
            values.pop(key, None)
            continue
        values[key][kind] = value
    return values, errors, unkeyed_errors


def _feature_vector(key, feature_values, feature_errors):
    if key in feature_errors:
        return None, feature_errors[key]
    found = feature_values.get(key, {})
    for feature in FEATURES:
        if feature not in found:
            return None, f"missing_feature_{feature}"
    return {feature: found[feature] for feature in FEATURES}, None


def _baseline_for_service(service, source_ts, feature_values, feature_errors,
                          score_values, score_errors, flag_values, flag_errors,
                          flagged_timestamps):
    lower = source_ts - BASELINE_SECONDS
    observations = []
    uncertain_timestamps = {ts for ts, _ in flag_errors}
    for key, features in feature_values.items():
        ts, row_service = key
        if row_service != service or not lower <= ts < source_ts:
            continue
        if ts in flagged_timestamps or ts in uncertain_timestamps or key in feature_errors:
            continue
        if key in score_errors or key in flag_errors:
            continue
        if key not in score_values or flag_values.get(key) != 0.0:
            continue
        if any(feature not in features for feature in FEATURES):
            continue
        observations.append((ts, features))

    # The index is keyed by timestamp/service, so each accepted observation is distinct.
    if len(observations) < MIN_BASELINE_SAMPLES:
        return None, len(observations)
    baseline = {
        feature: median(row[feature] for _, row in observations)
        for feature in FEATURES
    }
    return baseline, len(observations)


def run_from_db(window_min=60, now=None):
    """Explain flagged detection rows matched to persisted RCA and ingest data.

    Source detections come from the trailing ``window_min``. Each baseline is
    computed independently over [source_ts - 24h, source_ts), with the lower
    boundary inclusive and upper boundary exclusive.
    """
    if not isinstance(window_min, int) or not 1 <= window_min <= 1440:
        raise ValueError("window_min must be an integer from 1 to 1440")
    end = time.time() if now is None else float(now)
    source_since = end - window_min * 60

    score_rows = store.recent("detect", "anomaly_score", since=source_since)
    flag_rows = store.recent("detect", "anomaly_flag", since=source_since)
    source_scores, source_score_errors, unkeyed_scores = _index_numeric_rows(
        score_rows, "detect", "anomaly_score", lambda value: 0.0 <= value <= 1.0
    )
    source_flags, source_flag_errors, unkeyed_flags = _index_numeric_rows(
        flag_rows, "detect", "anomaly_flag", lambda value: value in (0.0, 1.0)
    )

    source_keys = set(source_scores) | set(source_score_errors) | set(source_flags) | set(source_flag_errors)
    source_keys = {key for key in source_keys if source_since <= key[0] <= end}
    omissions = Counter()
    if unkeyed_scores:
        omissions["invalid_detection_score_record"] += unkeyed_scores
    if unkeyed_flags:
        omissions["invalid_detection_flag_record"] += unkeyed_flags

    flagged_keys = [key for key in source_keys
                    if source_flags.get(key) == 1.0 or key in source_flag_errors]
    if not flagged_keys:
        for key in source_keys:
            if key in source_flag_errors:
                omissions["invalid_detection_flag"] += 1
            elif key not in source_flags and (key in source_scores or key in source_score_errors):
                omissions["missing_detection_flag"] += 1
        return {
            "source_since": source_since, "source_until": end,
            "score_records": len(score_rows), "flag_records": len(flag_rows),
            "rca_records": 0, "feature_records": 0,
            "baseline_score_records": 0, "baseline_flag_records": 0,
            "flagged_pairs": 0, "output_rows": 0,
            "inserted_rows": 0, "omitted": dict(omissions),
        }

    rca_rows = store.recent("rca", "culprit_rank", since=source_since)
    rca_by_key, rca_errors, inconsistent_ts, unkeyed_rca = _index_rca_rows(rca_rows)
    if unkeyed_rca:
        omissions["invalid_rca_record"] += unkeyed_rca

    earliest_flagged_ts = min(ts for ts, _ in flagged_keys)
    baseline_since = earliest_flagged_ts - BASELINE_SECONDS
    # Query complete 24h source history once; per-event upper bounds are applied below.
    historical_scores_raw = store.recent("detect", "anomaly_score", since=baseline_since)
    historical_flags_raw = store.recent("detect", "anomaly_flag", since=baseline_since)
    historical_scores, historical_score_errors, _ = _index_numeric_rows(
        historical_scores_raw, "detect", "anomaly_score", lambda value: 0.0 <= value <= 1.0
    )
    historical_flags, historical_flag_errors, _ = _index_numeric_rows(
        historical_flags_raw, "detect", "anomaly_flag", lambda value: value in (0.0, 1.0)
    )
    feature_rows = []
    for feature in FEATURES:
        feature_rows.extend(store.recent("ingest", feature, since=baseline_since))
    feature_values, feature_errors, unkeyed_features = _index_feature_rows(feature_rows)
    if unkeyed_features:
        omissions["invalid_feature_record"] += unkeyed_features

    flagged_timestamps = {ts for (ts, _), value in historical_flags.items() if value == 1.0}
    flagged_timestamps.update(ts for ts, _ in historical_flag_errors)

    output_rows = []
    baseline_counts = []
    flagged_count = 0
    for key in sorted(source_keys):
        ts, service = key
        flag_error = source_flag_errors.get(key)
        if flag_error:
            omissions["invalid_detection_flag"] += 1
            continue
        if key not in source_flags:
            if key in source_scores or key in source_score_errors:
                omissions["missing_detection_flag"] += 1
            continue
        if source_flags[key] != 1.0:
            continue
        flagged_count += 1
        if key in source_score_errors:
            omissions["invalid_detection_score"] += 1
            continue
        if key not in source_scores:
            omissions["missing_detection_score"] += 1
            continue
        if ts in inconsistent_ts:
            omissions["inconsistent_incident_id"] += 1
            continue
        if key in rca_errors:
            omissions[rca_errors[key]] += 1
            continue
        if key not in rca_by_key:
            omissions["missing_rca_record"] += 1
            continue
        rca_rank, incident_id = rca_by_key[key]
        vector, feature_error = _feature_vector(key, feature_values, feature_errors)
        if feature_error:
            omissions[feature_error] += 1
            continue
        baseline, baseline_count = _baseline_for_service(
            service, ts, feature_values, feature_errors,
            historical_scores, historical_score_errors,
            historical_flags, historical_flag_errors, flagged_timestamps,
        )
        baseline_counts.append(baseline_count)
        if baseline is None:
            omissions["insufficient_baseline_history"] += 1
            continue
        row = build_attribution(
            service=service,
            feature_values=vector,
            baseline_values=baseline,
            incident_id=incident_id,
            ts=ts,
        )
        row["meta"]["target_module"] = "detect"
        # The attribution is a feature-deviation heuristic; it is not SHAP.
        output_rows.append(row)

    inserted = store.write_idempotent(output_rows) if output_rows else 0
    return {
        "source_since": source_since,
        "source_until": end,
        "baseline_since": baseline_since,
        "score_records": len(score_rows),
        "flag_records": len(flag_rows),
        "rca_records": len(rca_rows),
        "feature_records": len(feature_rows),
        "baseline_score_records": len(historical_scores_raw),
        "baseline_flag_records": len(historical_flags_raw),
        "flagged_pairs": flagged_count,
        "output_rows": len(output_rows),
        "inserted_rows": inserted,
        "baseline_samples_min": min(baseline_counts) if baseline_counts else 0,
        "omitted": dict(sorted(omissions.items())),
    }
