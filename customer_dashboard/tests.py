import json
import pandas as pd
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase
from django.contrib.auth.models import AnonymousUser, User
from django.http import Http404
from django.test import RequestFactory

from customer_dashboard.views import (
    _build_breakdown_hours_dashboard_data,
    _breakdown_analysis,
    _canonical_overall_breakdown_context,
    _breakdown_column,
    _duration_hours_from_bounds,
    _duration_hours_until_now,
    _latest_breakdown_table,
    _paginate_breakdown_alerts,
    _predictive_analysis_cache_key,
    _recurrence_analysis_cache_key,
    _user_breakdown_tables,
    _user_breakdown_tables_for_energy_type,
    _user_wind_breakdown_tables,
    breakdown_classification_results,
    parse_time_to_hours,
)
from customer_dashboard.ml_utils import (
    BreakdownMLAnalyzer,
    _window_tfidf_similarities,
    detect_extended_breakdowns,
)
from customer_dashboard.predictive_analysis import (
    analyze_predictive_failures,
    build_predictive_training_data,
)
from customer_dashboard.solar_analysis import (
    build_solar_breakdown_episodes,
    build_solar_prescriptions,
    calculate_solar_financial_exposure,
)
from customer_dashboard.recurrence_risk import (
    analyze_recurrence_risk,
    filter_recurrence_events,
    summarize_recurrence_details,
    summarize_risk_groups,
    summarize_wtg_risk,
)


class BreakdownClassificationResultsAccessTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_customer_cannot_access_classification_summary(self):
        request = self.factory.get(
            "/customer/breakdown-classification/",
            {"table": "customer_provider_wind_breakdowndata"},
        )
        request.user = User(username="customer", is_staff=False)

        with self.assertRaises(Http404):
            breakdown_classification_results(request)

    def test_anonymous_user_is_redirected_to_login(self):
        request = self.factory.get(
            "/customer/breakdown-classification/",
            {"table": "customer_provider_wind_breakdowndata"},
        )
        request.user = AnonymousUser()

        response = breakdown_classification_results(request)

        self.assertEqual(response.status_code, 302)


class BreakdownTableSelectionTests(SimpleTestCase):
    def test_selects_breakdown_tables_for_all_providers_of_only_the_user(self):
        table_names = [
            "test_user_provider_a_wind_breakdowndata",
            "test_user_provider_b_solar_breakdowndata",
            "other_user_provider_a_wind_breakdowndata",
            "test_user_wind",
        ]

        self.assertEqual(
            [
                table for table in _user_breakdown_tables(table_names, "TEST_USER")
                if table.lower().endswith("_breakdowndata")
            ],
            table_names[:2],
        )

    def test_selects_table_with_most_recent_upload_metadata(self):
        table_names = [
            "test_user_provider_a_wind_breakdowndata",
            "test_user_provider_z_wind_breakdowndata",
        ]
        latest_table = table_names[0]

        with patch(
            "customer_dashboard.views.UploadMetadata.objects.filter"
        ) as filter_metadata:
            filter_metadata.return_value.order_by.return_value.first.return_value = (
                SimpleNamespace(table_name=latest_table)
            )

            selected = _latest_breakdown_table(table_names)

        self.assertEqual(selected, latest_table)
        filter_metadata.assert_called_once_with(table_name__in=table_names)

    def test_falls_back_to_sorted_table_when_no_upload_metadata_exists(self):
        table_names = [
            "test_user_provider_a_wind_breakdowndata",
            "test_user_provider_z_wind_breakdowndata",
        ]

        with patch(
            "customer_dashboard.views.UploadMetadata.objects.filter"
        ) as filter_metadata:
            filter_metadata.return_value.order_by.return_value.first.return_value = None

            selected = _latest_breakdown_table(table_names)

        self.assertEqual(selected, table_names[-1])


class BreakdownAlertPaginationTests(SimpleTestCase):
    def test_paginates_alerts_and_preserves_analysis_filters(self):
        request = RequestFactory().get(
            "/customer/breakdown_analysis",
            {
                "btype": "extended",
                "threshold": "1_week",
                "alert_page": "3",
            },
        )
        alerts = [{"date": f"event-{index}"} for index in range(123)]

        page_alerts, page_obj, query = _paginate_breakdown_alerts(request, alerts)

        self.assertEqual(len(page_alerts), 23)
        self.assertEqual(page_obj.number, 3)
        self.assertEqual(page_alerts[0]["date"], "event-100")
        self.assertIn("btype=extended", query)
        self.assertIn("threshold=1_week", query)
        self.assertNotIn("alert_page", query)


