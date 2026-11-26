import re
from math import isfinite
import unicodedata

import pandas as pd


SOLAR_DAYLIGHT_HOURS = 13.0
SOLAR_DEFAULT_TARIFF_INR = 4.0
SOLAR_DEFAULT_DSM_PENALTY_INR = 1.0
SOLAR_FINANCIAL_EVENT_CATEGORIES = {
    "UNSCHEDULED",
    "FORCED_MAJOR",
}


def _text(value):
    if value is None or pd.isna(value):
        return ""
    return str(value).strip()


def _normalized_key(value):
    return re.sub(r"[^a-z0-9]+", "", _text(value).casefold())


def solar_fault_signature(remark):
    text = unicodedata.normalize("NFKC", _text(remark)).casefold()
    text = re.split(r"\bfrom\b", text, maxsplit=1)[0]
    text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text)
    text = re.sub(r"\b\d+(?:[.,]\d+)?\b", " ", text)
    text = re.sub(r"[^a-z]+", " ", text)
    return " ".join(text.split())


def _hours(value, fallback=0.0):
    parsed = pd.to_numeric(value, errors="coerce")
    if pd.isna(parsed) or not isfinite(float(parsed)) or float(parsed) < 0:
        return fallback
    return float(parsed)


def _event_category_rank(category):
    return {
        "SCHEDULED": 0,
        "EXTERNAL_FORCE_MAJEURE": 1,
        "UNSCHEDULED": 2,
        "FORCED_MAJOR": 3,
    }.get(_text(category).upper(), -1)


def _make_episode(rows):
    dates = sorted({row["_event_date"] for row in rows})
    daily_capacity = {}
    daily_actual = {}
    for row in rows:
        event_date = row["_event_date"]
        daily_capacity[event_date] = daily_capacity.get(event_date, 0.0) + row[
            "_capacity_hours"
        ]
        daily_actual[event_date] = daily_actual.get(event_date, 0.0) + row[
            "_actual_hours"
        ]

    episode = dict(rows[0])
    for private_field in (
        "_event_date",
        "_capacity_hours",
        "_actual_hours",
        "_fault_signature",
    ):
        episode.pop(private_field, None)

    episode["start_date"] = dates[0]
    episode["end_date"] = dates[-1]
    episode["gen_date"] = pd.Timestamp(dates[0])
    episode["start_time"] = pd.Timestamp(dates[0])
    episode["end_time"] = pd.Timestamp(dates[-1])
    episode["outage_days"] = len(dates)
    episode["capacity_weighted_hrs"] = sum(daily_capacity.values())
    episode["actual_equipment_hrs"] = sum(daily_actual.values())
    episode["duration_hrs"] = episode["actual_equipment_hrs"]
    episode["daily_capacity_hours"] = [
        {"date": event_date, "hours": daily_capacity[event_date]}
        for event_date in dates
    ]
    episode["daily_actual_hours"] = [
        {"date": event_date, "hours": daily_actual[event_date]}
        for event_date in dates
    ]
    episode["fault_signature"] = rows[0]["_fault_signature"]
    categories = [row.get("event_category") for row in rows]
    has_unscheduled = any(
        _text(category).upper() == "UNSCHEDULED"
        for category in categories
    )
    if has_unscheduled and episode["actual_equipment_hrs"] >= 12.0:
        episode["event_category"] = "FORCED_MAJOR"
    else:
        episode["event_category"] = max(
            categories,
            key=_event_category_rank,
            default=None,
        )
    return episode


def build_solar_breakdown_episodes(events):
    if events.empty:
        return events.copy()

    rows = []
    for position, (_, source_row) in enumerate(events.iterrows()):
        row = source_row.to_dict()
        event_date = pd.to_datetime(row.get("gen_date"), errors="coerce")
        if pd.isna(event_date):
            continue
        event_date = event_date.date()
        remark = row.get("breakdown_remarks")
        signature = solar_fault_signature(remark)
        if not signature:
            signature = f"missing-remark-{position}"

        capacity = _hours(
            row.get("capacity_weighted_hrs"),
            fallback=_hours(row.get("duration_hrs")),
        )
        actual = _hours(
            row.get("actual_equipment_hrs"),
            fallback=capacity,
        )
        row["_event_date"] = event_date
        row["_fault_signature"] = signature
        row["_capacity_hours"] = capacity
        row["_actual_hours"] = actual
        row["sub_asset_id"] = (
            _text(row.get("sub_asset_id"))
            or _text(row.get("loc_no"))
        )
        rows.append(row)

    if not rows:
        return events.iloc[0:0].copy()

    group_fields = ("sub_asset_id", "_fault_signature")
    grouped = {}
    for row in rows:
        key = tuple(_text(row.get(field)).casefold() for field in group_fields)
        grouped.setdefault(key, []).append(row)

    episodes = []
    for group_rows in grouped.values():
        group_rows.sort(key=lambda row: row["_event_date"])
        current = []
        prior_date = None
        for row in group_rows:
            event_date = row["_event_date"]
            if prior_date is not None and (event_date - prior_date).days > 1:
                episodes.append(_make_episode(current))
                current = []
            current.append(row)
            prior_date = event_date
        if current:
            episodes.append(_make_episode(current))

    result = pd.DataFrame(episodes)
    return result.sort_values(
        ["gen_date", "sub_asset_id", "rds_code"],
        na_position="last",
    ).reset_index(drop=True)


