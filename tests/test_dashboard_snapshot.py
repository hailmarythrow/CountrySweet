import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import pandas as pd

from utils.dashboard_snapshot import (
    SnapshotValidationError,
    SnapshotSource,
    _collections,
    _decoded_chunk_rows,
    _encoded_chunk_payload,
    _frame_records,
    _publication_activity_from_document,
    _publication_activity_payload,
    _has_verified_publication_identity,
    _records_checksum,
    _restore_snapshot_cached,
    private_snapshot_namespace,
    publish_private_dashboard_snapshot,
    restore_dashboard_snapshot,
)
from utils.excel_loader import (
    WorkbookReport,
    _parse_current_week,
    _period_label,
    build_shared_inventory_dataset,
)
from utils.charts import dimension_bar


class DashboardSnapshotEncodingTests(unittest.TestCase):
    def test_compressed_chunk_round_trips_and_legacy_rows_still_read(self):
        rows = [{"product": "Japanese", "stored_lbs": 123.0}] * 50
        payload, stored_bytes = _encoded_chunk_payload(rows)
        self.assertGreater(stored_bytes, 0)
        self.assertEqual(_decoded_chunk_rows(payload), rows)
        self.assertEqual(_decoded_chunk_rows({"rows": rows}), rows)

    def test_private_namespace_is_uid_scoped_and_opaque(self):
        first = private_snapshot_namespace("admin-uid-1")
        second = private_snapshot_namespace("admin-uid-2")
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith("bako_sweet_private_"))
        self.assertNotIn("admin-uid-1", first)

    def test_private_publish_requires_matching_verified_owner_uid(self):
        report = WorkbookReport(
            available_sheets=[], preferred_sheet="", frames={}, sheet_status={}, warnings=[],
            semantic_sheets={},
        )
        source = SnapshotSource(
            workbook_id="private", filename="private.xlsx", source_version="v1", source_checksum="checksum",
            publisher_uid="uid-a", publisher_display_name="Admin", publisher_email="admin@example.test", publisher_role="admin",
        )
        with self.assertRaises(SnapshotValidationError):
            publish_private_dashboard_snapshot(report, source, owner_uid="uid-b")

    def test_private_publish_uses_only_uid_namespace_and_not_shared_namespace(self):
        report = WorkbookReport(
            available_sheets=[], preferred_sheet="", frames={}, sheet_status={}, warnings=[],
            semantic_sheets={},
        )
        source = SnapshotSource(
            workbook_id="private", filename="private.xlsx", source_version="v1", source_checksum="checksum",
            publisher_uid="uid-a", publisher_display_name="Admin", publisher_email="admin@example.test", publisher_role="admin",
        )
        with patch("utils.dashboard_snapshot.publish_dashboard_snapshot", return_value="private-snapshot") as publish:
            result = publish_private_dashboard_snapshot(report, source, owner_uid="uid-a", client=object())
        self.assertEqual(result, "private-snapshot")
        self.assertEqual(publish.call_args.kwargs["namespace"], private_snapshot_namespace("uid-a"))
        self.assertNotEqual(publish.call_args.kwargs["namespace"], "bako_sweet_dev")


