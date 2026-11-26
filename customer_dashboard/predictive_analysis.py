from bisect import bisect_left
from datetime import time
import math
import re

import pandas as pd


CLASSIFIER_MINIMUM_SAMPLES = 10
REGRESSOR_MINIMUM_SAMPLES = 5
FORECAST_HORIZON_DAYS = 30
HIGH_RISK_THRESHOLD = 0.7

REGRESSION_TARGETS = {
    "next_tbf_days": {
        "label": "Expected time to next failure",
        "unit": "days",
    },
    "predicted_mttr_hrs": {
        "label": "Expected repair downtime",
        "unit": "hours",
    },
}


def _text_identifier(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _event_datetime(value, fallback_date=None):
    if value is None or pd.isna(value):
        return None
    time_string = isinstance(value, str) and re.fullmatch(
        r"\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?",
        value.strip(),
    )
    if isinstance(value, time) or time_string:
        event_date = _event_datetime(fallback_date)
        if event_date is None:
            return None
        time_value = (
            value.isoformat()
            if isinstance(value, time)
            else value.strip()
        )
        parsed_time = pd.to_datetime(
            f"1970-01-01 {time_value}",
            errors="coerce",
            utc=True,
        )
        if pd.isna(parsed_time):
            return None
        return event_date.normalize() + (
            parsed_time - pd.Timestamp("1970-01-01", tz="UTC")
        )
    parsed = pd.to_datetime(value, errors="coerce", utc=True)
    return None if pd.isna(parsed) else parsed


def _nonnegative_number(value):
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed) or not math.isfinite(float(parsed)) or float(parsed) < 0:
        return None
    return float(parsed)


def _event_features(event, group, offset, ordered_starts):
    start = event["start"]
    preceding_events = group[:offset]
    prior_end = preceding_events[-1]["end"] if preceding_events else None
    tbf_days = (
        (start - prior_end).total_seconds() / 86400
        if prior_end is not None
        else None
    )
    month = start.month
    first_30d = bisect_left(
        ordered_starts,
        start - pd.Timedelta(days=30),
        0,
        offset + 1,
    )
    first_90d = bisect_left(
        ordered_starts,
        start - pd.Timedelta(days=90),
        0,
        offset + 1,
    )
    return {
        "rds_code": event["rds_code"],
        "tbf_days": tbf_days,
        "failures_last_30d": offset + 1 - first_30d,
        "failures_last_90d": offset + 1 - first_90d,
        "month_sin": math.sin(2 * math.pi * month / 12),
        "month_cos": math.cos(2 * math.pi * month / 12),
        "is_monsoon_month": int(month in (6, 7, 8, 9)),
    }


def build_predictive_training_data(events):
    """Create chronological labels, regression targets, and current component states."""
    data = events.copy()
    if "loc_no" not in data and "asset_id" in data:
        data["loc_no"] = data["asset_id"]
    if "rds_code" not in data:
        return {
            "classifier_rows": [],
            "regression_rows": [],
            "current_states": [],
        }

    grouped_events = {}
    valid_events = []
    observation_dates = []
    for position, (_, row) in enumerate(data.iterrows()):
        event_date = _event_datetime(row.get("gen_date"))
        start = _event_datetime(row.get("start_time"), event_date)
        if start is None:
            start = event_date
        if start is not None:
            observation_dates.append(start)

        asset = _text_identifier(row.get("loc_no"))
        rds_code = _text_identifier(row.get("rds_code"))
        if not asset or not rds_code or rds_code.casefold() in {
            "uncategorized", "uncategorised", "unknown", "unmapped",
        }:
            continue

        if start is None:
            continue

        duration = _nonnegative_number(
            row.get("duration_hours", row.get("duration_hrs"))
        )
        end = _event_datetime(row.get("end_time"), event_date)
        if end is None or end < start:
            end = start + pd.Timedelta(hours=duration or 0)

        event = {
            "asset": asset,
            "provider": _text_identifier(row.get("provider")) or "Unknown",
            "rds_code": rds_code,
            "start": start,
            "end": end,
            "duration_hours": duration,
            "position": position,
        }
        valid_events.append(event)
        grouped_events.setdefault((asset, rds_code), []).append(event)

    if not valid_events:
        return {
            "classifier_rows": [],
            "regression_rows": [],
            "current_states": [],
        }

    observation_date = max(observation_dates or [
        event["start"] for event in valid_events
    ])
    classifier_rows = []
    regression_rows = []
    current_states = []
    for (asset, rds_code), group in grouped_events.items():
        group.sort(key=lambda event: (event["start"], event["position"]))
        ordered_starts = [event["start"] for event in group]
        for offset, event in enumerate(group):
            features = _event_features(event, group, offset, ordered_starts)
            next_event = group[offset + 1] if offset + 1 < len(group) else None
            if next_event is not None:
                gap_days = (
                    next_event["start"] - event["start"]
                ).total_seconds() / 86400
                if gap_days >= 0:
                    classifier_rows.append({
                        **features,
                        "target": int(gap_days <= FORECAST_HORIZON_DAYS),
                    })
                    regression_rows.append({
                        **features,
                        "next_tbf_days": gap_days,
                        "predicted_mttr_hrs": next_event["duration_hours"],
                    })
            elif (
                observation_date - event["start"]
                >= pd.Timedelta(days=FORECAST_HORIZON_DAYS)
            ):
                classifier_rows.append({**features, "target": 0})

            if next_event is None:
                current_states.append({
                    **features,
                    "asset": asset,
                    "provider": event["provider"],
                    "rds_code": rds_code,
                    "date": event["start"].strftime("%Y-%m-%d"),
                })

    return {
        "classifier_rows": classifier_rows,
        "regression_rows": regression_rows,
        "current_states": current_states,
    }