class BreakdownMLAnalyzerSchemaTests(SimpleTestCase):
    def test_optimized_similarity_matches_window_local_tfidf(self):
        remarks = [
            "gearbox oil temperature high",
            "gearbox oil pressure",
            "brake failure",
            "a the",
        ]
        vectorizer = BreakdownMLAnalyzer().vectorizer
        tokenized = [vectorizer.build_analyzer()(remark) for remark in remarks]
        expected_matrix = vectorizer.fit_transform(remarks)
        from sklearn.metrics.pairwise import cosine_similarity

        expected = cosine_similarity(expected_matrix[-1], expected_matrix[:-1])[0]
        actual = _window_tfidf_similarities(tokenized[:-1], tokenized[-1])

        self.assertEqual(len(actual), len(expected))
        for actual_similarity, expected_similarity in zip(actual, expected):
            self.assertAlmostEqual(actual_similarity, expected_similarity)

    def test_stopword_only_remarks_do_not_crash_repetition_analysis(self):
        analyzer = BreakdownMLAnalyzer(similarity_threshold=0.6, days_window=8)
        analyzer.load_dataframe(pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "breakdown_remarks": "a the in",
            },
            {
                "gen_date": "2025-01-03",
                "loc_no": "WTG-1",
                "breakdown_remarks": "or as if",
            },
        ]))

        self.assertEqual(analyzer.detect_repetitions(), [])

    def test_repetitions_are_scoped_to_provider_when_wtg_numbers_overlap(self):
        analyzer = BreakdownMLAnalyzer(similarity_threshold=0.6, days_window=8)
        analyzer.load_dataframe(pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "breakdown_remarks": "gearbox oil temperature high",
            },
            {
                "gen_date": "2025-01-02",
                "loc_no": "WTG-1",
                "provider": "OEM B",
                "breakdown_remarks": "gearbox oil temperature high",
            },
            {
                "gen_date": "2025-01-03",
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "breakdown_remarks": "gearbox oil temperature high",
            },
        ]))

        alerts = analyzer.detect_repetitions()

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["provider_label"], "OEM A")
        self.assertEqual(alerts[0]["date"], "2025-01-03")

    def test_analysis_uses_canonical_headers_and_attaches_taxonomy(self):
        analyzer = BreakdownMLAnalyzer(similarity_threshold=0.6, days_window=8)
        analyzer.load_dataframe(pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "breakdown_remarks": "gearbox oil temperature high",
                "rds_code": "MDK20",
                "system_name": "Drivetrain",
                "subsystem_name": "Gearbox",
                "standard_component": "Gearbox",
                "classification_processed_at": "2025-02-01",
            },
            {
                "gen_date": "2025-01-03",
                "loc_no": "WTG-1",
                "breakdown_remarks": "gearbox oil temperature high",
                "rds_code": "MDK20",
                "system_name": "Drivetrain",
                "subsystem_name": "Gearbox",
                "standard_component": "Gearbox",
                "classification_processed_at": "2025-02-03",
            },
        ]))

        alerts = analyzer.detect_repetitions()

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["date"], "2025-01-03")
        self.assertEqual(alerts[0]["rds_code"], "MDK20")
        self.assertEqual(alerts[0]["subsystem_name"], "Gearbox")

    def test_taxonomy_metadata_does_not_change_remark_similarity(self):
        analyzer = BreakdownMLAnalyzer(similarity_threshold=0.6, days_window=8)
        analyzer.load_dataframe(pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "breakdown_remarks": "component failure repeated",
                "rds_code": "MDK20",
            },
            {
                "gen_date": "2025-01-03",
                "loc_no": "WTG-1",
                "breakdown_remarks": "component failure repeated",
                "rds_code": "MDA20",
            },
        ]))

        alerts = analyzer.detect_repetitions()

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["rds_code"], "MDA20")


class ExtendedBreakdownDetectionTests(SimpleTestCase):
    def test_duration_filters_match_week_month_and_year_thresholds(self):
        history = pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "duration_hours": 167,
            },
            {
                "gen_date": "2025-01-10",
                "loc_no": "WTG-1",
                "duration_hours": 168,
            },
            {
                "gen_date": "2025-01-15",
                "loc_no": "WTG-1",
                "duration_hours": 720,
            },
            {
                "gen_date": "2025-01-20",
                "loc_no": "WTG-1",
                "duration_hours": 8760,
            },
        ])

        week_alerts = detect_extended_breakdowns(
            history.iloc[[0, 1]],
            history,
            minimum_duration_hours=168,
            threshold_label="1 Week",
        )
        month_alerts = detect_extended_breakdowns(
            history.iloc[[2]],
            history,
            minimum_duration_hours=30 * 24,
            threshold_label="1 Month",
        )
        year_alerts = detect_extended_breakdowns(
            history.iloc[[3]],
            history,
            minimum_duration_hours=365 * 24,
            threshold_label="1 Year",
        )

        self.assertEqual(len(week_alerts), 1)
        self.assertEqual(week_alerts[0]["duration_hours"], 168)
        self.assertEqual(week_alerts[0]["threshold_hours"], 168)
        self.assertEqual(week_alerts[0]["threshold_label"], "1 Week")
        self.assertEqual(month_alerts[0]["duration_hours"], 720)
        self.assertEqual(month_alerts[0]["threshold_hours"], 720)
        self.assertEqual(year_alerts[0]["duration_hours"], 8760)
        self.assertEqual(year_alerts[0]["threshold_hours"], 8760)

    def test_flags_duration_above_prior_component_p90(self):
        history = pd.DataFrame([
            {
                "gen_date": f"2025-01-{day:02d}",
                "loc_no": "WTG-1",
                "duration_hours": duration,
                "rds_code": "MDK20",
                "standard_component": "Gearbox",
            }
            for day, duration in enumerate(range(1, 11), start=1)
        ] + [
            {
                "gen_date": "2025-02-01",
                "loc_no": "WTG-1",
                "duration_hours": 11,
                "rds_code": "MDK20",
                "standard_component": "Gearbox",
            },
            {
                "gen_date": "2025-02-02",
                "loc_no": "WTG-2",
                "duration_hours": 100,
                "rds_code": "MDK20",
                "standard_component": "Gearbox",
            },
        ])

        alerts = detect_extended_breakdowns(history.iloc[10:11], history)

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["component"], "Gearbox")
        self.assertEqual(alerts[0]["duration_hours"], 11)
        self.assertEqual(alerts[0]["p90_hours"], 9.1)
        self.assertEqual(alerts[0]["excess_hours"], 1.9)

    def test_uses_component_specific_history_and_ignores_first_event(self):
        history = pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "duration_hours": 2,
                "standard_component": "Pitch Motor",
            },
            {
                "gen_date": "2025-01-02",
                "loc_no": "WTG-1",
                "duration_hours": 3,
                "standard_component": "Pitch Motor",
            },
            {
                "gen_date": "2025-01-03",
                "loc_no": "WTG-1",
                "duration_hours": 20,
                "standard_component": "Gearbox",
            },
            {
                "gen_date": "2025-01-04",
                "loc_no": "WTG-1",
                "duration_hours": 4,
                "standard_component": "Pitch Motor",
            },
        ])

        alerts = detect_extended_breakdowns(history.iloc[[0, 3]], history)

        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["date"], "2025-01-04")
        self.assertEqual(alerts[0]["component"], "Pitch Motor")


