import unittest
from datetime import date

import pandas as pd

from utils.x_blocking import (
    build_comparison,
    build_shortage_radar_cells,
    build_x_blocking_decision,
    current_reporting_period_target,
    radar_hierarchy_dimensions,
    prepare_shortage_radar_rows,
    radar_timeline_key,
    radar_window_bounds,
    selected_radar_context,
    selected_radar_point,
    shortage_radar_figure,
)


def radar_fixture() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "product": "Conv. Covington #1",
                "variety": "Covington",
                "size": "#1",
                "classification": "Conventional",
                "inventory_state": "Forecast",
                "week": 47,
                "year": 2026,
                "reporting_date": "2026-11-23",
                "stored_lbs": -100,
            },
            {
                "product": "Org. Covington #1",
                "variety": "Covington",
                "size": "#1 Jewel",
                "classification": "Organic",
                "inventory_state": "Forecast",
                "week": 47,
                "year": 2026,
                "reporting_date": "2026-11-23",
                "stored_lbs": 150_000,
            },
            {
                "product": "Conv. Japanese Jumbo",
                "variety": "Japanese",
                "size": "Jumbo",
                "classification": "Conventional",
                "inventory_state": "Forecast",
                "week": 47,
                "year": 2026,
                "reporting_date": "2026-11-23",
                "stored_lbs": 500_000,
            },
            {
                "product": "Unclassified row",
                "variety": "Other",
                "size": "Small",
                "classification": "Unknown",
                "inventory_state": "Forecast",
                "week": 47,
                "year": 2026,
                "reporting_date": "2026-11-23",
                "stored_lbs": 999,
            },
            {
                "product": "Conv. Covington #1",
                "variety": "Covington",
                "size": "#1 Jewel",
                "classification": "Conventional",
                "inventory_state": "Forecast",
                "week": 48,
                "year": 2026,
                "reporting_date": "2026-11-30",
                "stored_lbs": 500_000,
            },
        ]
    )