def _encode_features(training_rows, inference_rows):
    feature_names = (
        "rds_code",
        "tbf_days",
        "failures_last_30d",
        "failures_last_90d",
        "month_sin",
        "month_cos",
        "is_monsoon_month",
    )
    training = pd.DataFrame(
        [{name: row.get(name) for name in feature_names} for row in training_rows]
    )
    inference = pd.DataFrame(
        [{name: row.get(name) for name in feature_names} for row in inference_rows]
    )
    combined = pd.concat([training, inference], ignore_index=True)
    encoded = pd.get_dummies(
        combined,
        columns=["rds_code"],
        dtype=float,
    )
    encoded.columns = [f"feature_{index}" for index in range(len(encoded.columns))]
    training_encoded = encoded.iloc[:len(training)].copy()
    inference_encoded = encoded.iloc[len(training):].copy()
    medians = training_encoded.median().fillna(0)
    return (
        training_encoded.fillna(medians).fillna(0),
        inference_encoded.fillna(medians).fillna(0),
    )


def _management_kpis(predictions, regression_label, regression_unit):
    scored_probabilities = [
        prediction["probability"]
        for prediction in predictions
        if prediction["probability"] is not None
    ]
    scored_regression_values = [
        prediction["predicted_value"]
        for prediction in predictions
        if prediction["predicted_value"] is not None
    ]
    expected_repeats = (
        round(sum(scored_probabilities), 1)
        if scored_probabilities
        else "Not available"
    )
    average_regression_value = (
        round(sum(scored_regression_values) / len(scored_regression_values), 1)
        if scored_regression_values
        else "Not available"
    )
    return [
        {
            "label": "High-risk components",
            "value": sum(
                probability >= HIGH_RISK_THRESHOLD
                for probability in scored_probabilities
            ) if scored_probabilities else "Not available",
            "unit": "components",
            "caption": f"P30D at or above {HIGH_RISK_THRESHOLD:.0%}",
            "border_style": "danger",
            "value_style": "danger",
        },
        {
            "label": "Expected repeat breakdowns",
            "value": expected_repeats,
            "unit": "",
            "caption": "Expected component events in the next 30 days",
            "border_style": "warning",
            "value_style": "dark",
        },
        {
            "label": f"Average {regression_label.lower()}",
            "value": average_regression_value,
            "unit": regression_unit,
            "caption": "Mean across current component predictions",
            "border_style": "primary",
            "value_style": "primary",
        },
        {
            "label": "Risk-score coverage",
            "value": (
                f"{len(scored_probabilities)} / {len(predictions)}"
                if predictions
                else "0 / 0"
            ),
            "unit": "",
            "caption": "Current component states scored / eligible",
            "border_style": "success",
            "value_style": "success",
        },
    ]