class SharedInventoryDatasetTests(unittest.TestCase):
    @staticmethod
    def _report(current, forecast):
        return WorkbookReport(
            available_sheets=["Current Week Model", "Forecasted Inventory Levels"],
            preferred_sheet="Current Week Model",
            frames={"Current Week Model": current, "Forecasted Inventory Levels": forecast},
            sheet_status={},
            warnings=[],
            semantic_sheets={"inventory": "Current Week Model", "inventory_timeline": "Forecasted Inventory Levels"},
        )

    def test_missing_current_inventory_falls_back_to_latest_actual_without_duplication(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [pd.NA], "year": [2026], "week": [47],
            "reporting_date": [pd.Timestamp("2026-11-16")],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Org. Japanese Small"],
            "variety": ["Covington", "Japanese"], "classification": ["Conventional", "Organic"],
            "size": ["Jumbo", "Small"], "stored_lbs": [697104, 1246158],
            "inventory_state": ["Actual", "Actual"], "year": [2026, 2026], "week": [47, 47],
            "reporting_date": [pd.Timestamp("2026-11-16"), pd.Timestamp("2026-11-16")],
        })
        shared, diagnostics = build_shared_inventory_dataset(self._report(current, forecast))
        self.assertEqual(len(shared), 2)
        self.assertEqual(float(shared["stored_lbs"].sum()), 1943262.0)
        self.assertTrue(diagnostics["used_forecast_fallback"])
        self.assertIn("inventory_quantity", shared)
        self.assertTrue((shared["metric_type"] == "stored_inventory").all())

    def test_current_week_parser_reads_inventory_and_period_columns(self):
        rows = [[None] * 34 for _ in range(60)]
        rows[5][7] = 46
        rows[6][7] = 2026
        row = rows[12]
        row[5] = "Conv. CovingtonJumbo"  # F: product
        row[6] = "Conv. Covington"       # G: variety
        row[7] = "Jumbo"                 # H: size
        rows[11][8] = "Plan LBs"          # I: current-week plan
        row[8] = 1234                    # I: plan lbs
        row[20] = 987.5                  # U: total CM
        row[24] = 5000                   # Y: starting inventory
        row[29] = 6000                   # AD: inventory
        for index in range(30, 34):
            rows[11][index] = "Plan LBs"     # AF:AI: following four weeks
        row[30:34] = [100, 200, 300, 400]  # AF:AI: following four weeks
        frame = _parse_current_week(rows, 2026, pd.Timestamp("2026-11-09"))
        self.assertEqual(frame.iloc[0]["product"], "Conv. CovingtonJumbo")
        self.assertEqual(float(frame.iloc[0]["stored_lbs"]), 6000.0)
        self.assertEqual(float(frame.iloc[0]["starting_inventory_lbs"]), 5000.0)
        self.assertEqual(float(frame.iloc[0]["planned_sales_lbs"]), 1234.0)
        self.assertEqual(float(frame.iloc[0]["contribution_margin"]), 987.5)
        self.assertEqual(float(frame.iloc[0]["upcoming_demand_lbs"]), 1000.0)
        self.assertEqual(int(frame.iloc[0]["year"]), 2026)
        self.assertEqual(int(frame.iloc[0]["week"]), 46)

    def test_current_week_parser_supports_original_left_shifted_layout(self):
        rows = [[None] * 34 for _ in range(60)]
        rows[5][5] = "Week"
        rows[5][6] = 40
        rows[11][4] = "Lookup"              # E: product
        rows[11][5] = "Variety ID"          # F: variety
        rows[11][6] = "Size ID"             # G: size
        rows[11][7] = "Plan LBs"            # H: plan
        rows[11][19] = "Total CM"           # T: total CM
        rows[11][23] = "Starting Inventory"  # X: starting inventory
        rows[11][28] = "Inventory"          # AC: stored inventory
        for index in range(30, 34):
            rows[11][index] = "Plan LBs"     # AE:AH: next four weeks
        row = rows[12]
        row[4] = "Conv. CovingtonJumbo"
        row[5] = "Conv. Covington"
        row[6] = "Jumbo"
        row[7] = 106000
        row[19] = 1234.5
        row[23] = 650385
        row[28] = 650385
        row[30:34] = [96000, 72000, 128000, 260000]
        frame = _parse_current_week(rows, 2026, pd.Timestamp("2026-09-28"))
        self.assertEqual(frame.iloc[0]["product"], "Conv. CovingtonJumbo")
        self.assertEqual(float(frame.iloc[0]["stored_lbs"]), 650385.0)
        self.assertEqual(float(frame.iloc[0]["starting_inventory_lbs"]), 650385.0)
        self.assertEqual(float(frame.iloc[0]["planned_sales_lbs"]), 106000.0)
        self.assertEqual(int(frame.iloc[0]["year"]), 2026)
        self.assertEqual(int(frame.iloc[0]["week"]), 40)
        self.assertEqual(float(frame.iloc[0]["upcoming_demand_lbs"]), 556000.0)
        self.assertEqual(float(frame.iloc[0]["contribution_margin"]), 1234.5)

    def test_different_actual_period_is_not_presented_as_current_fallback(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [1000], "year": [2026], "week": [46],
            "reporting_date": [pd.Timestamp("2026-11-09")],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [2000], "inventory_state": ["Actual"], "year": [2026], "week": [47],
            "reporting_date": [pd.Timestamp("2026-11-16")],
        })
        shared, diagnostics = build_shared_inventory_dataset(self._report(current, forecast))
        self.assertEqual(float(shared.iloc[0]["stored_lbs"]), 1000.0)
        self.assertFalse(diagnostics["used_forecast_fallback"])
        self.assertEqual(diagnostics["current_period"], "2026 W46")
        self.assertEqual(diagnostics["actual_period"], "2026 W47")
        self.assertEqual(diagnostics["selected_period"], "2026 W46")

    def test_current_values_are_preferred_and_missing_rows_are_filled_from_matching_actual_period(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [697104], "year": [2026], "week": [47],
            "reporting_date": [pd.Timestamp("2026-11-16")],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Org. Japanese Small"],
            "variety": ["Covington", "Japanese"], "classification": ["Conventional", "Organic"],
            "size": ["Jumbo", "Small"], "stored_lbs": [697104, 1246158],
            "inventory_state": ["Actual", "Actual"], "year": [2026, 2026], "week": [47, 47],
            "reporting_date": [pd.Timestamp("2026-11-16"), pd.Timestamp("2026-11-16")],
        })
        shared, diagnostics = build_shared_inventory_dataset(self._report(current, forecast))
        self.assertEqual(len(shared), 2)
        self.assertEqual(float(shared["stored_lbs"].sum()), 1943262.0)
        self.assertFalse(diagnostics["used_forecast_fallback"])
        self.assertEqual(diagnostics["filled_from_forecast"], 1)

    def test_current_week_metrics_survive_compatible_actual_inventory_fallback(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"],
            "classification": ["Conventional"], "size": ["Jumbo"],
            # The inventory formula is unavailable, but the workbook still
            # contains valid Current Week Model financial/planning fields.
            "stored_lbs": [pd.NA], "contribution_margin": [12345.5],
            "upcoming_demand_lbs": [67890], "year": [2026], "week": [46],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"],
            "classification": ["Conventional"], "size": ["Jumbo"],
            "stored_lbs": [2000], "inventory_state": ["Actual"],
            "year": [2026], "week": [46],
        })
        shared, diagnostics = build_shared_inventory_dataset(self._report(current, forecast))
        self.assertTrue(diagnostics["used_forecast_fallback"])
        self.assertEqual(float(shared["stored_lbs"].sum()), 2000.0)
        self.assertEqual(float(shared["contribution_margin"].sum()), 12345.5)
        self.assertEqual(float(shared["upcoming_demand_lbs"].sum()), 67890.0)
        self.assertEqual(diagnostics["filled_current_week_metrics"], 1)

    def test_current_week_metrics_are_not_mixed_into_a_stale_actual_period(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"],
            "classification": ["Conventional"], "size": ["Jumbo"],
            "stored_lbs": [pd.NA], "contribution_margin": [12345.5],
            "upcoming_demand_lbs": [67890], "year": [2026], "week": [46],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"],
            "classification": ["Conventional"], "size": ["Jumbo"],
            "stored_lbs": [2000], "inventory_state": ["Actual"],
            "year": [2026], "week": [47],
        })
        shared, diagnostics = build_shared_inventory_dataset(self._report(current, forecast))
        self.assertTrue(diagnostics["used_forecast_fallback"])
        self.assertTrue(pd.isna(shared.iloc[0]["contribution_margin"]))
        self.assertTrue(pd.isna(shared.iloc[0]["upcoming_demand_lbs"]))
        self.assertEqual(diagnostics["filled_current_week_metrics"], 0)

    def test_planned_sales_are_filled_only_for_exact_inventory_period_and_identity(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [697104], "forecast_demand_lbs": [pd.NA],
            "planned_sales_lbs": [pd.NA], "year": [2026], "week": [47],
        })
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo"], "variety": ["Covington"], "classification": ["Conventional"],
            "size": ["Jumbo"], "stored_lbs": [697104], "inventory_state": ["Actual"],
            "year": [2026], "week": [47],
        })
        sales = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Conv. Covington Jumbo"], "variety": ["Covington", "Covington"],
            "classification": ["Conventional", "Conventional"], "size": ["Jumbo", "Jumbo"],
            "planned_sales_lbs": [1000, 600], "year": [2026, 2025], "week": [47, 47],
        })
        report = self._report(current, forecast)
        report.frames["Sales by Week"] = sales
        report.semantic_sheets["sales_source"] = "Sales by Week"
        shared, diagnostics = build_shared_inventory_dataset(report)
        self.assertEqual(float(shared.iloc[0]["forecast_demand_lbs"]), 1000.0)
        self.assertEqual(diagnostics["filled_planned_sales"], 1)

    def test_period_label_sorts_valid_and_incomplete_pairs_without_type_error(self):
        frame = pd.DataFrame({
            "year": [2026, 2026, None, 2027],
            "week": [46, None, 47, 1],
        })
        self.assertEqual(_period_label(frame), "2026 W46, 2026 W?, 2027 W1, ? W47")

    def test_incomplete_periods_are_preserved_in_diagnostics(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Org. Japanese Small"],
            "variety": ["Covington", "Japanese"],
            "classification": ["Conventional", "Organic"],
            "size": ["Jumbo", "Small"],
            "stored_lbs": [1000, 2000],
            "year": [2026, None],
            "week": [46, 46],
        })
        report = self._report(current, pd.DataFrame())
        shared, diagnostics = build_shared_inventory_dataset(report)
        self.assertEqual(len(shared), 2)
        self.assertEqual(diagnostics["selected_period"], "2026 W46, ? W46")
        self.assertEqual(diagnostics["period_diagnostics"]["selected"]["missing_year"], 1)
        self.assertEqual(diagnostics["period_diagnostics"]["selected"]["missing_week"], 0)
        self.assertEqual(diagnostics["period_diagnostics"]["selected"]["missing_both"], 0)
        self.assertIn("? W46", diagnostics["period_diagnostics"]["selected"]["incomplete_pairs"])
        self.assertEqual(diagnostics["period_diagnostics"]["selected"]["incomplete_records"][0]["product"], "Org. Japanese Small")
        self.assertTrue(any("Incomplete reporting period metadata" in warning for warning in diagnostics["warnings"]))

    def test_fully_missing_period_fields_are_reported_without_inventing_zero(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Org. Japanese Small"],
            "variety": ["Covington", "Japanese"],
            "classification": ["Conventional", "Organic"],
            "size": ["Jumbo", "Small"],
            "stored_lbs": [1000, 2000],
            "year": [None, None],
            "week": [None, None],
            "reporting_date": [pd.Timestamp("2026-11-16"), pd.Timestamp("2026-11-16")],
        })
        report = self._report(current, pd.DataFrame())
        _, diagnostics = build_shared_inventory_dataset(report)
        selected = diagnostics["period_diagnostics"]["selected"]
        self.assertEqual(diagnostics["selected_period"], "2026-11-16")
        self.assertEqual(selected["missing_both"], 2)
        self.assertTrue(any("Reporting period fields are missing" in warning for warning in diagnostics["warnings"]))

    def test_mixed_actual_and_forecast_rows_select_only_actual_period_for_fallback(self):
        forecast = pd.DataFrame({
            "product": ["Conv. Covington Jumbo", "Conv. Covington Jumbo"],
            "variety": ["Covington", "Covington"],
            "classification": ["Conventional", "Conventional"],
            "size": ["Jumbo", "Jumbo"],
            "stored_lbs": [2000, 3000],
            "inventory_state": ["Actual", "Forecast"],
            "year": [2026, 2026],
            "week": [46, 47],
            "reporting_date": [pd.Timestamp("2026-11-09"), pd.Timestamp("2026-11-16")],
        })
        report = self._report(pd.DataFrame(), forecast)
        shared, diagnostics = build_shared_inventory_dataset(report)
        self.assertEqual(float(shared["stored_lbs"].sum()), 2000.0)
        self.assertEqual(diagnostics["actual_period"], "2026 W46")
        self.assertEqual(diagnostics["selected_period"], "2026 W46")

    def test_malformed_persisted_dimensions_are_repaired_from_product_labels(self):
        current = pd.DataFrame({
            "product": [
                "Conv. CovingtonJumbo",
                "Org. Japanese14oz",
                "Conv. Diane#1",
            ],
            # These emulate the old Firebase normalized fields that shifted
            # product/variety/size values into the wrong dimensions.
            "variety": ["CovingtonJumbo", "Japanese14oz", "Diane#1"],
            "size": ["Conv. Covington", "Org. Japanese", "Conv. Diane"],
            "classification": ["Conventional", "Organic", "Conventional"],
            "stored_lbs": [100, 200, 300],
            "year": [2026, 2026, 2026],
            "week": [46, 46, 46],
            "source_sheet": ["Current Week Model"] * 3,
            "source_row": [13, 14, 15],
            "source_cell": ["AD13", "AD14", "AD15"],
        })
        report = self._report(current, pd.DataFrame())
        shared, diagnostics = build_shared_inventory_dataset(report)
        self.assertEqual(set(shared["variety"]), {"Covington", "Japanese", "Garnet"})
        self.assertEqual(set(shared["size"]), {"Jumbo", "14oz", "#1 Jewel"})
        self.assertEqual(float(shared["stored_lbs"].sum()), 600.0)
        self.assertEqual(diagnostics["dimension_repairs"], {"variety": 3, "size": 3, "classification": 0})

    def test_equivalent_size_spellings_share_one_category(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington10-12 oz", "Org. Covington10-12oz"],
            "variety": ["Covington", "Covington"],
            "size": ["10-12 oz", "10-12oz"],
            "classification": ["Conventional", "Organic"],
            "stored_lbs": [100, 200],
            "year": [2026, 2026],
            "week": [46, 46],
        })
        report = self._report(current, pd.DataFrame())
        shared, _ = build_shared_inventory_dataset(report)
        self.assertEqual(set(shared["size"]), {"10-12oz"})
        self.assertEqual(float(shared["stored_lbs"].sum()), 300.0)

    def test_number_one_aliases_share_canonical_category_and_keep_provenance(self):
        current = pd.DataFrame({
            "product": ["Conv. Covington#1", "Org. Covington#1 Jewel"],
            "variety": ["Covington", "Covington"],
            "size": ["#1", "#1 Jewel"],
            "classification": ["Conventional", "Organic"],
            "stored_lbs": [100, 200],
            "year": [2026, 2026],
            "week": [46, 46],
        })
        report = self._report(current, pd.DataFrame())
        shared, _ = build_shared_inventory_dataset(report)
        self.assertEqual(set(shared["size"]), {"#1 Jewel"})
        self.assertEqual(set(shared["source_size"]), {"#1", "#1 Jewel"})
        self.assertEqual(float(shared["stored_lbs"].sum()), 300.0)

    def test_ambiguous_unknown_dimensions_are_retained_for_diagnostics(self):
        current = pd.DataFrame({
            "product": ["Conv. NewVariety"],
            "variety": ["NewVariety"],
            "size": ["Unmapped size"],
            "classification": ["Conventional"],
            "stored_lbs": [125],
            "year": [2026],
            "week": [46],
        })
        report = self._report(current, pd.DataFrame())
        shared, _ = build_shared_inventory_dataset(report)
        self.assertEqual(shared.iloc[0]["variety"], "NewVariety")
        self.assertEqual(shared.iloc[0]["size"], "Unmapped size")
        self.assertEqual(float(shared["stored_lbs"].sum()), 125.0)

    def test_dimension_bar_returns_no_empty_plotly_axis(self):
        frame = pd.DataFrame({"variety": ["Japanese"], "stored_lbs": [pd.NA]})
        self.assertIsNone(dimension_bar(frame, "variety", "Variety"))

    def test_dimension_bars_group_by_independent_dimension_and_classification(self):
        frame = pd.DataFrame({
            "product": ["Conv. Covington#1", "Conv. CovingtonJumbo", "Org. Covington#1", "Org. Japanese14oz"],
            "variety": ["Covington", "Covington", "Covington", "Japanese"],
            "size": ["#1 Jewel", "Jumbo", "#1 Jewel", "14oz"],
            "classification": ["Conventional", "Conventional", "Organic", "Organic"],
            "stored_lbs": [100, 50, 200, 25],
        })
        variety_chart = dimension_bar(frame, "variety", "Variety")
        size_chart = dimension_bar(frame, "size", "Size")
        self.assertIsNotNone(variety_chart)
        self.assertIsNotNone(size_chart)
        variety_points = {(trace.name, label, float(value)) for trace in variety_chart.data for label, value in zip(trace.y, trace.x)}
        size_points = {(trace.name, label, float(value)) for trace in size_chart.data for label, value in zip(trace.y, trace.x)}
        self.assertEqual(variety_points, {
            ("Conventional", "Covington", 150.0),
            ("Organic", "Covington", 200.0),
            ("Organic", "Japanese", 25.0),
        })
        self.assertEqual(size_points, {
            ("Conventional", "#1 Jewel", 100.0),
            ("Conventional", "Jumbo", 50.0),
            ("Organic", "#1 Jewel", 200.0),
            ("Organic", "14oz", 25.0),
        })
        self.assertEqual(sum(value for _, _, value in variety_points), 375.0)
        self.assertEqual(sum(value for _, _, value in size_points), 375.0)