class RecurrenceRiskAnalysisTests(SimpleTestCase):
    def test_orders_events_imputes_missing_end_and_calculates_rolling_risk(self):
        events = pd.DataFrame([
            {
                "gen_date": "2025-01-20",
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "site": "Site A",
                "state": "State A",
                "rds_code": "MDK20",
                "start_time": "2025-01-20 10:00",
                "duration_hours": 24,
                "breakdown_remarks": "second",
            },
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "site": "Site A",
                "state": "State A",
                "rds_code": "MDK20",
                "start_time": "2025-01-01 10:00",
                "end_time": "2025-01-02 10:00",
                "duration_hours": 24,
                "breakdown_remarks": "first",
            },
            {
                "gen_date": "2025-01-24",
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "site": "Site A",
                "state": "State A",
                "rds_code": "MDK20",
                "start_time": "2025-01-24 10:00",
                "end_time": "2025-01-24 12:00",
                "duration_hours": 2,
                "breakdown_remarks": "third",
            },
        ])

        result = analyze_recurrence_risk(events)

        self.assertEqual(result.loc[0, "risk_tier"], "HIGH_RECURRENCE_RISK")
        self.assertEqual(result.loc[0, "tbf_days"], 18)
        self.assertEqual(result.loc[0, "event_end"].day, 21)
        self.assertEqual(result.loc[2, "failures_last_90d"], 3)
        self.assertEqual(result.loc[2, "risk_tier"], "CRITICAL_RECURRENCE")
        self.assertEqual(result.loc[2, "cumulative_failure_count"], 3)

    def test_long_term_and_uncategorized_risk_rules(self):
        events = pd.DataFrame([
            {
                "gen_date": f"2025-{month:02d}-01",
                "loc_no": "WTG-1",
                "rds_code": code,
                "breakdown_remarks": "failure",
            }
            for month, code in (
                (1, "MDA10"),
                (5, "MDA10"),
                (9, "MDA10"),
                (12, "MDA10"),
                (12, "UNCATEGORIZED"),
            )
        ])

        result = analyze_recurrence_risk(events)

        self.assertEqual(result.loc[3, "failures_last_365d"], 4)
        self.assertEqual(result.loc[3, "risk_tier"], "MODERATE_RECURRENCE")
        self.assertEqual(result.loc[4, "risk_tier"], "NORMAL")

    def test_same_code_on_different_assets_has_independent_history(self):
        events = pd.DataFrame([
            {
                "gen_date": f"2025-01-0{day}",
                "loc_no": machine,
                "rds_code": "MDK20",
                "breakdown_remarks": "failure",
            }
            for machine, day in (("WTG-1", 1), ("WTG-2", 2))
        ])

        result = analyze_recurrence_risk(events)

        self.assertEqual(result["cumulative_failure_count"].tolist(), [1, 1])
        self.assertEqual(result["failures_last_30d"].tolist(), [1, 1])

    def test_short_tbf_is_high_risk_even_when_failure_starts_are_over_30_days_apart(self):
        events = pd.DataFrame([
            {
                "gen_date": "2025-01-01",
                "loc_no": "WTG-1",
                "rds_code": "MDK20",
                "start_time": "2025-01-01 10:00",
                "duration_hours": 25 * 24,
                "breakdown_remarks": "first",
            },
            {
                "gen_date": "2025-02-01",
                "loc_no": "WTG-1",
                "rds_code": "MDK20",
                "start_time": "2025-02-01 10:00",
                "duration_hours": 1,
                "breakdown_remarks": "second",
            },
        ])

        result = analyze_recurrence_risk(events)

        self.assertEqual(result.loc[1, "failures_last_30d"], 1)
        self.assertEqual(result.loc[1, "tbf_days"], 6)
        self.assertEqual(result.loc[1, "risk_tier"], "HIGH_RECURRENCE_RISK")

    def test_summary_counts_each_wtg_once_at_its_highest_risk_tier(self):
        events = pd.DataFrame([
            {"loc_no": "WTG-1", "risk_tier": "NORMAL"},
            {"loc_no": "WTG-1", "risk_tier": "HIGH_RECURRENCE_RISK"},
            {"loc_no": "WTG-1", "risk_tier": "CRITICAL_RECURRENCE"},
            {"loc_no": "WTG-2", "risk_tier": "MODERATE_RECURRENCE"},
            {"loc_no": "WTG-3", "risk_tier": "NORMAL"},
        ])

        tier_counts, top_wtgs = summarize_wtg_risk(events)

        self.assertEqual(tier_counts, {
            "CRITICAL_RECURRENCE": 1,
            "HIGH_RECURRENCE_RISK": 0,
            "MODERATE_RECURRENCE": 1,
            "NORMAL": 1,
        })
        self.assertEqual(top_wtgs, [("WTG-1", 2), ("WTG-2", 1)])

    def test_group_summary_counts_each_asset_once_per_selected_group(self):
        events = pd.DataFrame([
            {
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "risk_tier": "NORMAL",
            },
            {
                "loc_no": "WTG-1",
                "provider": "OEM A",
                "risk_tier": "CRITICAL_RECURRENCE",
            },
            {
                "loc_no": "WTG-2",
                "provider": "OEM A",
                "risk_tier": "HIGH_RECURRENCE_RISK",
            },
            {
                "loc_no": "WTG-3",
                "provider": "OEM B",
                "risk_tier": "MODERATE_RECURRENCE",
            },
        ])

        grouped = summarize_risk_groups(events, "provider")

        self.assertEqual(grouped, [
            {
                "label": "OEM A",
                "total": 2,
                "CRITICAL_RECURRENCE": 1,
                "HIGH_RECURRENCE_RISK": 1,
                "MODERATE_RECURRENCE": 0,
                "NORMAL": 0,
            },
            {
                "label": "OEM B",
                "total": 1,
                "CRITICAL_RECURRENCE": 0,
                "HIGH_RECURRENCE_RISK": 0,
                "MODERATE_RECURRENCE": 1,
                "NORMAL": 0,
            },
        ])

    def test_recurrence_details_rank_wtgs_and_summarize_subsystems_and_windows(self):
        events = pd.DataFrame([
            {
                "loc_no": "WTG-1",
                "site": "Site A",
                "event_start": pd.Timestamp("2025-03-01"),
                "risk_tier": "CRITICAL_RECURRENCE",
                "subsystem_name": "Gearbox",
                "system_name": "Drivetrain",
                "standard_component": "Bearing",
                "failures_last_30d": 2,
                "failures_last_90d": 3,
                "failures_last_365d": 4,
                "tbf_days": 5,
            },
            {
                "loc_no": "WTG-2",
                "site": "Site B",
                "event_start": pd.Timestamp("2024-11-01"),
                "risk_tier": "HIGH_RECURRENCE_RISK",
                "subsystem_name": "",
                "system_name": "Drivetrain",
                "standard_component": "Gearbox",
                "failures_last_30d": 0,
                "failures_last_90d": 2,
                "failures_last_365d": 2,
                "tbf_days": 8,
            },
            {
                "loc_no": "WTG-3",
                "site": "Site C",
                "event_start": pd.Timestamp("2025-02-28"),
                "risk_tier": "NORMAL",
                "subsystem_name": "Generator",
                "standard_component": "Generator",
                "failures_last_30d": 0,
                "failures_last_90d": 1,
                "failures_last_365d": 1,
                "tbf_days": None,
            },
        ])

        top_wtgs, subsystem_data, profile_data = summarize_recurrence_details(
            events, pd.Timestamp("2025-03-01")
        )

        self.assertEqual(top_wtgs, [{
            "wtg": "WTG-1",
            "site": "Site A",
            "breakdowns_90d": 1,
            "risk_tier": "CRITICAL_RECURRENCE",
            "component": "Bearing",
        }, {
            "wtg": "WTG-2",
            "site": "Site B",
            "breakdowns_90d": 0,
            "risk_tier": "HIGH_RECURRENCE_RISK",
            "component": "Gearbox",
        }])
        self.assertEqual(subsystem_data, [{
            "label": "Drivetrain",
            "total": 1,
            "CRITICAL_RECURRENCE": 0,
            "HIGH_RECURRENCE_RISK": 1,
            "MODERATE_RECURRENCE": 0,
        }, {
            "label": "Gearbox",
            "total": 1,
            "CRITICAL_RECURRENCE": 1,
            "HIGH_RECURRENCE_RISK": 0,
            "MODERATE_RECURRENCE": 0,
        }])
        self.assertEqual(
            [item["count"] for item in profile_data],
            [1, 1, 1, 1],
        )

    def test_multiple_recurrence_filters_combine_together(self):
        events = pd.DataFrame([
            {
                "provider": "OEM A",
                "site": "Site 1",
                "state": "State 1",
                "loc_no": "WTG-1",
            },
            {
                "provider": "OEM A",
                "site": "Site 2",
                "state": "State 1",
                "loc_no": "WTG-2",
            },
            {
                "provider": "OEM B",
                "site": "Site 1",
                "state": "State 2",
                "loc_no": "WTG-3",
            },
        ])

        filtered = filter_recurrence_events(events, {
            "provider": "OEM A",
            "site": "Site 1",
            "state": "State 1",
            "loc_no": "WTG-1",
        })

        self.assertEqual(filtered["loc_no"].tolist(), ["WTG-1"])

    def test_unknown_filter_includes_blank_and_missing_column_values(self):
        events = pd.DataFrame([
            {"provider": None, "loc_no": "WTG-1"},
            {"provider": "", "loc_no": "WTG-2"},
            {"provider": "OEM A", "loc_no": "WTG-3"},
        ])

        filtered = filter_recurrence_events(events, {"provider": "__missing__"})

        self.assertEqual(filtered["loc_no"].tolist(), ["WTG-1", "WTG-2"])
        self.assertEqual(
            filter_recurrence_events(
                events.drop(columns=["provider"]),
                {"state": "__missing__"},
            )["loc_no"].tolist(),
            ["WTG-1", "WTG-2", "WTG-3"],
        )