def _weather_key(value):
    text = re.sub(r"[^a-z]+", " ", _text(value).casefold()).strip()
    if "intermittent" in text:
        return "intermittent irradiation"
    if "cloud" in text or "rain" in text:
        return "cloudy rainy"
    if "good" in text or "clear" in text:
        return "good irradiation"
    return text


def _availability_fraction(value):
    text = _text(value).replace("%", "")
    parsed = pd.to_numeric(text, errors="coerce")
    if pd.isna(parsed):
        return None
    parsed = float(parsed)
    if parsed > 1:
        parsed /= 100
    return parsed if isfinite(parsed) and 0 <= parsed <= 1 else None


def calculate_solar_financial_exposure(
    episodes,
    generation_history,
    tariff_inr=SOLAR_DEFAULT_TARIFF_INR,
    dsm_penalty_inr=SOLAR_DEFAULT_DSM_PENALTY_INR,
):
    result = episodes.copy()
    if result.empty:
        for column in (
            "expected_hourly_kw",
            "estimated_gen_loss_kwh",
            "estimated_gen_loss_mwh",
            "revenue_loss_inr",
            "dsm_grid_penalty_inr",
            "financial_coverage_days",
        ):
            result[column] = pd.Series(dtype=float)
        return result

    history = generation_history.copy()
    if history.empty:
        history = pd.DataFrame(columns=[
            "date",
            "site",
            "location",
            "daily_generation",
            "plant_availability",
            "weather_condition",
        ])
    else:
        missing_columns = {
            "date",
            "daily_generation",
        } - set(history.columns)
        if not ({"site", "location"} & set(history.columns)):
            missing_columns.add("site or location")
        if missing_columns:
            raise ValueError(
                "Solar generation history is missing required columns: "
                + ", ".join(sorted(missing_columns))
            )

    history["_event_date"] = pd.to_datetime(
        history.get("date"),
        errors="coerce",
    ).dt.date
    history["_generation"] = pd.to_numeric(
        history.get("daily_generation"),
        errors="coerce",
    )
    history["_availability"] = history.get(
        "plant_availability",
        pd.Series(index=history.index, dtype=object),
    ).map(_availability_fraction)
    history["_weather"] = history.get(
        "weather_condition",
        pd.Series(index=history.index, dtype=object),
    ).map(_weather_key)

    parent_keys = []
    for _, row in history.iterrows():
        keys = {
            _normalized_key(row.get("site")),
            _normalized_key(row.get("location")),
        } - {""}
        parent_keys.append(keys)

    daily_rows = {}
    baseline_values = {}
    for position, (_, row) in enumerate(history.iterrows()):
        if pd.isna(row["_event_date"]):
            continue
        keys = parent_keys[position]
        for key in keys:
            daily_rows.setdefault((key, row["_event_date"]), []).append(row)
            if (
                row["_availability"] is not None
                and row["_availability"] >= 0.999
                and pd.notna(row["_generation"])
                and row["_generation"] >= 0
                and row["_weather"]
            ):
                baseline_values.setdefault((key, row["_weather"]), []).append(
                    float(row["_generation"])
                )
    baselines = {
        key: sum(values) / len(values)
        for key, values in baseline_values.items()
    }

    expected_hourly_values = []
    loss_kwh_values = []
    loss_mwh_values = []
    revenue_values = []
    penalty_values = []
    coverage_values = []
    for _, episode in result.iterrows():
        parent_value = next(
            (
                value
                for value in (
                    episode.get("parent_site"),
                    episode.get("site"),
                    episode.get("loc_no"),
                )
                if _text(value)
            ),
            "",
        )
        parent_key = _normalized_key(parent_value)
        daily_capacity = episode.get("daily_capacity_hours")
        if not isinstance(daily_capacity, list):
            daily_capacity = [{
                "date": pd.to_datetime(episode.get("gen_date"), errors="coerce"),
                "hours": _hours(episode.get("capacity_weighted_hrs")),
            }]

        estimated_loss = 0.0
        expected_capacity_hours = 0.0
        coverage_days = 0
        missing_baseline = False
        for day in daily_capacity:
            event_date = pd.to_datetime(day.get("date"), errors="coerce")
            if pd.isna(event_date):
                missing_baseline = True
                continue
            event_date = event_date.date()
            matches = daily_rows.get((parent_key, event_date), [])
            if not matches:
                missing_baseline = True
                continue
            generation_row = matches[0]
            baseline = baselines.get((parent_key, generation_row["_weather"]))
            if baseline is None:
                missing_baseline = True
                continue
            capacity_hours = _hours(day.get("hours"))
            expected_hourly = baseline / SOLAR_DAYLIGHT_HOURS
            estimated_loss += capacity_hours * expected_hourly
            expected_capacity_hours += capacity_hours
            coverage_days += 1

        complete_financial_data = (
            coverage_days == len(daily_capacity)
            and not missing_baseline
        )
        estimated_kwh = estimated_loss if complete_financial_data else None
        expected_hourly_kw = (
            estimated_loss / expected_capacity_hours
            if complete_financial_data and expected_capacity_hours > 0
            else None
        )
        category = _text(episode.get("event_category")).upper()
        revenue = (
            estimated_kwh * float(tariff_inr)
            if category in SOLAR_FINANCIAL_EVENT_CATEGORIES
            and estimated_kwh is not None
            else 0.0
            if category not in SOLAR_FINANCIAL_EVENT_CATEGORIES
            else None
        )
        penalty = (
            estimated_kwh * float(dsm_penalty_inr)
            if category == "FORCED_MAJOR" and estimated_kwh is not None
            else 0.0
            if category != "FORCED_MAJOR"
            else None
        )
        expected_hourly_values.append(expected_hourly_kw)
        loss_kwh_values.append(estimated_kwh)
        loss_mwh_values.append(
            estimated_kwh / 1000 if estimated_kwh is not None else None
        )
        revenue_values.append(revenue)
        penalty_values.append(penalty)
        coverage_values.append(coverage_days)

    result["expected_hourly_kw"] = expected_hourly_values
    result["estimated_gen_loss_kwh"] = loss_kwh_values
    result["estimated_gen_loss_mwh"] = loss_mwh_values
    result["revenue_loss_inr"] = revenue_values
    result["dsm_grid_penalty_inr"] = penalty_values
    result["financial_coverage_days"] = coverage_values
    return result