class DashboardPublicationActivityTests(unittest.TestCase):
    def test_successful_publication_payload_is_idempotent_by_snapshot_id(self):
        published_at = datetime(2026, 11, 12, 16, 9, tzinfo=timezone.utc)
        source = SnapshotSource(
            workbook_id="bako_sweet_dev:checksum",
            filename="Packout Analysis.xlsx",
            source_version="checksum",
            source_checksum="checksum",
            publisher_uid="uid-123",
            publisher_display_name="Julie Ortiz",
            publisher_email="julie@example.com",
            publisher_role="publisher",
        )
        first = _publication_activity_payload("snapshot-001", source, published_at, namespace="bako_sweet_dev")
        second = _publication_activity_payload("snapshot-001", source, published_at, namespace="bako_sweet_dev")
        self.assertEqual(first, second)
        self.assertEqual(first["publication_id"], "snapshot-001")
        self.assertEqual(first["event_type"], "workbook_published")
        self.assertEqual(first["publisher_uid"], "uid-123")
        self.assertEqual(first["publisher_display_name"], "Julie Ortiz")
        self.assertEqual(first["publisher_email"], "julie@example.com")
        self.assertEqual(first["publisher_role"], "publisher")

    def test_activity_uses_verified_email_when_display_name_is_missing(self):
        document = _FakeSnapshot("snapshot-email", {
            "status": "successful",
            "publication_outcome": "successful",
            "snapshot_id": "snapshot-email",
            "published_at": datetime(2026, 11, 12, tzinfo=timezone.utc),
            "source_filename": "synthetic.xlsx",
            "publisher_uid": "uid-email",
            "publisher_email": "publisher@example.test",
            "publisher_role": "publisher",
        })
        record = _publication_activity_from_document(document)
        self.assertIsNotNone(record)
        self.assertEqual(record["publisher_label"], "publisher@example.test")
        self.assertEqual(record["publisher_uid"], "uid-email")

    def test_history_filter_requires_publisher_uid_not_display_name_or_email(self):
        self.assertTrue(_has_verified_publication_identity({"publisher_uid": "uid-123", "publisher_display_name": "Julie Ortiz"}))
        self.assertFalse(_has_verified_publication_identity({"publisher_display_name": "Julie Ortiz", "publisher_email": "julie@example.com"}))
        self.assertFalse(_has_verified_publication_identity({"publisher_uid": ""}))

    def test_activity_normalization_rejects_failed_records_and_preserves_unknown_publisher(self):
        failed = _FakeSnapshot("failed", {"status": "failed", "publication_outcome": "failed"})
        self.assertIsNone(_publication_activity_from_document(failed))
        legacy = _FakeSnapshot("legacy", {
            "status": "complete",
            "publication_outcome": "successful",
            "snapshot_id": "legacy",
            "published_at": datetime(2026, 11, 12, tzinfo=timezone.utc),
            "source_filename": "legacy.xlsx",
        })
        record = _publication_activity_from_document(legacy, legacy_snapshot=True)
        self.assertIsNotNone(record)
        self.assertEqual(record["publisher_label"], "Unknown publisher")
        self.assertEqual(record["source_filename"], "legacy.xlsx")