class PredictiveAnalysisTests(SimpleTestCase):
    def test_training_labels_are_component_specific_and_use_inclusive_30_day_limit(self):
        events = pd.DataFrame([
            {
                "asset_id": asset,
                "rds_code": component,
                "gen_date": date,
                "start_time": "10:00:00",
                "duration_hours": 4,
            }
            for asset, component, date in (
                ("WTG-1", "MDK20", "2025-01-01"),
                ("WTG-1", "MDK20", "2025-01-31"),
                ("WTG-1", "MDK20", "2025-03-03"),
                ("WTG-2", "MDK20", "2025-01-02"),
                ("WTG-1", "MDA10", "2025-01-03"),
                ("WTG-3", "UNCATEGORIZED", "2025-05-01"),
            )
        ])

        training_data = build_predictive_training_data(events)

        labels_by_pair = [
            row["target"] for row in training_data["classifier_rows"]
        ]
        self.assertEqual(labels_by_pair, [1, 0, 0, 0, 0])
        self.assertEqual(len(training_data["regression_rows"]), 2)
        self.assertEqual(
            training_data["regression_rows"][0]["next_tbf_days"],
            30,
        )
        self.assertEqual(len(training_data["current_states"]), 3)

    def test_xgboost_models_score_latest_component_states(self):
        events = []
        for asset_number in range(1, 5):
            date = pd.Timestamp("2024-01-01")
            for index in range(8):
                events.append({
                    "loc_no": f"WTG-{asset_number}",
                    "rds_code": "MDK20",
                    "gen_date": date,
                    "duration_hours": 4 if index % 2 else 8,
                })
                date += pd.Timedelta(days=10 if index % 2 == 0 else 45)

        result = analyze_predictive_failures(
            pd.DataFrame(events),
            regression_target="predicted_mttr_hrs",
        )

        self.assertEqual(result["classifier_status"], "Trained")
        self.assertEqual(result["regression_status"], "Trained")
        self.assertEqual(len(result["predictions"]), 4)
        self.assertEqual(
            result["management_kpis"][0]["value"],
            sum(
                prediction["probability"] >= 0.7
                for prediction in result["predictions"]
            ),
        )
        self.assertEqual(result["management_kpis"][3]["value"], "4 / 4")
        self.assertTrue(all(
            0 <= prediction["probability"] <= 1
            and prediction["predicted_value"] >= 0
            for prediction in result["predictions"]
        ))

    def test_predictions_include_provider_from_latest_component_event(self):
        events = pd.DataFrame([
            {
                "loc_no": "WTG-1",
                "rds_code": "MDK20",
                "gen_date": "2025-01-01",
                "provider": "OEM A",
            },
            {
                "loc_no": "WTG-1",
                "rds_code": "MDK20",
                "gen_date": "2025-02-01",
                "provider": "OEM B",
            },
        ])

        result = analyze_predictive_failures(events)

        self.assertEqual(len(result["predictions"]), 1)
        self.assertEqual(result["predictions"][0]["provider"], "OEM B")