def solar_work_order_recommendation(rds_code, component=""):
    code = _text(rds_code).upper()
    component_text = _text(component).casefold()
    if code == "MSA11" or "igbt" in component_text or "gate driver" in component_text:
        return "Inspect inverter IGBT stack and gate-driver board; confirm spare card availability."
    if code == "MSA13" or "current sensor" in component_text:
        return "Inspect inverter AC/DC current transformers and validate sensor calibration."
    if code == "MSA12" or "dc input" in component_text:
        return "Inspect DC strings, input protection, and inverter DC-voltage/current alarms."
    if code == "MSA10" or "inverter" in component_text:
        return "Inspect inverter trip history, cooling, and power-stage connections."
    if code == "MSB20" or "circuit breaker" in component_text or "vcb" in component_text:
        return "Inspect VCB mechanism, interrupter condition, and protection-trip records."
    if code == "MSB10" or "transformer" in component_text or "isolator" in component_text:
        return "Inspect transformer connections, pad clamps, and HV isolator contacts."
    if code == "MXA10" or "feeder" in component_text or "grid" in component_text:
        return "Audit feeder protection relays and inspect line insulators for repeat O/C or E/F trips."
    if code == "MXA20" or "weather" in component_text:
        return "Review weather shutdown interlocks and verify the site restart checklist."
    return "Review the breakdown history and schedule an engineering inspection."