class ShortageRadarTests(unittest.TestCase):
    def test_selected_radar_point_uses_complete_point_after_incomplete_payload(self):
        state = {
            "selection": {
                "points": [
                    {"id": "conventional::Covington::#1 Jewel::forecast::2026|47", "customdata": None},
                    {"customdata": [
                        "conventional::Covington::#1 Jewel",
                        "forecast::2026|47|2026-11-23T00:00:00",
                        "Forecast · Week 47 · Nov 23, 2026",
                        "Covington", "#1 Jewel", "Conventional", -100, "shortage",
                    ]},
                ]
            }
        }
        point = selected_radar_point(state)
        self.assertEqual(point["row_key"], "conventional::Covington::#1 Jewel")
        self.assertEqual(point["period_id"], "forecast::2026|47|2026-11-23T00:00:00")

    def test_selected_radar_point_falls_back_to_stable_id(self):
        state = {
            "selection": {
                "points": [
                    {"id": "organic::Covington::#1 Jewel::forecast::2026|47|2026-11-23T00:00:00"}
                ]
            }
        }
        point = selected_radar_point(state)
        self.assertEqual(point, {
            "row_key": "organic::Covington::#1 Jewel",
            "period_id": "forecast::2026|47|2026-11-23T00:00:00",
        })

    def test_current_reporting_period_uses_workbook_dates(self):
        periods = pd.DataFrame(
            [
                {"selection_key": "forecast::2026|48", "reporting_date": "2026-11-23", "_sort_key": 1},
                {"selection_key": "forecast::2026|49", "reporting_date": "2026-11-30", "_sort_key": 2},
                {"selection_key": "forecast::2026|50", "reporting_date": "2026-12-07", "_sort_key": 3},
            ]
        )
        target = current_reporting_period_target(periods, today=date(2026, 12, 1))
        self.assertEqual(target["index"], 1)
        self.assertEqual(target["status"], "within_workbook")
        self.assertEqual(target["date_source"], "reporting_date")

    def test_current_reporting_period_handles_explicit_week_bounds(self):
        periods = pd.DataFrame(
            [
                {"week_start": "2026-12-28", "week_end": "2027-01-03", "_sort_key": 1},
                {"week_start": "2027-01-04", "week_end": "2027-01-10", "_sort_key": 2},
            ]
        )
        target = current_reporting_period_target(periods, today=date(2027, 1, 5))
        self.assertEqual(target["index"], 1)
        self.assertEqual(target["status"], "within_workbook")
        self.assertEqual(target["date_source"], "week_start+week_end")

    def test_current_reporting_period_before_earliest_and_after_latest(self):
        periods = pd.DataFrame(
            [
                {"reporting_date": "2026-12-07", "_sort_key": 1},
                {"reporting_date": "2026-12-14", "_sort_key": 2},
            ]
        )
        before = current_reporting_period_target(periods, today=date(2026, 12, 1))
        after = current_reporting_period_target(periods, today=date(2026, 12, 20))
        self.assertEqual((before["index"], before["status"]), (0, "before_earliest"))
        self.assertEqual((after["index"], after["status"]), (1, "after_latest"))

    def test_current_reporting_period_missing_dates_is_safe(self):
        periods = pd.DataFrame([{"week": 49}, {"week": 50}])
        target = current_reporting_period_target(periods, today=date(2026, 12, 1))
        self.assertEqual(target["index"], 0)
        self.assertEqual(target["status"], "missing_period_dates")

    def test_current_week_window_centers_target_and_clamps_to_timeline(self):
        periods = pd.DataFrame(
            [
                {"reporting_date": reporting_date, "_sort_key": index}
                for index, reporting_date in enumerate(
                    ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"]
                )
            ]
            + [
                {"reporting_date": "2026-12-21", "_sort_key": 4},
                {"reporting_date": "2026-12-28", "_sort_key": 5},
                {"reporting_date": "2027-01-04", "_sort_key": 6},
                {"reporting_date": "2027-01-11", "_sort_key": 7},
                {"reporting_date": "2027-01-18", "_sort_key": 8},
                {"reporting_date": "2027-01-25", "_sort_key": 9},
                {"reporting_date": "2027-02-01", "_sort_key": 10},
                {"reporting_date": "2027-02-08", "_sort_key": 11},
            ]
        )
        target = current_reporting_period_target(periods, today=date(2026, 12, 30))
        self.assertEqual(target["index"], 5)
        self.assertEqual(target["status"], "within_workbook")
        centered_start = target["index"] - (10 // 2)
        self.assertEqual(radar_window_bounds(len(periods), 10, centered_start), (0, 10, 2, 10))

        late_target = current_reporting_period_target(periods, today=date(2027, 3, 1))
        self.assertEqual(late_target["status"], "after_latest")
        self.assertEqual(radar_window_bounds(len(periods), 10, late_target["index"] - (10 // 2)), (2, 12, 2, 10))

    def test_timeline_key_isolated_by_workbook_version(self):
        self.assertNotEqual(
            radar_timeline_key("original-version", ["actual::40", "forecast::41"]),
            radar_timeline_key("updated-version", ["actual::40", "forecast::41"]),
        )

    def test_radar_window_clamps_final_navigation(self):
        self.assertEqual(radar_window_bounds(25, 10, 0), (0, 10, 15, 10))
        self.assertEqual(radar_window_bounds(25, 10, 10), (10, 20, 15, 10))
        self.assertEqual(radar_window_bounds(25, 10, 20), (15, 25, 15, 10))
        self.assertEqual(radar_window_bounds(25, 10, 999), (15, 25, 15, 10))

    def test_radar_window_handles_short_timelines(self):
        self.assertEqual(radar_window_bounds(6, 10, 4), (0, 6, 0, 6))
        self.assertEqual(radar_window_bounds(0, 10, 4), (0, 0, 0, 0))

    def test_hierarchy_dimensions_are_dynamic_and_independent(self):
        cells = pd.DataFrame(
            [
                {"classification": "Conventional", "variety": "Covington", "size": "#1 Jewel"},
                {"classification": "Conventional", "variety": "Covington", "size": "Jumbo"},
                {"classification": "Organic", "variety": "Covington", "size": "#1 Jewel"},
                {"classification": "Organic", "variety": "Garnet", "size": "Petite"},
            ]
        )
        tree = radar_hierarchy_dimensions(cells)
        self.assertEqual(list(tree), ["Conventional", "Organic"])
        self.assertEqual(tree["Conventional"]["Covington"], ["#1 Jewel", "Jumbo"])
        self.assertEqual(tree["Organic"]["Garnet"], ["Petite"])

    def test_statuses_and_periods_use_source_values(self):
        cells, periods, diagnostics = build_shortage_radar_cells(
            radar_fixture(), amber_threshold_lbs=200_000
        )
        self.assertEqual(len(periods), 2)
        self.assertEqual(diagnostics["unclassified_rows"], 1)
        conventional = cells[
            cells["row_key"].eq("conventional::Covington::#1 Jewel")
            & cells["period_id"].str.contains("47")
        ].iloc[0]
        self.assertEqual(conventional["status"], "shortage")
        organic = cells[
            cells["row_key"].eq("organic::Covington::#1 Jewel")
            & cells["period_id"].str.contains("47")
        ].iloc[0]
        self.assertEqual(organic["status"], "warning")

    def test_paired_mode_adds_missing_counterpart_without_inventing_balance(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells, "Paired Comparison")
        japanese_organic = display[
            display["row_key"].eq("organic::Japanese::Jumbo")
        ]
        self.assertFalse(japanese_organic.empty)
        self.assertTrue(japanese_organic["counterpart_available"].eq(False).all())
        self.assertTrue(japanese_organic["inventory_lbs"].isna().all())
        self.assertIn("unavailable counterpart", japanese_organic["row_label"].iloc[0])

    def test_grouped_mode_keeps_each_dimension_independent(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells, "Grouped by Classification")
        labels = display[["variety", "size", "classification"]].drop_duplicates()
        self.assertEqual(set(labels["variety"]), {"Covington", "Japanese"})
        self.assertEqual(set(labels["size"]), {"#1 Jewel", "Jumbo"})
        self.assertEqual(set(labels["classification"]), {"Conventional", "Organic"})

    def test_decision_pathway_does_not_treat_inventory_as_eligible_supply(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells, "Paired Comparison")
        decision = build_x_blocking_decision(
            display,
            "conventional::Covington::#1 Jewel",
            "forecast::2026|47|2026-11-23T00:00:00",
        )
        self.assertEqual(decision["conventional_shortage_lbs"], 100)
        self.assertIsNone(decision["eligible_organic_lbs"])
        self.assertEqual(decision["eligibility_status"], "Eligibility review needed")
        self.assertIsNone(decision["covered_shortage_lbs"])

    def test_selected_radar_context_resolves_exact_version_period_and_dimensions(self):
        cells, periods, _ = build_shortage_radar_cells(radar_fixture())
        selected = cells[
            cells["row_key"].eq("conventional::Covington::#1 Jewel")
            & cells["period_id"].str.contains("47")
        ].iloc[0]
        fallback = periods.iloc[-1]
        context = selected_radar_context(
            periods,
            {
                "workbook_version_id": "fixture-version",
                "row_key": selected["row_key"],
                "period_id": selected["period_id"],
                "variety": selected["variety"],
                "size": selected["size"],
                "classification": selected["classification"],
                "year": selected["year"],
                "week": selected["week"],
            },
            fallback,
            ["Japanese"],
            ["Jumbo"],
        )
        self.assertTrue(context["selection_active"])
        self.assertEqual(context["period"]["selection_key"], selected["period_id"])
        self.assertEqual(context["varieties"], ["Covington"])
        self.assertEqual(context["sizes"], ["#1 Jewel"])

    def test_selected_radar_context_keeps_fallback_for_unknown_period(self):
        periods = pd.DataFrame([{"selection_key": "forecast::2026|49", "week": 49, "year": 2026}])
        fallback = periods.iloc[0]
        context = selected_radar_context(
            periods,
            {"period_id": "forecast::2027|7", "variety": "Covington", "size": "#1 Jewel"},
            fallback,
            ["Japanese"],
            ["Jumbo"],
        )
        self.assertFalse(context["selection_active"])
        self.assertEqual(context["period"]["selection_key"], "forecast::2026|49")
        self.assertEqual(context["varieties"], ["Japanese"])
        self.assertEqual(context["sizes"], ["Jumbo"])

    def test_selected_context_limits_comparison_to_clicked_product_and_period(self):
        inventory = radar_fixture()
        inventory.loc[inventory["product"].eq("Conv. Covington #1"), "size"] = "#1 Jewel"
        sales = pd.DataFrame(
            [
                {
                    "product": "Conv. Covington #1",
                    "variety": "Covington",
                    "size": "#1 Jewel",
                    "classification": "Conventional",
                    "inventory_state": "Forecast",
                    "week": 47,
                    "year": 2026,
                    "planned_sales_lbs": 25,
                },
                {
                    "product": "Conv. Japanese Jumbo",
                    "variety": "Japanese",
                    "size": "Jumbo",
                    "classification": "Conventional",
                    "inventory_state": "Forecast",
                    "week": 47,
                    "year": 2026,
                    "planned_sales_lbs": 999,
                },
            ]
        )
        cells, periods, _ = build_shortage_radar_cells(inventory)
        selected = cells[
            cells["row_key"].eq("conventional::Covington::#1 Jewel")
            & cells["period_id"].str.contains("47")
        ].iloc[0]
        context = selected_radar_context(
            periods,
            {"period_id": selected["period_id"], "variety": selected["variety"], "size": selected["size"]},
            periods.iloc[-1],
            ["Japanese"],
            ["Jumbo"],
        )
        comparison, _ = build_comparison(
            inventory,
            sales,
            context["period"],
            context["varieties"],
            context["sizes"],
        )
        self.assertEqual(set(comparison["variety"]), {"Covington"})
        self.assertEqual(set(comparison["size"]), {"#1 Jewel"})
        self.assertEqual(float(comparison["demand_lbs"].sum()), 25.0)

    def test_figure_contains_click_metadata_for_each_cell(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells))
        self.assertIsNotNone(figure)
        self.assertEqual(len(figure.data), 4)
        self.assertEqual(len(figure.data[2].customdata), 4)
        self.assertEqual(len(figure.data[2].customdata[0]), 2)
        self.assertEqual(len(figure.data[2].customdata[0][0]), 8)
        self.assertEqual(len(figure.data[3].customdata), 8)
        self.assertEqual(len(figure.data[3].customdata[0]), 8)
        self.assertEqual(figure.layout.clickmode, "event+select")
        self.assertEqual(len(figure.data[3].ids), 8)

    def test_figure_highlights_the_version_scoped_selected_cell(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells)
        selected_row = str(display.iloc[0]["row_key"])
        selected_period = str(display.iloc[0]["period_id"])
        figure = shortage_radar_figure(display, selected_row, selected_period)
        self.assertEqual(len(figure.data), 5)
        self.assertEqual(figure.data[-1].marker.symbol, "square-open")

    def test_figure_has_dynamic_month_bands_and_week_date_ticks(self):
        frame = radar_fixture()
        frame.loc[frame["week"].eq(48), "reporting_date"] = "2026-12-01"
        cells, _, _ = build_shortage_radar_cells(frame)
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells))
        self.assertIn("W47 · Nov 23", list(figure.data[1].text))
        self.assertIn("W48 · Dec 1", list(figure.data[1].text))
        month_rects = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect" and shape.fillcolor == "#F6EBDC"
        ]
        month_underlines = [
            shape for shape in figure.layout.shapes
            if shape.type == "line" and shape.line.color == "#004322"
        ]
        variety_separators = [
            shape for shape in figure.layout.shapes
            if shape.type == "line" and shape.line.color != "#004322"
        ]
        self.assertEqual(len(month_rects), 2)
        self.assertEqual(len(month_underlines), 2)
        self.assertGreaterEqual(len(variety_separators), 0)
        self.assertTrue(all(shape.layer == "below" for shape in month_rects + month_underlines))
        self.assertTrue(all(annotation.captureevents is False for annotation in figure.layout.annotations))
        self.assertTrue(all(shape.fillcolor == "#F6EBDC" for shape in month_rects))
        self.assertEqual(figure.data[0].type, "scatter")
        self.assertEqual(figure.data[1].type, "scatter")
        self.assertIsNone(getattr(figure.data[0], "xgap", None))
        month_labels = [annotation.text for annotation in figure.layout.annotations]
        self.assertIn("<b>NOV</b>", month_labels)
        self.assertIn("<b>DEC</b>", month_labels)
        self.assertEqual(figure.layout.shapes[0].type, "rect")
        self.assertFalse(figure.layout.xaxis.showticklabels)

    def test_month_bands_use_heatmap_x6_cell_boundaries(self):
        frame = radar_fixture()
        frame.loc[frame["week"].eq(48), "reporting_date"] = "2026-12-01"
        extra = frame.iloc[[0]].copy()
        extra["week"] = 49
        extra["reporting_date"] = "2026-12-07"
        frame = pd.concat([frame, extra], ignore_index=True)
        cells, _, _ = build_shortage_radar_cells(frame)
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells))
        month_rects = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect" and shape.fillcolor == "#F6EBDC"
        ]
        month_underlines = [
            shape for shape in figure.layout.shapes
            if shape.type == "line" and shape.line.color == "#004322"
        ]
        self.assertEqual(len(month_rects), 2)
        self.assertEqual(len(month_underlines), 2)
        self.assertTrue(all(shape.xref == "x6" for shape in month_rects + month_underlines))
        self.assertTrue(all(shape.yref == "paper" for shape in month_rects + month_underlines))
        for axis_name in ("xaxis2", "xaxis4", "xaxis6"):
            axis = getattr(figure.layout, axis_name)
            self.assertFalse(axis.showgrid)
            self.assertFalse(axis.showline)
            self.assertFalse(axis.zeroline)
            self.assertEqual(axis.ticks, "")
        # Weeks are centered at 0, 1, and 2; month bands use the same
        # half-cell boundaries with no artificial vertical slit between them.
        self.assertAlmostEqual(float(month_rects[0].x0), -0.5)
        self.assertAlmostEqual(float(month_rects[0].x1), 0.5)
        self.assertAlmostEqual(float(month_rects[1].x0), 0.5)
        self.assertAlmostEqual(float(month_rects[1].x1), 2.5)
        self.assertAlmostEqual(float(month_underlines[0].x0), float(month_rects[0].x0))
        self.assertAlmostEqual(float(month_underlines[0].x1), float(month_rects[0].x1))
        self.assertAlmostEqual(float(month_underlines[1].x0), float(month_rects[1].x0))
        self.assertAlmostEqual(float(month_underlines[1].x1), float(month_rects[1].x1))
        month_annotations = [annotation for annotation in figure.layout.annotations if annotation.xref == "x6"]
        self.assertEqual(len(month_annotations), 2)
        for annotation, shape in zip(month_annotations, month_rects):
            self.assertAlmostEqual(float(annotation.x), (float(shape.x0) + float(shape.x1)) / 2)

    def test_figure_handles_december_to_january_year_boundary(self):
        frame = radar_fixture()
        frame.loc[frame["week"].eq(48), "reporting_date"] = "2026-12-28"
        january = frame.iloc[[0]].copy()
        january["week"] = 49
        january["year"] = 2027
        january["reporting_date"] = "2027-01-04"
        frame = pd.concat([frame, january], ignore_index=True)
        cells, _, _ = build_shortage_radar_cells(frame)
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells))
        ticks = list(figure.data[1].text)
        self.assertIn("W48 · Dec 28", ticks)
        self.assertIn("W49 · Jan 4", ticks)
        self.assertEqual(
            len([shape for shape in figure.layout.shapes if shape.type == "rect" and shape.fillcolor == "#F6EBDC"]),
            3,
        )
        self.assertEqual(
            len([shape for shape in figure.layout.shapes if shape.type == "line" and shape.line.color == "#004322"]),
            3,
        )
        month_labels = [annotation.text for annotation in figure.layout.annotations]
        self.assertIn("<b>DEC</b>", month_labels)
        self.assertIn("<b>JAN</b>", month_labels)

    def test_figure_row_labels_identify_classification_and_variety_boundaries(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells, "Paired Comparison"))
        row_annotations = [annotation for annotation in figure.layout.annotations if annotation.yref == "y5"]
        classification_labels = [
            annotation for annotation in row_annotations
            if annotation.text.startswith(("<b>CONV</b>", "<b>ORG</b>"))
        ]
        variety_labels = [annotation for annotation in row_annotations if annotation.x == 0.27]
        size_labels = [annotation for annotation in row_annotations if annotation.x == 0.84]
        self.assertTrue(any(annotation.text.startswith("<b>CONV</b>") for annotation in classification_labels))
        self.assertTrue(any(annotation.text.startswith("<b>ORG</b>") for annotation in classification_labels))
        self.assertEqual(len(classification_labels), len(variety_labels))
        self.assertEqual(len(classification_labels), len(size_labels))
        self.assertTrue(all(annotation.captureevents is False for annotation in row_annotations))
        label_shapes = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect" and shape.fillcolor in {"#1E252B", "#162B35"}
        ]
        size_badges = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect" and shape.fillcolor in {"#FFF0D5", "#DDF8FC"}
        ]
        classification_badges = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect" and shape.fillcolor in {"#F59A42", "#69CEDE"}
        ]
        self.assertEqual(len(label_shapes), len(classification_labels))
        self.assertEqual(len(size_badges), len(classification_labels))
        self.assertEqual(len(classification_badges), len(classification_labels))
        self.assertEqual({shape.x0 for shape in label_shapes}, {label_shapes[0].x0})
        self.assertEqual({shape.x1 for shape in label_shapes}, {label_shapes[0].x1})
        self.assertEqual({shape.x0 for shape in size_badges}, {0.70})
        self.assertEqual({shape.x1 for shape in size_badges}, {0.98})
        self.assertEqual({shape.x0 for shape in classification_badges}, {0.03})
        self.assertEqual({shape.x1 for shape in classification_badges}, {0.22})
        self.assertEqual({annotation.xanchor for annotation in classification_labels}, {"center"})
        self.assertEqual({annotation.xanchor for annotation in variety_labels}, {"left"})
        self.assertEqual({annotation.xanchor for annotation in size_labels}, {"center"})
        self.assertEqual({annotation.align for annotation in classification_labels}, {"center"})
        self.assertEqual({annotation.align for annotation in variety_labels}, {"left"})
        self.assertEqual({annotation.align for annotation in size_labels}, {"center"})
        self.assertEqual({annotation.font.size for annotation in classification_labels}, {12})
        self.assertEqual({annotation.font.size for annotation in variety_labels}, {14})
        self.assertEqual({annotation.font.size for annotation in size_labels}, {14})
        self.assertEqual({annotation.x for annotation in classification_labels}, {0.125})
        self.assertEqual({annotation.xshift for annotation in classification_labels}, {None})
        self.assertEqual({annotation.x for annotation in variety_labels}, {0.27})
        self.assertTrue(all("<b>" in annotation.text for annotation in row_annotations))
        separators = [
            shape for shape in figure.layout.shapes
            if shape.type == "line" and shape.line.color != "#004322"
        ]
        self.assertGreaterEqual(len(separators), 1)

    def test_figure_row_labels_use_shared_fixed_width_geometry(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells, "Paired Comparison")
        figure = shortage_radar_figure(display)
        row_annotations = [annotation for annotation in figure.layout.annotations if annotation.yref == "y5"]
        classification_labels = [
            annotation for annotation in row_annotations
            if annotation.text.startswith(("<b>CONV</b>", "<b>ORG</b>"))
        ]
        self.assertGreaterEqual(len(classification_labels), 2)
        self.assertEqual(tuple(figure.layout.xaxis5.range), (0, 1))
        self.assertEqual({annotation.x for annotation in classification_labels}, {0.125})
        self.assertEqual({annotation.xanchor for annotation in classification_labels}, {"center"})
        self.assertEqual({annotation.align for annotation in classification_labels}, {"center"})
        self.assertEqual({annotation.valign for annotation in row_annotations}, {"middle"})

    def test_figure_uses_one_shared_numeric_row_center_system(self):
        cells, _, _ = build_shortage_radar_cells(radar_fixture())
        display = prepare_shortage_radar_rows(cells, "Paired Comparison")
        figure = shortage_radar_figure(display)
        self.assertEqual(figure.layout.yaxis5.type, "linear")
        self.assertEqual(figure.layout.yaxis6.type, "linear")
        self.assertEqual(tuple(figure.layout.yaxis5.range), tuple(figure.layout.yaxis6.range))
        self.assertEqual(tuple(figure.layout.yaxis5.domain), tuple(figure.layout.yaxis6.domain))
        self.assertEqual(figure.layout.xaxis5.domain[1], figure.layout.xaxis6.domain[0])
        self.assertEqual(figure.layout.xaxis5.ticks, "")
        self.assertEqual(figure.layout.xaxis6.ticks, "")
        self.assertEqual(figure.layout.yaxis5.ticks, "")
        self.assertEqual(figure.layout.yaxis6.ticks, "")

        heatmap = next(trace for trace in figure.data if trace.type == "heatmap")
        heatmap_centers = [float(value) for value in heatmap.y]
        self.assertEqual(tuple(heatmap.x), tuple(range(len(heatmap.x))))
        self.assertEqual(
            tuple(figure.layout.xaxis6.range),
            (-0.5, len(heatmap.x) - 0.5),
        )
        label_shapes = [
            shape for shape in figure.layout.shapes
            if shape.type == "rect"
            and shape.xref == "x5"
            and shape.fillcolor in {"#1E252B", "#162B35"}
        ]
        self.assertEqual(
            sorted(
                [(float(shape.y0) + float(shape.y1)) / 2 for shape in label_shapes],
                reverse=True,
            ),
            heatmap_centers,
        )
        row_annotations = [annotation for annotation in figure.layout.annotations if annotation.yref == "y5"]
        annotation_counts = {}
        for annotation in row_annotations:
            center = float(annotation.y)
            annotation_counts[center] = annotation_counts.get(center, 0) + 1
        self.assertEqual(set(annotation_counts), set(heatmap_centers))
        self.assertEqual(set(annotation_counts.values()), {3})

    def test_figure_keeps_full_month_year_for_multiweek_group(self):
        frame = radar_fixture()
        extra = frame.iloc[[0]].copy()
        extra["week"] = 49
        extra["reporting_date"] = "2026-12-07"
        frame.loc[frame["week"].eq(48), "reporting_date"] = "2026-12-01"
        frame = pd.concat([frame, extra], ignore_index=True)
        cells, _, _ = build_shortage_radar_cells(frame)
        figure = shortage_radar_figure(prepare_shortage_radar_rows(cells))
        month_labels = [annotation.text for annotation in figure.layout.annotations]
        self.assertIn("<b>NOV</b>", month_labels)
        self.assertIn("<b>DECEMBER 2026</b>", month_labels)

if __name__ == "__main__":
    unittest.main()