class SolarBreakdownAnalysisTests(SimpleTestCase):
    def test_collapses_consecutive_faults_and_upgrades_long_unscheduled_episode(self):
        events = pd.DataFrame([
            {
                "gen_date": "2024-07-01",
                "source_table": "user_other_provider_solar_breakdowndata",
                "provider": "Provider B",
                "parent_site": "Z-17",
                "sub_asset_id": "Z-17_INV-01",
                "loc_no": "Z-17_INV-01",
                "rds_code": "MSA11",
                "event_category": "UNSCHEDULED",
                "breakdown_remarks": "Inverter-01 IGBT failure From 09:00 to 10:00",
                "capacity_weighted_hrs": 1.0,
                "actual_equipment_hrs": 6.0,
            },
            {
                "gen_date": "2024-07-02",
                "source_table": "user_provider_solar_breakdowndata",
                "provider": "Provider A",
                "parent_site": "Z-17",
                "sub_asset_id": "Z-17_INV-01",
                "loc_no": "Z-17_INV-01",
                "rds_code": "MSA11",
                "event_category": "UNSCHEDULED",
                "breakdown_remarks": "Inverter-01 IGBT failure From 11:00 to 12:00",
                "capacity_weighted_hrs": 2.0,
                "actual_equipment_hrs": 6.0,
            },
            {
                "gen_date": "2024-07-04",
                "source_table": "user_provider_solar_breakdowndata",
                "provider": "Provider A",
                "parent_site": "Z-17",
                "sub_asset_id": "Z-17_INV-01",
                "loc_no": "Z-17_INV-01",
                "rds_code": "MSA11",
                "event_category": "UNSCHEDULED",
                "breakdown_remarks": "Inverter-01 IGBT failure",
                "capacity_weighted_hrs": 1.0,
                "actual_equipment_hrs": 2.0,
            },
        ])

        episodes = build_solar_breakdown_episodes(events)

        self.assertEqual(len(episodes), 2)
        self.assertEqual(episodes.loc[0, "outage_days"], 2)
        self.assertEqual(episodes.loc[0, "capacity_weighted_hrs"], 3.0)
        self.assertEqual(episodes.loc[0, "actual_equipment_hrs"], 12.0)
        self.assertEqual(episodes.loc[0, "event_category"], "FORCED_MAJOR")
        self.assertEqual(episodes.loc[1, "outage_days"], 1)

    def test_irradiance_adjusted_loss_and_forced_major_penalty(self):
        events = pd.DataFrame([{
            "gen_date": "2024-05-06",
            "source_table": "user_provider_solar_breakdowndata",
            "provider": "Provider A",
            "parent_site": "Z-17",
            "sub_asset_id": "Z-17_INV-01",
            "loc_no": "Z-17_INV-01",
            "rds_code": "MSA11",
            "event_category": "UNSCHEDULED",
            "breakdown_remarks": "Inverter IGBT failure",
            "capacity_weighted_hrs": 2.0,
            "actual_equipment_hrs": 13.0,
        }])
        episodes = build_solar_breakdown_episodes(events)
        generation = pd.DataFrame([
            {
                "date": "2024-05-01",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 1300,
                "plant_availability": 1.0,
                "weather_condition": "Good Irradiation",
            },
            {
                "date": "2024-05-06",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 650,
                "plant_availability": 0.5,
                "weather_condition": "Good Irradiation",
            },
        ])

        result = calculate_solar_financial_exposure(episodes, generation)

        self.assertEqual(result.loc[0, "event_category"], "FORCED_MAJOR")
        self.assertEqual(result.loc[0, "expected_hourly_kw"], 100)
        self.assertEqual(result.loc[0, "estimated_gen_loss_kwh"], 200)
        self.assertEqual(result.loc[0, "estimated_gen_loss_mwh"], 0.2)
        self.assertEqual(result.loc[0, "revenue_loss_inr"], 800)
        self.assertEqual(result.loc[0, "dsm_grid_penalty_inr"], 200)

    def test_financial_rules_only_charge_unscheduled_and_forced_major_events(self):
        events = pd.DataFrame([
            {
                "gen_date": "2024-05-06",
                "source_table": "user_provider_solar_breakdowndata",
                "provider": "Provider A",
                "parent_site": "Z-17",
                "sub_asset_id": f"Z-17_INV-{index:02d}",
                "loc_no": f"Z-17_INV-{index:02d}",
                "rds_code": "MSA11",
                "event_category": category,
                "breakdown_remarks": f"Inverter-{index:02d} IGBT failure",
                "capacity_weighted_hrs": 1.0,
                "actual_equipment_hrs": 1.0,
            }
            for index, category in enumerate(
                ("UNSCHEDULED", "FORCED_MAJOR", "SCHEDULED", "EXTERNAL_FORCE_MAJEURE"),
                start=1,
            )
        ])
        generation = pd.DataFrame([
            {
                "date": "2024-05-01",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 1300,
                "plant_availability": 1.0,
                "weather_condition": "Good Irradiation",
            },
            {
                "date": "2024-05-06",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 650,
                "plant_availability": 0.5,
                "weather_condition": "Good Irradiation",
            },
        ])

        result = calculate_solar_financial_exposure(
            build_solar_breakdown_episodes(events),
            generation,
        ).set_index("event_category")

        self.assertEqual(result.loc["UNSCHEDULED", "revenue_loss_inr"], 400)
        self.assertEqual(result.loc["FORCED_MAJOR", "revenue_loss_inr"], 400)
        self.assertEqual(result.loc["FORCED_MAJOR", "dsm_grid_penalty_inr"], 100)
        self.assertEqual(result.loc["SCHEDULED", "revenue_loss_inr"], 0)
        self.assertEqual(result.loc["SCHEDULED", "dsm_grid_penalty_inr"], 0)
        self.assertEqual(
            result.loc["EXTERNAL_FORCE_MAJEURE", "revenue_loss_inr"],
            0,
        )
        self.assertEqual(
            result.loc["EXTERNAL_FORCE_MAJEURE", "dsm_grid_penalty_inr"],
            0,
        )

    def test_creates_solar_work_order_with_risk_and_component_action(self):
        episodes = pd.DataFrame([{
            "gen_date": "2024-05-06",
            "loc_no": "Z-17_INV-01",
            "provider": "Provider A",
            "rds_code": "MSA11",
            "standard_component": "IGBT Stack & Gate Driver Board",
            "actual_equipment_hrs": 12,
            "failures_last_30d": 2,
            "failures_last_90d": 3,
        }])
        predictions = [{
            "asset": "Z-17_INV-01",
            "provider": "Provider A",
            "rds_code": "MSA11",
            "probability": 0.5,
            "date": "2024-05-06",
        }]

        work_orders = build_solar_prescriptions(episodes, predictions)

        self.assertEqual(len(work_orders), 1)
        self.assertEqual(work_orders[0]["risk_index"], 69)
        self.assertIn("IGBT", work_orders[0]["recommendation"])
        self.assertEqual(work_orders[0]["last_event_date"], pd.Timestamp("2024-05-06").date())