class _FakeSnapshot:
    def __init__(self, document_id, payload):
        self.id = document_id
        self._payload = payload
        self.exists = payload is not None

    def to_dict(self):
        return dict(self._payload or {})


class _FakeReference:
    def __init__(self, client, collection, document_id):
        self.client = client
        self.collection_name = collection
        self.id = document_id

    def get(self):
        self.client.reads += 1
        return _FakeSnapshot(self.id, self.client.documents.get(self.collection_name, {}).get(self.id))


class _FakeCollection:
    def __init__(self, client, name):
        self.client = client
        self.name = name

    def document(self, document_id):
        return _FakeReference(self.client, self.name, document_id)


class _FakeClient:
    def __init__(self):
        self.documents = {}
        self.reads = 0

    def collection(self, name):
        self.documents.setdefault(name, {})
        return _FakeCollection(self, name)

    def get_all(self, references):
        return [reference.get() for reference in references]


class DashboardSnapshotCacheTests(unittest.TestCase):
    def test_immutable_snapshot_is_reused_by_version_without_rechecking_chunks(self):
        client = _FakeClient()
        namespace = "performance_test"
        snapshot_id = "snapshot-001"
        snapshot_collection, chunk_collection, _ = _collections(namespace)
        client.collection(snapshot_collection)
        client.collection(chunk_collection)
        frame = pd.DataFrame({
            "product": ["Covington Medium"],
            "variety": ["Covington"],
            "classification": ["Organic"],
            "size": ["Medium"],
            "stored_lbs": [1000.0],
            "forecast_demand_lbs": [100.0],
        })
        records = _frame_records(frame)
        encoded, _ = _encoded_chunk_payload(records)
        chunk_id = "snapshot-001__inventory__00000"
        client.documents[chunk_collection][chunk_id] = {
            **encoded,
            "records_checksum": _records_checksum(records),
            "row_count": len(records),
        }
        client.documents[snapshot_collection][snapshot_id] = {
            "snapshot_id": snapshot_id,
            "status": "complete",
            "source_workbook_id": "test-workbook",
            "source_filename": "synthetic.xlsx",
            "source_version": "v1",
            "source_checksum": "checksum-001",
            "validation_status": "validated",
            "published_at": datetime.now(timezone.utc),
            "available_sheets": ["Current Week Model"],
            "preferred_sheet": "Current Week Model",
            "semantic_sheets": {"inventory": "Current Week Model", "inventory_timeline": "Current Week Model"},
            "manifests": [{
                "frame_name": "Current Week Model",
                "columns": list(frame.columns),
                "row_count": len(records),
                "chunk_ids": [chunk_id],
                "records_checksum": _records_checksum(records),
                "datetime_columns": [],
                "diagnostics": {"semantic": "inventory"},
            }],
            "stats": {"frame_count": 1, "chunk_count": 1, "row_count": 1, "payload_bytes": 100},
        }

        _restore_snapshot_cached.clear()
        first = restore_dashboard_snapshot(client=client, namespace=namespace, snapshot_id=snapshot_id)
        reads_after_first = client.reads
        second = restore_dashboard_snapshot(client=client, namespace=namespace, snapshot_id=snapshot_id)

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(first.snapshot_id, second.snapshot_id)
        self.assertEqual(reads_after_first, client.reads)
        self.assertEqual(second.report.frames["Current Week Model"].iloc[0]["stored_lbs"], 1000.0)
        self.assertIn("metadata_read_ms", first.stats)
        self.assertIn("chunk_fetch_ms", first.stats)
        self.assertIn("deserialize_ms", first.stats)


if __name__ == "__main__":
    unittest.main()