def build_solar_prescriptions(episodes, predictions):
    prescriptions = []
    for prediction in predictions:
        asset = _text(prediction.get("asset"))
        rds_code = _text(prediction.get("rds_code"))
        provider = _text(prediction.get("provider"))
        matching = episodes
        if "loc_no" in matching:
            matching = matching[
                matching["loc_no"].astype(str).str.strip() == asset
            ]
        if "rds_code" in matching:
            matching = matching[
                matching["rds_code"].astype(str).str.strip() == rds_code
            ]
        if "provider" in matching and provider:
            matching = matching[
                matching["provider"].astype(str).str.strip() == provider
            ]
        if matching.empty:
            continue

        latest = matching.sort_values("gen_date").iloc[-1]
        probability = prediction.get("probability")
        probability_score = (
            float(probability) * 50
            if probability is not None and pd.notna(probability)
            else 0.0
        )
        failures_30d = _hours(latest.get("failures_last_30d"))
        failures_90d = _hours(latest.get("failures_last_90d"))
        duration_hours = _hours(latest.get("actual_equipment_hrs"))
        risk_index = min(
            100,
            round(
                probability_score
                + min(20, failures_30d * 10)
                + min(15, failures_90d * 3)
                + min(15, duration_hours / 12 * 15)
            ),
        )
        component = _text(latest.get("standard_component"))
        last_event = pd.to_datetime(latest.get("gen_date"), errors="coerce")
        prediction.update({
            "risk_index": risk_index,
            "recommendation": solar_work_order_recommendation(
                rds_code,
                component,
            ),
            "component": component or rds_code or "Unclassified",
            "actual_equipment_hrs": duration_hours,
            "failures_last_30d": int(failures_30d),
            "failures_last_90d": int(failures_90d),
            "last_event_date": (
                last_event.date() if pd.notna(last_event) else None
            ),
        })
        prescriptions.append(prediction)
    return prescriptions


def summarize_solar_episodes(episodes):
    if episodes.empty:
        return {
            "kpis": {
                "episodes": 0,
                "outage_days": 0,
                "sub_assets": 0,
                "capacity_weighted_hrs": 0.0,
                "actual_equipment_hrs": 0.0,
                "estimated_gen_loss_kwh": None,
                "revenue_loss_inr": None,
                "dsm_grid_penalty_inr": None,
            },
            "component_pareto": [],
        }

    def numeric_total(column):
        if column not in episodes:
            return None
        values = pd.to_numeric(episodes[column], errors="coerce").dropna()
        return float(values.sum()) if not values.empty else None

    def distinct_count(column):
        if column not in episodes:
            return 0
        return int(
            episodes[column].dropna().astype(str).str.strip().replace("", pd.NA).nunique()
        )

    component_field = (
        "standard_component"
        if "standard_component" in episodes
        else "rds_code"
    )
    work = episodes.copy()
    if component_field not in work:
        work[component_field] = "Unclassified"
    work[component_field] = (
        work[component_field].fillna(work.get("rds_code", "Unclassified"))
    )
    pareto = []
    for component, group in work.groupby(component_field, dropna=False):
        pareto.append({
            "component": _text(component) or "Unclassified",
            "rds_code": _text(group.iloc[0].get("rds_code")),
            "episodes": int(len(group)),
            "outage_days": int(
                pd.to_numeric(group.get("outage_days"), errors="coerce")
                .fillna(0)
                .sum()
            ),
            "capacity_weighted_hrs": float(
                pd.to_numeric(
                    group.get("capacity_weighted_hrs"),
                    errors="coerce",
                ).fillna(0).sum()
            ),
            "actual_equipment_hrs": float(
                pd.to_numeric(
                    group.get("actual_equipment_hrs"),
                    errors="coerce",
                ).fillna(0).sum()
            ),
            "estimated_gen_loss_kwh": numeric_total_from(
                group,
                "estimated_gen_loss_kwh",
            ),
            "revenue_loss_inr": numeric_total_from(group, "revenue_loss_inr"),
            "dsm_grid_penalty_inr": numeric_total_from(
                group,
                "dsm_grid_penalty_inr",
            ),
        })
    pareto.sort(
        key=lambda item: (
            -(item["estimated_gen_loss_kwh"] or 0),
            -item["episodes"],
            item["component"].casefold(),
        )
    )

    return {
        "kpis": {
            "episodes": int(len(episodes)),
            "outage_days": int(
                pd.to_numeric(episodes.get("outage_days"), errors="coerce")
                .fillna(0)
                .sum()
            ),
            "sub_assets": distinct_count("sub_asset_id"),
            "capacity_weighted_hrs": numeric_total("capacity_weighted_hrs"),
            "actual_equipment_hrs": numeric_total("actual_equipment_hrs"),
            "estimated_gen_loss_kwh": numeric_total("estimated_gen_loss_kwh"),
            "revenue_loss_inr": numeric_total("revenue_loss_inr"),
            "dsm_grid_penalty_inr": numeric_total("dsm_grid_penalty_inr"),
        },
        "component_pareto": pareto,
    }


def numeric_total_from(dataframe, column):
    if column not in dataframe:
        return None
    values = pd.to_numeric(dataframe[column], errors="coerce").dropna()
    return float(values.sum()) if not values.empty else None