class SolarDashboardPipelineIntegrationTests(SimpleTestCase):
    def test_solar_prescriptive_flow_collapses_scores_and_saves_work_orders(self):
        breakdown_table = "test_user_provider_solar_breakdowndata"
        generation_table = "test_user_provider_solar"
        breakdown_rows = pd.DataFrame([{
            "gen_date": "2024-05-06",
            "loc_no": "Z-17_INV-01",
            "breakdown_remarks": "Inverter-01 IGBT failure",
            "provider": "Provider A",
            "site": "Solar Plant",
            "parent_site": "Z-17",
            "sub_asset_id": "Z-17_INV-01",
            "rds_code": "MSA11",
            "standard_component": "IGBT Stack & Gate Driver Board",
            "event_category": "UNSCHEDULED",
            "duration_hrs": 2.0,
            "capacity_weighted_hrs": 2.0,
            "actual_equipment_hrs": 13.0,
        }])
        generation_history = pd.DataFrame([
            {
                "date": "2024-05-01",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 1300,
                "plant_availability": 1.0,
                "weather_condition": "Good Irradiation",
            },
            {
                "date": "2024-05-06",
                "site": "Solar Plant",
                "location": "Z-17",
                "daily_generation": 650,
                "plant_availability": 0.5,
                "weather_condition": "Good Irradiation",
            },
        ])
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value.fetchall.return_value = [
            (breakdown_table,),
            (generation_table,),
        ]
        request = RequestFactory().get(
            "/prescriptive-analysis/",
            {"energy_type": "solar"},
        )
        request.user = SimpleNamespace(username="test_user")
        response = object()
        prediction_result = {
            "predictions": [{
                "asset": "Z-17_INV-01",
                "provider": "Provider A",
                "rds_code": "MSA11",
                "probability": 0.6,
                "date": "2024-05-06",
            }],
            "classifier_status": "No data",
        }

        with patch(
            "customer_dashboard.views.connection",
            SimpleNamespace(cursor=MagicMock(return_value=cursor_context)),
        ), patch(
            "customer_dashboard.views._latest_breakdown_table",
            return_value=breakdown_table,
        ), patch(
            "customer_dashboard.views._load_breakdown_analysis_table",
            return_value=(breakdown_rows, set()),
        ), patch(
            "customer_dashboard.views._load_solar_generation_history",
            return_value=generation_history,
        ), patch(
            "customer_dashboard.views._predictive_analysis_cache_key",
            return_value="solar-cache",
        ), patch(
            "customer_dashboard.views.cache.get",
            return_value=None,
        ), patch(
            "customer_dashboard.views.cache.set",
        ), patch(
            "customer_dashboard.views.PrescriptiveWorkOrder.objects.update_or_create",
        ) as work_order_upsert, patch(
            "customer_dashboard.views.analyze_predictive_failures",
            return_value=prediction_result,
        ) as analyze, patch(
            "customer_dashboard.views.render",
            return_value=response,
        ) as render:
            result = _breakdown_analysis(
                request,
                default_btype="prescriptive",
            )

        self.assertIs(result, response)
        analyzed_events = analyze.call_args.args[0]
        self.assertEqual(len(analyzed_events), 1)
        self.assertEqual(
            analyzed_events.iloc[0]["event_category"],
            "FORCED_MAJOR",
        )
        self.assertEqual(
            analyzed_events.iloc[0]["estimated_gen_loss_kwh"],
            200.0,
        )
        self.assertEqual(analyzed_events.iloc[0]["failures_last_30d"], 1)
        self.assertEqual(work_order_upsert.call_count, 1)
        self.assertEqual(
            work_order_upsert.call_args.kwargs["defaults"]["risk_index"],
            58,
        )
        self.assertEqual(
            render.call_args.args[2]["work_orders"][0]["recommendation"],
            prediction_result["predictions"][0]["recommendation"],
        )