def analyze_predictive_failures(events, regression_target="next_tbf_days"):
    """Train XGBoost models on historical component failures and score current states."""
    if regression_target not in REGRESSION_TARGETS:
        raise ValueError("Unsupported predictive-analysis regression target.")

    from xgboost import XGBClassifier, XGBRegressor

    training_data = build_predictive_training_data(events)
    classifier_rows = training_data["classifier_rows"]
    regression_rows = training_data["regression_rows"]
    current_states = training_data["current_states"]
    predictions = [
        {
            "asset": state["asset"],
            "provider": state["provider"],
            "rds_code": state["rds_code"],
            "date": state["date"],
            "failures_last_90d": state["failures_last_90d"],
            "tbf_days": state["tbf_days"],
            "probability": None,
            "probability_percent": None,
            "predicted_value": None,
        }
        for state in current_states
    ]

    result = {
        "predictions": predictions,
        "training_samples": len(classifier_rows),
        "positive_samples": sum(row["target"] for row in classifier_rows),
        "regression_samples": 0,
        "classifier_status": "",
        "regression_status": "",
        "regression_target": regression_target,
        "regression_label": REGRESSION_TARGETS[regression_target]["label"],
        "regression_unit": REGRESSION_TARGETS[regression_target]["unit"],
        "forecast_horizon_days": FORECAST_HORIZON_DAYS,
        "high_risk_threshold": HIGH_RISK_THRESHOLD,
    }

    if not current_states:
        result["classifier_status"] = (
            "No events have both a valid asset ID and a classified RDS component."
        )
        result["regression_status"] = "No eligible component history is available."
        result["management_kpis"] = _management_kpis(
            predictions,
            result["regression_label"],
            result["regression_unit"],
        )
        return result

    labels = [row["target"] for row in classifier_rows]
    positive_count = sum(labels)
    negative_count = len(labels) - positive_count
    can_train_classifier = (
        len(classifier_rows) >= CLASSIFIER_MINIMUM_SAMPLES
        and positive_count >= 2
        and negative_count >= 2
    )
    if not can_train_classifier:
        result["classifier_status"] = (
            f"Need at least {CLASSIFIER_MINIMUM_SAMPLES} labeled events, "
            "including at least two positive and two negative examples."
        )

    target_rows = [
        row for row in regression_rows
        if row.get(regression_target) is not None
        and math.isfinite(float(row[regression_target]))
        and float(row[regression_target]) >= 0
    ]
    result["regression_samples"] = len(target_rows)
    target_values = [float(row[regression_target]) for row in target_rows]
    can_train_regressor = (
        len(target_rows) >= REGRESSOR_MINIMUM_SAMPLES
        and len(set(target_values)) >= 2
    )
    if not can_train_regressor:
        result["regression_status"] = (
            f"Need at least {REGRESSOR_MINIMUM_SAMPLES} paired failures with "
            "at least two different target values."
        )

    if can_train_classifier:
        model = XGBClassifier(
            n_estimators=100,
            max_depth=3,
            learning_rate=0.05,
            subsample=0.9,
            colsample_bytree=0.9,
            objective="binary:logistic",
            eval_metric="logloss",
            random_state=42,
            n_jobs=1,
            verbosity=0,
        )
        classifier_features, inference_features = _encode_features(
            classifier_rows, current_states
        )
        model.fit(classifier_features, labels)
        probabilities = model.predict_proba(inference_features)[:, 1]
        for prediction, probability in zip(predictions, probabilities):
            prediction["probability"] = round(float(probability), 4)
            prediction["probability_percent"] = round(float(probability) * 100, 1)
        result["classifier_status"] = "Trained"

    if can_train_regressor:
        model = XGBRegressor(
            n_estimators=100,
            max_depth=3,
            learning_rate=0.05,
            subsample=0.9,
            colsample_bytree=0.9,
            objective="reg:squarederror",
            random_state=42,
            n_jobs=1,
            verbosity=0,
        )
        regression_features, inference_features = _encode_features(
            target_rows, current_states
        )
        model.fit(
            regression_features,
            target_values,
        )
        predicted_values = model.predict(inference_features)
        for prediction, value in zip(predictions, predicted_values):
            prediction["predicted_value"] = round(max(0.0, float(value)), 2)
        result["regression_status"] = "Trained"

    predictions.sort(
        key=lambda prediction: (
            prediction["probability"] is None,
            -(prediction["probability"] or 0),
            prediction["asset"],
            prediction["rds_code"],
        )
    )
    result["management_kpis"] = _management_kpis(
        predictions,
        result["regression_label"],
        result["regression_unit"],
    )
    return result