class PredictiveAnalysisCacheKeyTests(SimpleTestCase):
    @patch("customer_dashboard.views.UploadMetadata.objects.filter")
    @patch("accounts.models.BreakdownClassificationJob.objects.filter")
    def test_cache_key_tracks_uploads_classification_and_target(
        self,
        classification_filter,
        upload_filter,
    ):
        upload_filter.return_value.order_by.return_value.values_list.return_value = [
            ("user_breakdowndata", "2026-01-01 10:00:00"),
        ]
        classification_filter.return_value.aggregate.return_value = {
            "latest": "2026-01-01 10:05:00",
        }

        key = _predictive_analysis_cache_key(
            "user",
            ["user_breakdowndata"],
            "next_tbf_days",
        )
        self.assertEqual(
            key,
            _predictive_analysis_cache_key(
                "user",
                ["user_breakdowndata"],
                "next_tbf_days",
            ),
        )

        upload_filter.return_value.order_by.return_value.values_list.return_value = [
            ("user_breakdowndata", "2026-01-01 10:10:00"),
        ]
        self.assertNotEqual(
            key,
            _predictive_analysis_cache_key(
                "user",
                ["user_breakdowndata"],
                "next_tbf_days",
            ),
        )

        upload_filter.return_value.order_by.return_value.values_list.return_value = [
            ("user_breakdowndata", "2026-01-01 10:00:00"),
        ]
        classification_filter.return_value.aggregate.return_value = {
            "latest": "2026-01-01 10:15:00",
        }
        self.assertNotEqual(
            key,
            _predictive_analysis_cache_key(
                "user",
                ["user_breakdowndata"],
                "next_tbf_days",
            ),
        )
        self.assertNotEqual(
            key,
            _predictive_analysis_cache_key(
                "user",
                ["user_breakdowndata"],
                "predicted_mttr_hrs",
            ),
        )
        self.assertNotEqual(
            key,
            _predictive_analysis_cache_key(
                "user",
                ["user_breakdowndata"],
                "next_tbf_days",
                energy_type="solar",
            ),
        )

    @patch("customer_dashboard.views.UploadMetadata.objects.filter")
    @patch("accounts.models.BreakdownClassificationJob.objects.filter")
    def test_recurrence_cache_key_includes_selected_filters(
        self,
        classification_filter,
        upload_filter,
    ):
        upload_filter.return_value.order_by.return_value.values_list.return_value = [
            ("user_provider_wind_breakdowndata", "2026-01-01 10:00:00"),
        ]
        classification_filter.return_value.aggregate.return_value = {
            "latest": "2026-01-01 10:05:00",
        }

        provider_key = _recurrence_analysis_cache_key(
            "user",
            ["user_provider_wind_breakdowndata"],
            {"provider": "OEM A", "site": ""},
        )
        site_key = _recurrence_analysis_cache_key(
            "user",
            ["user_provider_wind_breakdowndata"],
            {"provider": "", "site": "Site 1"},
        )

        self.assertNotEqual(provider_key, site_key)
        self.assertTrue(provider_key.startswith("recurrence-analysis:"))

    @patch("customer_dashboard.views.analyze_predictive_failures")
    @patch("customer_dashboard.views._load_breakdown_analysis_table")
    @patch("customer_dashboard.views._predictive_analysis_cache_key")
    @patch("customer_dashboard.views.cache.get")
    @patch("customer_dashboard.views.render")
    @patch("customer_dashboard.views._latest_breakdown_table")
    def test_prescriptive_cache_hit_skips_table_loading_and_model_training(
        self,
        latest_table,
        render,
        cache_get,
        cache_key,
        load_table,
        analyze,
    ):
        table_name = "test_user_provider_wind_breakdowndata"
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value.fetchall.return_value = [
            (table_name,),
        ]
        latest_table.return_value = table_name
        cache_key.return_value = "cached-analysis-key"
        cached_analysis = {
            "predictions": [{"asset": "WTG-1"}],
            "classifier_status": "Trained",
        }
        cache_get.return_value = cached_analysis
        response = object()
        render.return_value = response
        request = RequestFactory().get(
            "/prescriptive-analysis/",
            {"target": "next_tbf_days"},
        )
        request.user = SimpleNamespace(username="test_user")

        with patch(
            "customer_dashboard.views.connection",
            SimpleNamespace(cursor=MagicMock(return_value=cursor_context)),
        ):
            result = _breakdown_analysis(
                request,
                default_btype="prescriptive",
            )

        self.assertIs(result, response)
        load_table.assert_not_called()
        analyze.assert_not_called()
        render.assert_called_once()
        self.assertEqual(render.call_args.args[1], "prescriptive_analysis.html")
        self.assertEqual(
            render.call_args.args[2]["predictions"],
            cached_analysis["predictions"],
        )

    @patch("customer_dashboard.views._load_breakdown_analysis_table")
    @patch("customer_dashboard.views._recurrence_analysis_cache_key")
    @patch("customer_dashboard.views.cache.get")
    @patch("customer_dashboard.views.render")
    @patch("customer_dashboard.views._latest_breakdown_table")
    def test_recurrence_cache_hit_skips_table_loading(
        self,
        latest_table,
        render,
        cache_get,
        cache_key,
        load_table,
    ):
        table_name = "test_user_provider_wind_breakdowndata"
        cursor_context = MagicMock()
        cursor_context.__enter__.return_value.fetchall.return_value = [
            (table_name,),
        ]
        latest_table.return_value = table_name
        cache_key.return_value = "cached-recurrence-key"
        cached_context = {
            "alerts": [{"machine": "WTG-1"}],
            "chart_data": {"WTG-1": 1},
            "btype": "recurrence",
        }
        cache_get.return_value = cached_context
        response = object()
        render.return_value = response
        request = RequestFactory().get(
            "/recurrence-risk/",
            {"provider": "OEM A"},
        )
        request.user = SimpleNamespace(username="test_user")
        request.session = {}

        with patch(
            "customer_dashboard.views.connection",
            SimpleNamespace(cursor=MagicMock(return_value=cursor_context)),
        ):
            result = _breakdown_analysis(request, recurrence_only=True)

        self.assertIs(result, response)
        load_table.assert_not_called()
        self.assertEqual(request.session["bd_alerts"], cached_context["alerts"])
        self.assertEqual(render.call_args.args[2], cached_context)


class BreakdownDashboardSchemaTests(SimpleTestCase):
    def test_selects_canonical_and_legacy_user_tables(self):
        tables = [
            "test_user_provider_wind_breakdowndata",
            "test_user_wind",
            "other_user_provider_wind_breakdowndata",
            "test_user_provider_solar",
        ]

        self.assertEqual(
            _user_breakdown_tables(tables, "test_user"),
            [
                "test_user_provider_wind_breakdowndata",
                "test_user_wind",
            ],
        )

    def test_selects_all_user_tables_for_only_the_requested_energy_type(self):
        tables = [
            "test_user_provider_a_wind_breakdowndata",
            "test_user_provider_b_wind_breakdowndata",
            "test_user_provider_solar_breakdowndata",
            "other_user_provider_wind_breakdowndata",
        ]

        self.assertEqual(
            _user_breakdown_tables_for_energy_type(tables, "test_user", "wind"),
            [
                "test_user_provider_a_wind_breakdowndata",
                "test_user_provider_b_wind_breakdowndata",
            ],
        )

    def test_wind_only_views_exclude_solar_breakdown_tables(self):
        tables = [
            "test_user_provider_wind_breakdowndata",
            "test_user_provider_solar_breakdowndata",
            "test_user_wind",
        ]

        self.assertEqual(
            _user_wind_breakdown_tables(tables, "test_user"),
            [
                "test_user_provider_wind_breakdowndata",
                "test_user_wind",
            ],
        )

    def test_resolves_canonical_breakdown_columns_case_insensitively(self):
        columns = [
            "GEN_DATE",
            "LOC_NO",
            "DURATION_HRS",
            "BREAKDOWN_REMARKS",
            "PROVIDER",
            "UPLOADED_BY",
        ]

        self.assertEqual(_breakdown_column(columns, "gen_date", "date"), "GEN_DATE")
        self.assertEqual(
            _breakdown_column(columns, "duration_hrs", "breakdown_hours"),
            "DURATION_HRS",
        )
        self.assertEqual(
            _breakdown_column(columns, "breakdown_remarks", "remarks"),
            "BREAKDOWN_REMARKS",
        )
        self.assertEqual(
            _breakdown_column(columns, "uploaded_by", "uploader"),
            "UPLOADED_BY",
        )

    def test_duration_hours_parse_as_numeric_hours(self):
        self.assertEqual(parse_time_to_hours("2.5"), 2.5)

    def test_missing_duration_can_be_derived_from_start_and_end(self):
        self.assertEqual(
            _duration_hours_from_bounds(
                pd.Timestamp("2025-01-01 10:00"),
                pd.Timestamp("2025-01-01 12:30"),
            ),
            2.5,
        )

    def test_open_breakdown_duration_is_measured_until_now(self):
        started = pd.Timestamp("2025-01-01 10:00", tz="Asia/Kolkata")
        now = pd.Timestamp("2025-01-08 10:00", tz="Asia/Kolkata").to_pydatetime()

        with patch("django.utils.timezone.now", return_value=now):
            duration = _duration_hours_until_now(started)

        self.assertEqual(duration, 168)


class BreakdownHoursDashboardDataTests(SimpleTestCase):
    def test_builds_template_datasets_and_summary_from_breakdown_totals(self):
        context = _build_breakdown_hours_dashboard_data(
            {"WTG-2": 1.25, "WTG-1": 10},
            {"WTG-2": 1, "WTG-1": 2},
            {"WTG-1": "OEM A"},
            {"2025-01": 4, "2025-03": 7},
            {"Gearbox": 8, "Generator": 3},
        )

        self.assertEqual(
            json.loads(context["all_wtgs_json"]),
            [
                {"wtg": "WTG-1", "hours": 10},
                {"wtg": "WTG-2", "hours": 1.25},
            ],
        )
        self.assertEqual(context["kpi_total_hrs"], 11.25)
        self.assertEqual(context["kpi_worst_wtg"], "WTG-1")
        self.assertEqual(context["kpi_total_incidents"], 3)
        self.assertEqual(context["kpi_total_wtgs"], 2)
        self.assertEqual(context["kpi_top_cause"], "Gearbox")
        self.assertEqual(context["kpi_top_cause_hrs"], 8)
        self.assertEqual(context["kpi_avg_trip_dur"], 3.75)
        self.assertEqual(context["table_data"][0]["oem"], "OEM A")
        self.assertEqual(context["table_data"][0]["avg_incident_dur"], 5)
        self.assertEqual(
            json.loads(context["top_causes_json"]),
            [
                {"cause": "Gearbox", "hours": 8},
                {"cause": "Generator", "hours": 3},
            ],
        )
        monthly_categories = json.loads(context["monthly_cats_json"])
        monthly_values = json.loads(context["monthly_bd_json"])
        self.assertEqual(len(monthly_categories), 12)
        self.assertEqual(monthly_categories[-1], "Mar 2025")
        self.assertEqual(monthly_values[-3:], [4, 0, 7])

    def test_empty_data_produces_safe_zero_kpis_and_empty_chart_datasets(self):
        context = _build_breakdown_hours_dashboard_data({}, {}, {}, {}, {})

        self.assertEqual(context["kpi_total_hrs"], 0)
        self.assertEqual(context["kpi_worst_wtg"], "N/A")
        self.assertEqual(context["kpi_avg_hrs"], 0)
        self.assertEqual(json.loads(context["all_wtgs_json"]), [])
        self.assertEqual(json.loads(context["monthly_cats_json"]), [])
        self.assertEqual(json.loads(context["top_causes_json"]), [])

    def test_canonical_overall_breakdown_populates_template_datasets(self):
        class Cursor:
            query = ""

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def execute(self, query, params=None):
                self.query = query

            def fetchall(self):
                query = self.query.lstrip()
                if query.startswith("SHOW COLUMNS"):
                    return [
                        ("loc_no",),
                        ("gen_date",),
                        ("duration_hrs",),
                        ("provider",),
                        ("system_name",),
                        ("standard_component",),
                    ]
                if query.startswith("SELECT `loc_no`, SUM("):
                    return [("WTG-1", 6, 2, "OEM A")]
                if query.startswith("SELECT DATE_FORMAT"):
                    return [("2025-03", 6)]
                if query.startswith("SELECT COALESCE"):
                    return [("Mechanical / Gearbox", 6)]
                if "SELECT DISTINCT `provider`" in self.query:
                    return [("OEM A",)]
                if "SELECT DISTINCT `loc_no`" in self.query:
                    return [("WTG-1",)]
                return []

        request = RequestFactory().get(
            "/customer/dashboard_breakdown",
            {"provider": "OEM A", "wtg": "WTG-1", "date_from": "2025-03-01"},
        )
        with patch(
            "customer_dashboard.views.connection",
            SimpleNamespace(cursor=Cursor),
        ):
            context = _canonical_overall_breakdown_context(
                request,
                ["test_user_provider_wind_breakdowndata"],
            )

        self.assertEqual(context["kpi_total_hrs"], 6)
        self.assertEqual(context["kpi_top_cause"], "Mechanical / Gearbox")
        self.assertEqual(context["selected_providers"], ["OEM A"])
        self.assertEqual(context["selected_wtgs"], ["WTG-1"])
        self.assertEqual(json.loads(context["all_wtgs_json"]), [
            {"wtg": "WTG-1", "hours": 6},
        ])
