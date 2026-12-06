"""Workbook-backed comparison helpers for the X-Blocking Analysis page.

This module keeps inventory and demand comparisons source-backed. It exposes
qualified workbook reference prices when the Prices pivot can be reconciled,
but it never infers conversion eligibility or treats a scenario result as
actual opportunity cost.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from .charts import inventory_periods
from .excel_loader import canonical_inventory_size


EXPECTED_SOURCES: dict[str, str] = {
    "Forecasted Inventory Levels": "Inventory balances and ACTUAL/FORECAST periods",
    "Sales by Week": "Planned sales / demand by reporting week",
    "Current Week Model": "Current inventory and workbook contribution-margin fields",
    "Current Month Model": "Potential monthly demand or margin support; not parsed by the dashboard",
    "Prices": "Workbook reference selling prices by product and classification",
    "PP Price Target": "Separate per-40-lb pricing and margin context; not used as a conversion price",
}

RADAR_CLASSIFICATIONS: tuple[str, str] = ("Conventional", "Organic")
_RADAR_CLASS_ORDER = {name.casefold(): index for index, name in enumerate(RADAR_CLASSIFICATIONS)}


def _radar_text(value: object, fallback: str) -> str:
    """Return a stable display dimension without turning missing data into a value."""
    if value is None or pd.isna(value):
        return fallback
    text = str(value).strip()
    return text or fallback


def _radar_number(value: object) -> float | None:
    number = pd.to_numeric(value, errors="coerce")
    return float(number) if pd.notna(number) else None


def _radar_period_mask(frame: pd.DataFrame, period: pd.Series) -> pd.Series:
    """Match one workbook period without inferring missing year/week values."""
    mask = frame["inventory_state"].astype("string").str.casefold().eq(str(period.get("state", "")).casefold())
    week = pd.to_numeric(period.get("week"), errors="coerce")
    if pd.notna(week):
        mask &= pd.to_numeric(frame["week"], errors="coerce").eq(float(week))
    year = pd.to_numeric(period.get("year"), errors="coerce")
    if pd.notna(year) and "year" in frame and frame["year"].notna().any():
        mask &= pd.to_numeric(frame["year"], errors="coerce").eq(float(year))
    return mask


def build_shortage_radar_cells(
    inventory_frame: pd.DataFrame,
    varieties: list[str] | None = None,
    sizes: list[str] | None = None,
    classifications: list[str] | None = None,
    amber_threshold_lbs: float = 200_000,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Build a full-season, source-backed shortage-radar matrix.

    ``Forecasted Inventory Levels`` is already a validated normalized source
    frame. Each product dimension contributes once per workbook period. A
    missing stored balance stays missing, so the UI can render a neutral cell
    instead of presenting an unavailable formula result as zero.
    """
    empty_columns = [
        "variety", "size", "classification", "period_id", "period_label",
        "month_key", "month_label", "week", "year", "reporting_date", "inventory_lbs",
        "eligible_organic_lbs", "status", "row_key",
    ]
    empty = pd.DataFrame(columns=empty_columns)
    diagnostics: dict[str, Any] = {
        "input_rows": 0,
        "classified_rows": 0,
        "unclassified_rows": 0,
        "period_count": 0,
        "eligible_supply_source": None,
        "warnings": [],
    }
    if inventory_frame is None or inventory_frame.empty:
        diagnostics["warnings"].append("Forecasted Inventory Levels is empty.")
        return empty, pd.DataFrame(), diagnostics

    required = {"inventory_state", "week", "stored_lbs"}
    if not required.issubset(inventory_frame.columns):
        diagnostics["warnings"].append("Forecasted Inventory Levels is missing verified state, week, or stored-pound fields.")
        return empty, pd.DataFrame(), diagnostics

    frame = inventory_frame.copy()
    diagnostics["input_rows"] = int(len(frame))
    frame["classification"] = frame.get("classification", pd.Series(pd.NA, index=frame.index)).map(
        lambda value: _radar_text(value, "Unclassified").title()
    )
    frame["variety"] = frame.get("variety", pd.Series(pd.NA, index=frame.index)).map(
        lambda value: _radar_text(value, "Unmapped variety")
    )
    frame["size"] = frame.get("size", pd.Series(pd.NA, index=frame.index)).map(
        lambda value: canonical_inventory_size(_radar_text(value, "Unmapped size")) or "Unmapped size"
    )
    frame["stored_lbs"] = pd.to_numeric(frame["stored_lbs"], errors="coerce")
    selected_varieties = {str(value) for value in (varieties or [])}
    selected_sizes = {
        canonical_inventory_size(value) or str(value)
        for value in (sizes or [])
    }
    selected_classes = {str(value).casefold() for value in (classifications or RADAR_CLASSIFICATIONS)}
    unknown_class_rows = ~frame["classification"].astype("string").str.casefold().isin(_RADAR_CLASS_ORDER)
    diagnostics["unclassified_rows"] = int(unknown_class_rows.sum())
    frame = frame[~unknown_class_rows].copy()
    if selected_varieties:
        frame = frame[frame["variety"].isin(selected_varieties)]
    if selected_sizes:
        frame = frame[frame["size"].isin(selected_sizes)]
    frame = frame[frame["classification"].astype("string").str.casefold().isin(selected_classes)].copy()
    diagnostics["classified_rows"] = int(len(frame))

    periods = comparison_periods(inventory_frame)
    diagnostics["period_count"] = int(len(periods))
    if frame.empty or periods.empty:
        if periods.empty:
            diagnostics["warnings"].append("No ACTUAL or FORECAST reporting periods were detected.")
        return empty, periods, diagnostics

    eligibility_columns = (
        "x_blocking_eligible_lbs", "eligible_organic_lbs", "eligible_lbs",
        "organic_eligible_lbs",
    )
    eligibility_source = next((column for column in eligibility_columns if column in frame), None)
    diagnostics["eligible_supply_source"] = eligibility_source
    if eligibility_source is None:
        frame["_eligible_lbs"] = pd.NA
    else:
        frame["_eligible_lbs"] = pd.to_numeric(frame[eligibility_source], errors="coerce")

    dimensions = frame[["variety", "size", "classification"]].drop_duplicates().reset_index(drop=True)
    period_meta = periods[[
        "selection_key", "selection_label", "state", "week", "year", "reporting_date", "_sort_key",
    ]].rename(columns={"selection_key": "period_id", "selection_label": "period_label"})
    # A cross join intentionally creates neutral cells for products that are
    # absent in a particular week; this makes the entire season visible.
    cells = dimensions.merge(period_meta, how="cross")
    summary_parts: list[pd.DataFrame] = []
    for _, period in periods.iterrows():
        selected = frame.loc[_radar_period_mask(frame, period)].copy()
        if selected.empty:
            continue
        selected["period_id"] = f"{period['state'].casefold()}::{period['key']}"
        grouped = selected.groupby(
            ["variety", "size", "classification", "period_id"],
            dropna=False,
            as_index=False,
        ).agg(
            inventory_lbs=("stored_lbs", lambda values: pd.to_numeric(values, errors="coerce").sum(min_count=1)),
            eligible_organic_lbs=("_eligible_lbs", lambda values: pd.to_numeric(values, errors="coerce").sum(min_count=1)),
        )
        summary_parts.append(grouped)
    summary = pd.concat(summary_parts, ignore_index=True) if summary_parts else pd.DataFrame()
    if not summary.empty:
        cells = cells.merge(summary, on=["variety", "size", "classification", "period_id"], how="left")
    else:
        cells["inventory_lbs"] = pd.NA
        cells["eligible_organic_lbs"] = pd.NA
    parsed_dates = pd.to_datetime(cells["reporting_date"], errors="coerce")
    cells["month_key"] = parsed_dates.dt.strftime("%Y-%m").fillna("month-unavailable")
    cells["month_label"] = parsed_dates.map(
        lambda value: value.strftime("%B %Y") if pd.notna(value) else "Month unavailable"
    )
    cells["row_key"] = cells.apply(
        lambda row: f"{str(row['classification']).casefold()}::{row['variety']}::{row['size']}",
        axis=1,
    )
    cells["status"] = cells["inventory_lbs"].map(
        lambda value: (
            "missing" if pd.isna(value)
            else "shortage" if float(value) < 0
            else "warning" if float(value) <= max(0.0, float(amber_threshold_lbs))
            else "healthy"
        )
    )
    cells = cells.sort_values(["_sort_key", "variety", "size", "classification"], kind="stable").reset_index(drop=True)
    return cells, periods, diagnostics


def prepare_shortage_radar_rows(cells: pd.DataFrame, mode: str = "Paired Comparison") -> pd.DataFrame:
    """Attach display ordering and labels for grouped or paired radar modes."""
    if cells is None or cells.empty:
        return pd.DataFrame()
    dimensions = cells[["variety", "size", "classification"]].drop_duplicates().copy()
    if mode == "Paired Comparison":
        pairs = dimensions[["variety", "size"]].drop_duplicates()
        class_frame = pd.DataFrame({"classification": list(RADAR_CLASSIFICATIONS)})
        rows = pairs.merge(class_frame, how="cross")
        present = dimensions.assign(_present=True)
        rows = rows.merge(present, on=["variety", "size", "classification"], how="left")
        rows["counterpart_available"] = rows["_present"].eq(True)
        rows = rows.drop(columns=["_present"])
        rows["pair_order"] = rows.apply(lambda row: f"{str(row['variety']).casefold()}::{str(row['size']).casefold()}", axis=1)
        rows["class_order"] = rows["classification"].map(lambda value: _RADAR_CLASS_ORDER.get(str(value).casefold(), 99))
        rows = rows.sort_values(["pair_order", "class_order"], kind="stable").reset_index(drop=True)
    else:
        rows = dimensions.copy()
        rows["counterpart_available"] = True
        rows["class_order"] = rows["classification"].map(lambda value: _RADAR_CLASS_ORDER.get(str(value).casefold(), 99))
        rows = rows.sort_values(["class_order", "variety", "size"], key=lambda values: values.astype("string").str.casefold(), kind="stable").reset_index(drop=True)
    rows["row_key"] = rows.apply(
        lambda row: f"{str(row['classification']).casefold()}::{row['variety']}::{row['size']}",
        axis=1,
    )
    rows["row_order"] = range(len(rows))
    rows["row_label"] = rows.apply(
        lambda row: (
            f"{row['classification']} {row['variety']} {row['size']}"
            + (" · unavailable counterpart" if not row["counterpart_available"] else "")
        ),
        axis=1,
    )
    period_meta = cells[[
        "period_id", "period_label", "month_label", "week", "year", "reporting_date", "_sort_key",
    ]].drop_duplicates()
    grid = rows.merge(period_meta, how="cross")
    display = grid.merge(
        cells,
        on=["variety", "size", "classification", "row_key", "period_id"],
        how="left",
        suffixes=("", "_source"),
    )
    for field in ["period_label", "month_label", "week", "year", "reporting_date", "_sort_key"]:
        source_field = f"{field}_source"
        if source_field in display:
            display[field] = display[field].fillna(display[source_field])
            display = display.drop(columns=[source_field])
    display["status"] = display["status"].fillna("missing")
    display = display.sort_values(["row_order", "_sort_key"], kind="stable").reset_index(drop=True)
    return display


def _radar_compact_value(value: object) -> str:
    number = _radar_number(value)
    if number is None:
        return "—"
    magnitude = abs(number)
    if magnitude >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if magnitude >= 1_000:
        return f"{number / 1_000:.0f}K"
    return f"{number:,.0f}"


def shortage_radar_figure(
    display_cells: pd.DataFrame,
    selected_row_key: str | None = None,
    selected_period_id: str | None = None,
):
    """Render the radar as a three-row shared-column grid.

    The rows reserve independent vertical space for month labels, week/date
    labels, and the interactive inventory matrix.  Every row shares the same
    categorical x-axis, so headers cannot drift away from their cells.
    """
    if display_cells is None or display_cells.empty:
        return None
    rows = display_cells[
        [
            "row_key",
            "row_label",
            "row_order",
            "classification",
            "variety",
            "size",
            "counterpart_available",
        ]
    ].drop_duplicates().sort_values("row_order")
    periods = display_cells[
        ["period_id", "period_label", "month_label", "week", "reporting_date", "_sort_key"]
    ].drop_duplicates().sort_values("_sort_key", kind="stable")
    row_keys = rows["row_key"].tolist()
    period_keys = periods["period_id"].tolist()
    if not period_keys or not row_keys:
        return None
    period_positions = list(range(len(period_keys)))
    # Use one numeric row-center map for the heatmap, labels, click layer,
    # and selected-cell outline. Separate categorical and numeric y axes
    # otherwise apply different padding/reversal rules and visibly drift.
    row_positions = {
        row_key: len(row_keys) - row_index - 1
        for row_index, row_key in enumerate(row_keys)
    }
    heatmap_row_positions = [row_positions[row_key] for row_key in row_keys]

    status_codes = {"missing": 0, "shortage": 1, "warning": 2, "healthy": 3}
    lookup = {(row["row_key"], row["period_id"]): row for _, row in display_cells.iterrows()}
    z: list[list[int]] = []
    text: list[list[str]] = []
    customdata: list[list[list[object]]] = []
    for row_key in row_keys:
        row_z: list[int] = []
        row_text: list[str] = []
        row_custom: list[list[object]] = []
        for period_id in period_keys:
            value = lookup.get((row_key, period_id))
            status = str(value.get("status", "missing")) if value is not None else "missing"
            balance = value.get("inventory_lbs") if value is not None else pd.NA
            row_z.append(status_codes.get(status, 0))
            row_text.append(_radar_compact_value(balance))
            row_custom.append([
                row_key,
                period_id,
                value.get("period_label", "") if value is not None else "",
                value.get("variety", "") if value is not None else "",
                value.get("size", "") if value is not None else "",
                value.get("classification", "") if value is not None else "",
                _radar_number(balance),
                status,
            ])
        z.append(row_z)
        text.append(row_text)
        customdata.append(row_custom)

    week_labels: list[str] = []
    for _, period in periods.iterrows():
        reporting_date = pd.to_datetime(period["reporting_date"], errors="coerce")
        if pd.notna(period["week"]) and pd.notna(reporting_date):
            week_labels.append(f"W{int(period['week'])} · {reporting_date.strftime('%b %d').replace(' 0', ' ')}")
        elif pd.notna(period["week"]):
            week_labels.append(f"W{int(period['week'])}")
        else:
            week_labels.append("Week ?")

    month_codes: list[int] = []
    month_index: dict[str, int] = {}
    month_values = periods["month_label"].astype(str).tolist()
    for month in month_values:
        month_codes.append(month_index.setdefault(month, len(month_index)))
    month_groups: list[tuple[int, int, str]] = []
    start = 0
    while start < len(month_values):
        end = start
        while end + 1 < len(month_values) and month_values[end + 1] == month_values[start]:
            end += 1
        month_groups.append((start, end, month_values[start]))
        start = end + 1

    fig = make_subplots(
        rows=3,
        cols=2,
        shared_xaxes=True,
        shared_yaxes=False,
        vertical_spacing=0.018,
        # The fixed label and heatmap columns touch directly.  Leaving the
        # subplot default gap here creates a visible strip (and stray axis
        # marks) between the row labels and the first inventory cell.
        horizontal_spacing=0.0,
        # Reserve a readable, fixed-width label column while leaving most of
        # the figure for the weekly inventory cells.
        column_widths=[0.38, 0.62],
        row_heights=[0.16, 0.12, 0.72],
        # Header rows are ordinary Cartesian rows, not heatmaps.  A
        # transparent heatmap still tessellates one drawable cell per week
        # (and can show those cell seams in the browser), which is exactly
        # what the continuous month bars are intended to replace.
        specs=[
            [{"type": "xy"}, {"type": "xy"}],
            [{"type": "xy"}, {"type": "xy"}],
            [{"type": "xy"}, {"type": "heatmap"}],
        ],
    )
    fig.add_trace(
        go.Scatter(
            # Invisible anchors reserve the month-row domain without drawing
            # a per-week rectangle or cell boundary.
            x=period_positions,
            y=["Months"] * len(period_keys),
            mode="markers",
            marker={"size": 1, "opacity": 0},
            showlegend=False,
            hoverinfo="skip",
        ),
        row=1,
        col=2,
    )
    fig.add_trace(
        go.Scatter(
            # Week/date labels use the same categorical x-axis as the
            # inventory heatmap, but no trace cells are drawn behind them.
            x=period_positions,
            y=["Weeks"] * len(period_keys),
            mode="text",
            text=week_labels,
            textposition="middle center",
            textfont={"size": 10, "color": "#E7F4EC", "family": "Inter, sans-serif"},
            cliponaxis=False,
            showlegend=False,
            hoverinfo="skip",
        ),
        row=2,
        col=2,
    )
    fig.add_trace(
        go.Heatmap(
            z=z,
            x=period_positions,
            y=heatmap_row_positions,
            text=text,
            texttemplate="%{text}",
            textfont={"size": 11, "color": "#F8FAFC"},
            customdata=customdata,
            zmin=0,
            zmax=3,
            colorscale=[
                [0.00, "#64748B"], [0.249, "#64748B"],
                [0.25, "#DC2626"], [0.499, "#DC2626"],
                [0.50, "#D97706"], [0.749, "#D97706"],
                [0.75, "#168A58"], [1.00, "#168A58"],
            ],
            showscale=False,
            xgap=3,
            ygap=3,
            hovertemplate=(
                "%{customdata[5]} %{customdata[3]} %{customdata[4]}<br>"
                "%{customdata[2]}<br>Balance: %{customdata[6]:,.0f} lbs<br>"
                "Status: %{customdata[7]}<extra></extra>"
            ),
        ),
        row=3,
        col=2,
    )
    # A transparent point layer makes every heatmap cell a first-class Plotly
    # point for Streamlit's ``on_select='rerun'`` event.  Heatmap hover remains
    # identical, while the stable row/period IDs in customdata are available
    # for exact selection resolution in the app.
    click_x: list[int] = []
    click_y: list[int] = []
    click_ids: list[str] = []
    click_customdata: list[list[object]] = []
    for row_index, row_key in enumerate(row_keys):
        for period_index, period_id in enumerate(period_keys):
            click_x.append(period_positions[period_index])
            click_y.append(row_positions[row_key])
            click_ids.append(f"{row_key}::{period_id}")
            click_customdata.append(customdata[row_index][period_index])
    click_trace = go.Scatter(
        x=click_x,
        y=click_y,
        ids=click_ids,
        mode="markers",
        marker={"size": 34, "color": "rgba(0,0,0,0.001)"},
        customdata=click_customdata,
        zorder=10,
        hovertemplate=(
            "%{customdata[5]} %{customdata[3]} %{customdata[4]}<br>"
            "%{customdata[2]}<br>Balance: %{customdata[6]:,.0f} lbs<br>"
            "Status: %{customdata[7]}<extra></extra>"
        ),
        showlegend=False,
        cliponaxis=False,
    )
    fig.add_trace(
        click_trace,
        row=3,
        col=2,
    )
    # Plotly heatmaps expose point selections but do not provide a reliable
    # cell-border style across browser versions.  A hollow square marker is a
    # lightweight, non-interactive outline that uses the same categorical
    # coordinates and is rendered only for a selected visible cell.
    if selected_row_key in row_keys and selected_period_id in period_keys:
        fig.add_trace(
            go.Scatter(
                x=[period_positions[period_keys.index(selected_period_id)]],
                y=[row_positions[selected_row_key]],
                mode="markers",
                marker={
                    "symbol": "square-open",
                    "size": 30,
                    "color": "rgba(0,0,0,0)",
                    "line": {"color": "#FFFFFF", "width": 3},
                },
                showlegend=False,
                hoverinfo="skip",
                cliponaxis=False,
            ),
            row=3,
            col=2,
        )
    fig.update_layout(
        height=max(360, len(row_keys) * 38 + 78),
        # Row labels now live inside the left subplot, so the large legacy
        # y-axis margin would only squeeze that subplot and the heatmap.
        margin=dict(l=18, r=24, t=14, b=70),
        # Streamlit listens to Plotly's selection event.  Enabling
        # ``event+select`` lets Plotly expose cell clicks to the selection
        # bridge when the frontend supports point events for the trace.
        clickmode="event+select",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#E7F4EC"),
    )
    # Hide the left subplot axes; it is used only as the fixed label column.
    for row_number in (1, 2, 3):
        fig.update_xaxes(visible=False, fixedrange=True, ticks="", row=row_number, col=1)
        fig.update_yaxes(visible=False, fixedrange=True, ticks="", row=row_number, col=1)
    fig.update_yaxes(
        type="linear",
        range=[-0.5, max(0.5, len(row_keys) - 0.5)],
        autorange=False,
        visible=False,
        fixedrange=True,
        ticks="",
        row=3,
        col=1,
    )
    # The label column has no visible trace of its own.  Give its hidden
    # linear x-axis an explicit [0, 1] range so Plotly does not collapse the
    # domain to a zero-width line when resolving x5-referenced shapes.
    fig.update_xaxes(
        type="linear",
        range=[0, 1],
        autorange=False,
        visible=False,
        fixedrange=True,
        row=3,
        col=1,
    )

    for row_number in (1, 2):
        fig.update_xaxes(
            type="linear",
            range=[-0.5, max(0.5, len(period_keys) - 0.5)],
            tickmode="array",
            tickvals=period_positions,
            showticklabels=False,
            showgrid=False,
            showline=False,
            zeroline=False,
            mirror=False,
            ticks="",
            fixedrange=True,
            row=row_number,
            col=2,
        )
        fig.update_yaxes(
            type="category",
            categoryorder="array",
            categoryarray=["Months" if row_number == 1 else "Weeks"],
            visible=False,
            fixedrange=True,
            row=row_number,
            col=2,
        )
    fig.update_xaxes(
        type="linear",
        range=[-0.5, max(0.5, len(period_keys) - 0.5)],
        tickmode="array",
        tickvals=period_positions,
        showticklabels=False,
        showgrid=False,
        showline=False,
        zeroline=False,
        mirror=False,
        ticks="",
        fixedrange=True,
        row=3,
        col=2,
    )
    fig.update_yaxes(
        type="linear",
        range=[-0.5, max(0.5, len(row_keys) - 0.5)],
        autorange=False,
        fixedrange=True,
        showticklabels=False,
        showgrid=False,
        showline=False,
        zeroline=False,
        mirror=False,
        ticks="",
        row=3,
        col=2,
    )
    # Derive one continuous bar per contiguous month group from the exact
    # numeric week coordinates used by the heatmap (x6).  Using paper-space
    # fractions here makes the month edges drift when Plotly resolves subplot
    # domains; using x6 keeps every header boundary on the same cell edge as
    # the inventory matrix.
    top_domain = tuple(fig.layout.yaxis2.domain or (0.84, 1.0))
    y_height = top_domain[1] - top_domain[0]
    bar_y0 = top_domain[0] + y_height * 0.16
    bar_y1 = top_domain[1] - y_height * 0.16
    # Month bands are intentionally contiguous.  A coordinate-space gap reads
    # as a stray vertical rule in the narrow header row, so the shared cell
    # boundaries themselves provide the alignment without an artificial slit.
    month_gap = 0.0
    month_shapes: list[dict[str, Any]] = []
    month_annotations: list[dict[str, Any]] = []
    for start, end, month_label in month_groups:
        visible_week_count = end - start + 1
        display_month_label = month_label
        if visible_week_count == 1:
            parsed_month = pd.to_datetime(month_label, errors="coerce")
            if pd.notna(parsed_month):
                display_month_label = parsed_month.strftime("%b")
        display_month_label = str(display_month_label).upper()
        # Cell i occupies [i - 0.5, i + 0.5].  Month groups therefore use
        # those same shared boundaries rather than a second x coordinate
        # system derived from the subplot's paper domain.
        x0 = start - 0.5
        x1 = end + 0.5
        if start > 0:
            x0 += month_gap / 2
        if end < len(period_keys) - 1:
            x1 -= month_gap / 2
        month_shapes.append({
            "type": "rect",
            "xref": "x6",
            "yref": "paper",
            "x0": x0,
            "x1": x1,
            "y0": bar_y0,
            "y1": bar_y1,
            "fillcolor": "#F6EBDC",
            "line": {"color": "rgba(0,0,0,0)", "width": 0},
            # Keep the editorial calendar band behind Plotly's interactive
            # traces. It remains informational and cannot intercept clicks.
            "layer": "below",
        })
        month_shapes.append({
            "type": "line",
            "xref": "x6",
            "yref": "paper",
            "x0": x0,
            "x1": x1,
            "y0": bar_y0,
            "y1": bar_y0,
            "line": {"color": "#004322", "width": 2},
            "layer": "below",
        })
        month_annotations.append({
            "x": (x0 + x1) / 2,
            "y": (bar_y0 + bar_y1) / 2,
            "xref": "x6",
            "yref": "paper",
            "xanchor": "center",
            "yanchor": "middle",
            "align": "center",
            "text": f"<b>{display_month_label}</b>",
            "showarrow": False,
            "captureevents": False,
            "font": {"size": 12, "color": "#004322", "family": "Inter, sans-serif"},
        })
    # Plotly's tick labels cannot give individual rows their own accent and
    # background. Use the dedicated left subplot label band plus annotations
    # anchored to its linear row axis. The band gives every row identical
    # left/right edges while the annotation keeps text aligned to the
    # corresponding inventory row.
    heatmap_domain = tuple(fig.layout.yaxis6.domain or (0.0, 0.72))
    heatmap_x_domain = tuple(fig.layout.xaxis6.domain or (0.38, 1.0))
    heatmap_height = heatmap_domain[1] - heatmap_domain[0]
    # The left subplot x5 axis maps the label band to the stable [0, 1] range.
    label_left = 0.0
    label_right = 1.0
    # Stable subregions inside the fixed label band.  Keeping these positions
    # identical for every row prevents long names from moving the size badge.
    classification_badge_left = 0.03
    classification_badge_right = 0.22
    classification_center = (classification_badge_left + classification_badge_right) / 2
    variety_left = 0.27
    size_badge_left = 0.70
    size_badge_right = 0.98
    figure_height = float(fig.layout.height or 360)
    inner_height = max(1.0, figure_height - 84.0)
    label_height = min(0.085, 22.0 / inner_height)
    row_records = rows.reset_index(drop=True)
    row_label_shapes: list[dict[str, Any]] = []
    row_annotations: list[dict[str, Any]] = []
    for row_index, (_, row) in enumerate(rows.iterrows()):
        classification = str(row["classification"])
        is_organic = classification.casefold() == "organic"
        tag = "ORG" if is_organic else "CONV"
        accent = "#69CEDE" if is_organic else "#F59A42"
        label_background = "#162B35" if is_organic else "#1E252B"
        size_badge_background = "#DDF8FC" if is_organic else "#FFF0D5"
        size_badge_text = "#124653" if is_organic else "#55300C"
        variety_label = str(row["variety"])
        if not bool(row.get("counterpart_available", True)):
            variety_label += " · unavailable"
        size_label = str(row["size"])
        row_center = len(row_records) - row_index - 1
        row_label_shapes.append({
            "type": "rect",
            "xref": "x5",
            "yref": "y5",
            "x0": label_left,
            "x1": label_right,
            "y0": row_center - 0.40,
            "y1": row_center + 0.40,
            "fillcolor": label_background,
            "line": {"color": accent, "width": 1},
            "layer": "below",
        })
        row_label_shapes.append({
            "type": "rect",
            "xref": "x5",
            "yref": "y5",
            "x0": classification_badge_left,
            "x1": classification_badge_right,
            "y0": row_center - 0.29,
            "y1": row_center + 0.29,
            "fillcolor": accent,
            "line": {"color": accent, "width": 1},
            "layer": "above",
        })
        row_label_shapes.append({
            "type": "rect",
            "xref": "x5",
            "yref": "y5",
            "x0": size_badge_left,
            "x1": size_badge_right,
            "y0": row_center - 0.30,
            "y1": row_center + 0.30,
            "fillcolor": size_badge_background,
            "line": {"color": accent, "width": 1},
            "layer": "above",
        })
        row_annotations.append({
            # Keep every label anchored to the same fixed label band while
            # giving the larger, bolder text a little more breathing room.
            "x": classification_center,
            "y": row_center,
            "xref": "x5",
            "yref": "y5",
            "xanchor": "center",
            "yanchor": "middle",
            "align": "center",
            "valign": "middle",
            "text": f"<b>{tag}</b>",
            "showarrow": False,
            "captureevents": False,
            "bgcolor": "rgba(0,0,0,0)",
            "borderwidth": 0,
            "font": {"size": 12, "color": "#183123", "family": "Inter, sans-serif"},
        })
        row_annotations.append({
            "x": variety_left,
            "y": row_center,
            "xref": "x5",
            "yref": "y5",
            "xanchor": "left",
            "yanchor": "middle",
            "align": "left",
            "valign": "middle",
            "text": f"<b>{variety_label}</b>",
            "showarrow": False,
            "captureevents": False,
            "bgcolor": "rgba(0,0,0,0)",
            "borderwidth": 0,
            "font": {"size": 14, "color": "#F8FAFC", "family": "Inter, sans-serif"},
        })
        row_annotations.append({
            "x": (size_badge_left + size_badge_right) / 2,
            "y": row_center,
            "xref": "x5",
            "yref": "y5",
            "xanchor": "center",
            "yanchor": "middle",
            "align": "center",
            "valign": "middle",
            "text": f"<b>{size_label}</b>",
            "showarrow": False,
            "captureevents": False,
            "bgcolor": "rgba(0,0,0,0)",
            "borderwidth": 0,
            "font": {"size": 14, "color": size_badge_text, "family": "Inter, sans-serif"},
        })

    # Add a light rule between variety groups without touching the underlying
    # heatmap cells.  The boundary is calculated from the heatmap domain, so
    # it remains aligned when the visible week window changes.
    row_separator_shapes: list[dict[str, Any]] = []
    for row_index in range(len(row_records) - 1):
        if str(row_records.iloc[row_index]["variety"]).casefold() == str(
            row_records.iloc[row_index + 1]["variety"]
        ).casefold():
            continue
        boundary_y = heatmap_domain[1] - (row_index + 1) * heatmap_height / len(row_records)
        row_separator_shapes.append({
            "type": "line",
            "xref": "paper",
            "yref": "paper",
            "x0": heatmap_x_domain[0],
            "x1": heatmap_x_domain[1],
            "y0": boundary_y,
            "y1": boundary_y,
            "line": {"color": "rgba(148, 163, 184, 0.38)", "width": 1},
            "layer": "above",
        })

    fig.update_layout(
        shapes=month_shapes + row_label_shapes + row_separator_shapes,
        annotations=month_annotations + row_annotations,
    )
    return fig



def selected_radar_point(chart_state: Any) -> dict[str, Any] | None:
    """Extract one Plotly point from Streamlit's selection state safely."""
    if chart_state is None:
        return None
    selection = getattr(chart_state, "selection", None)
    if selection is None and isinstance(chart_state, dict):
        selection = chart_state.get("selection")
    points = getattr(selection, "points", None) if selection is not None else None
    if points is None and isinstance(selection, dict):
        points = selection.get("points")
    if not points:
        return None

    # A selected point can be reported once for the heatmap trace and once for
    # the transparent click layer.  Do not assume the first point is the one
    # carrying customdata; inspect every returned point and accept the first
    # complete authoritative record.
    fallback_ids: list[str] = []
    for point in points:
        custom = point.get("customdata") if isinstance(point, dict) else getattr(point, "customdata", None)
        if isinstance(custom, dict):
            if custom.get("row_key") and custom.get("period_id"):
                return custom
        elif isinstance(custom, (list, tuple)) and len(custom) >= 8:
            return {
                "row_key": custom[0], "period_id": custom[1], "period_label": custom[2],
                "variety": custom[3], "size": custom[4], "classification": custom[5],
                "inventory_lbs": custom[6], "status": custom[7],
            }

        # Some Plotly/Streamlit versions preserve ``ids`` but omit customdata
        # from the point payload.  The stable id still identifies the exact
        # workbook row and reporting period; the caller resolves the remaining
        # metadata from its authoritative matrix before storing the selection.
        point_id = point.get("id") if isinstance(point, dict) else getattr(point, "id", None)
        if point_id:
            fallback_ids.append(str(point_id))

    # Prefer complete customdata from any returned trace.  A transparent
    # click layer may be reported before the heatmap with only a truncated
    # stable id; resolving that fallback first would discard the authoritative
    # period/date payload from the heatmap trace.
    for stable_id in fallback_ids:
        # The stable id is ``<classification>::<variety>::<size>::<state>::<year>|<week>|<date>``.
        # Row keys themselves contain ``::``, so split at the period-state marker rather
        # than at the first separator.
        marker = next((token for token in ("::actual::", "::forecast::") if token in stable_id), None)
        if marker:
            row_key, period_tail = stable_id.split(marker, 1)
            period_id = f"{marker[2:-2]}::{period_tail}"
            if row_key and period_id:
                return {"row_key": row_key, "period_id": period_id}
    return None


def build_x_blocking_decision(display_cells: pd.DataFrame, row_key: str, period_id: str) -> dict[str, Any]:
    """Build a conservative decision pathway for one selected radar cell.

    The workbook currently does not expose a verified eligible-organic-supply
    field. In that case the function returns ``Eligibility review needed``
    rather than treating positive organic inventory as transferable supply.
    """
    result: dict[str, Any] = {
        "selected": None,
        "conventional": None,
        "organic": None,
        "conventional_shortage_lbs": None,
        "eligible_organic_lbs": None,
        "proposed_transfer_lbs": None,
        "covered_shortage_lbs": None,
        "remaining_shortage_lbs": None,
        "remaining_surplus_lbs": None,
        "eligibility_status": "Eligibility review needed",
    }
    if display_cells is None or display_cells.empty:
        return result
    selected_rows = display_cells[
        display_cells["row_key"].eq(row_key) & display_cells["period_id"].eq(period_id)
    ]
    if selected_rows.empty:
        return result
    selected = selected_rows.iloc[0]
    variety, size = selected["variety"], selected["size"]
    period_rows = display_cells[
        display_cells["period_id"].eq(period_id)
        & display_cells["variety"].eq(variety)
        & display_cells["size"].eq(size)
    ]
    conventional_rows = period_rows[period_rows["classification"].astype("string").str.casefold().eq("conventional")]
    organic_rows = period_rows[period_rows["classification"].astype("string").str.casefold().eq("organic")]
    conventional = conventional_rows.iloc[0] if not conventional_rows.empty else None
    organic = organic_rows.iloc[0] if not organic_rows.empty else None
    result["selected"] = selected.to_dict()
    result["conventional"] = conventional.to_dict() if conventional is not None else None
    result["organic"] = organic.to_dict() if organic is not None else None
    conventional_balance = _radar_number(conventional.get("inventory_lbs")) if conventional is not None else None
    shortage = max(-conventional_balance, 0.0) if conventional_balance is not None else None
    result["conventional_shortage_lbs"] = shortage
    if organic is None:
        result["eligibility_status"] = "No matching organic counterpart"
        return result
    eligible = _radar_number(organic.get("eligible_organic_lbs"))
    result["eligible_organic_lbs"] = eligible
    if eligible is None:
        return result
    result["eligibility_status"] = "Verified eligible supply"
    if shortage is None:
        return result
    proposed = min(shortage, max(eligible, 0.0))
    result["proposed_transfer_lbs"] = proposed
    result["covered_shortage_lbs"] = proposed
    result["remaining_shortage_lbs"] = max(shortage - proposed, 0.0)
    result["remaining_surplus_lbs"] = max(eligible - proposed, 0.0)
    return result


def pricing_assessment(report: Any) -> dict[str, Any]:
    """Assess workbook pricing availability without treating it as current-week pricing."""
    frames = getattr(report, "frames", {}) or {}
    prices = frames.get("Prices")
    if prices is not None and not prices.empty and "reference_price_lbs" in prices:
        valid = prices[
            prices["reference_price_lbs"].notna()
            & prices.get("price_consistent", pd.Series(False, index=prices.index)).astype(bool)
        ]
        if not valid.empty:
            return {
                "verified": True,
                "status": "Workbook reference prices available",
                "detail": "Prices contains plan-revenue-backed reference prices. The worksheet is filtered to Year = (All), so these are not asserted to be current Week 42 realized prices.",
                "source": "Prices",
            }
    current = frames.get("Current Week Model")
    if current is not None and "contribution_margin" in current:
        values = pd.to_numeric(current["contribution_margin"], errors="coerce").dropna()
        if not values.empty:
            return {
                "verified": False,
                "status": "Pricing data requires validation",
                "detail": "Current Week Model contains contribution-margin values, but the workbook does not identify compatible organic and conventional price/cost definitions for a conversion scenario.",
                "source": "Current Week Model",
            }
    return {
        "verified": False,
        "status": "Pricing data requires validation",
        "detail": "No verified comparable organic and conventional price-per-pound or contribution-margin pair is available in the parsed workbook sources.",
        "source": "Current Week Model, Current Month Model, PP Price Target, and Sales by Week",
    }


def reference_price_comparison(
    report: Any,
    varieties: list[str] | None = None,
    sizes: list[str] | None = None,
) -> dict[str, Any]:
    """Return a comparable organic/conventional reference-price pair.

    Prices are weighted by plan revenue divided by plan pounds when more than
    one source row matches. The source G-column value is accepted only when it
    agrees with F/E within a small tolerance. No current-week or realized-price
    claim is made because the workbook's Prices pivot is set to Year = (All).
    """
    varieties = varieties or []
    sizes = sizes or []
    if len(varieties) != 1 or len(sizes) != 1:
        return {
            "paired": False,
            "message": "Select one variety and one size to compare workbook reference prices.",
            "source": "Prices",
        }
    frames = getattr(report, "frames", {}) or {}
    prices = frames.get("Prices")
    if prices is None or prices.empty:
        return {
            "paired": False,
            "message": "Prices worksheet was not available in the uploaded workbook.",
            "source": "Prices",
        }
    required = {"variety", "size", "classification", "reference_price_lbs", "price_consistent"}
    if not required.issubset(prices.columns):
        return {
            "paired": False,
            "message": "Prices worksheet was present, but its reference-price fields could not be mapped reliably.",
            "source": "Prices",
        }
    selected_variety = str(varieties[0]).strip()
    selected_size = str(sizes[0]).strip()
    subset = prices[
        prices["variety"].astype("string").str.casefold().eq(selected_variety.casefold())
        & prices["size"].astype("string").str.casefold().eq(selected_size.casefold())
    ].copy()
    source_period = str(subset["source_period"].dropna().iloc[0]) if "source_period" in subset and subset["source_period"].notna().any() else "Prices · period not supplied"
    paired: dict[str, dict[str, Any]] = {}
    for classification in ("Organic", "Conventional"):
        rows = subset[
            subset["classification"].astype("string").str.casefold().eq(classification.casefold())
            & subset["price_consistent"].astype(bool)
            & subset["reference_price_lbs"].notna()
        ].copy()
        if rows.empty:
            continue
        plan_lbs = pd.to_numeric(rows.get("planned_lbs"), errors="coerce")
        plan_revenue = pd.to_numeric(rows.get("planned_revenue"), errors="coerce")
        if plan_lbs.notna().any() and plan_lbs.sum(min_count=1) > 0 and plan_revenue.notna().any():
            price = float(plan_revenue.sum(min_count=1) / plan_lbs.sum(min_count=1))
        else:
            price = float(pd.to_numeric(rows["reference_price_lbs"], errors="coerce").iloc[0])
        paired[classification] = {
            "price": price,
            "source_cells": ", ".join(str(value) for value in rows.get("source_cell", pd.Series(dtype="string")).dropna().tolist()),
            "rows": int(len(rows)),
        }
    if set(paired) != {"Organic", "Conventional"}:
        missing = " and ".join(classification for classification in ("Organic", "Conventional") if classification not in paired)
        return {
            "paired": False,
            "message": f"No verified {missing} reference price is available for {selected_variety} · {selected_size}.",
            "source": "Prices",
            "period": source_period,
        }
    organic_price = paired["Organic"]["price"]
    conventional_price = paired["Conventional"]["price"]
    return {
        "paired": True,
        "variety": selected_variety,
        "size": selected_size,
        "organic_price": organic_price,
        "conventional_price": conventional_price,
        "premium": organic_price - conventional_price,
        "gross_sales_difference_per_lb": conventional_price - organic_price,
        "period": source_period,
        "source": "Prices",
        "source_cells": {
            "Organic": paired["Organic"]["source_cells"],
            "Conventional": paired["Conventional"]["source_cells"],
        },
    }


def source_inventory(report: Any) -> pd.DataFrame:
    """Return an audit-friendly status table for the requested workbook sheets."""
    available = set(getattr(report, "available_sheets", []) or [])
    frames = getattr(report, "frames", {}) or {}
    rows: list[dict[str, str]] = []
    for worksheet, role in EXPECTED_SOURCES.items():
        if worksheet not in available:
            status = "Not present"
        elif worksheet in frames and frames[worksheet] is not None and not frames[worksheet].empty:
            status = "Parsed and available"
        else:
            status = "Present but not parsed"
        rows.append({"Worksheet": worksheet, "Status": status, "Use in this tab": role})
    return pd.DataFrame(rows)


def comparison_periods(inventory_frame: pd.DataFrame) -> pd.DataFrame:
    """Return selectable ACTUAL/FORECAST periods with state-safe keys."""
    parts: list[pd.DataFrame] = []
    for state in ("Actual", "Forecast"):
        periods = inventory_periods(inventory_frame, state)
        if periods.empty:
            continue
        periods = periods.copy()
        periods["state"] = state
        periods["selection_key"] = periods.apply(
            lambda row: f"{state.casefold()}::{row['key']}", axis=1
        )
        periods["selection_label"] = periods["label"].map(lambda label: f"{state} · {label}")
        parts.append(periods)
    if not parts:
        return pd.DataFrame(
            columns=["state", "key", "selection_key", "selection_label", "week", "year", "reporting_date"]
        )
    result = pd.concat(parts, ignore_index=True, sort=False)
    state_order = pd.Categorical(result["state"], ["Actual", "Forecast"], ordered=True)
    result = result.assign(_state_order=state_order).sort_values(
        ["_sort_key", "_state_order"], kind="stable"
    )
    return result.drop(columns=["_state_order"], errors="ignore").reset_index(drop=True)


def current_reporting_period_target(
    periods: pd.DataFrame,
    today: date | datetime | pd.Timestamp | None = None,
    timezone_name: str = "America/Los_Angeles",
) -> dict[str, Any]:
    """Locate the workbook period containing today's local business date.

    Workbook dates are authoritative.  If a frame exposes explicit week/period
    start and end columns, those bounds are used; otherwise the normalized
    ``reporting_date`` is treated as the workbook's period anchor (the
    Forecasted Inventory Levels parser stores its week-start date there).
    Missing dates never become synthetic calendar weeks.
    """
    empty_result: dict[str, Any] = {
        "index": 0,
        "status": "missing_period_dates",
        "date_source": None,
    }
    if periods is None or periods.empty:
        return empty_result

    frame = periods.copy()
    if "_sort_key" in frame:
        frame = frame.sort_values("_sort_key", kind="stable")
    elif "reporting_date" in frame:
        frame = frame.assign(
            _sort_date=pd.to_datetime(frame["reporting_date"], errors="coerce")
        ).sort_values("_sort_date", kind="stable")
    frame = frame.reset_index(drop=True)

    def as_local_timestamp(value: object) -> pd.Timestamp:
        if value is None:
            return pd.NaT
        try:
            if pd.isna(value):
                return pd.NaT
        except (TypeError, ValueError):
            return pd.NaT
        try:
            parsed = pd.Timestamp(value)
        except (TypeError, ValueError):
            return pd.NaT
        if pd.isna(parsed):
            return pd.NaT
        if parsed.tzinfo is not None:
            parsed = parsed.tz_convert(timezone_name).tz_localize(None)
        return parsed.normalize()

    def date_series(names: tuple[str, ...]) -> tuple[pd.Series, str | None]:
        for name in names:
            if name in frame.columns:
                return frame[name].map(as_local_timestamp), name
        return pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns]"), None

    starts, start_source = date_series(
        ("week_start", "period_start", "start_date", "reporting_start")
    )
    ends, end_source = date_series(
        ("week_end", "period_end", "end_date", "reporting_end")
    )
    reporting_dates, reporting_source = date_series(("reporting_date",))
    target = as_local_timestamp(
        today if today is not None else datetime.now(ZoneInfo(timezone_name))
    )
    date_source = (
        f"{start_source}+{end_source}"
        if starts.notna().any() and ends.notna().any()
        else start_source or end_source or reporting_source
    )
    if starts.notna().any() and ends.notna().any():
        within = starts.notna() & ends.notna() & (starts <= target) & (ends >= target)
    else:
        within = pd.Series(False, index=frame.index)

    if pd.isna(target):
        return {**empty_result, "date_source": date_source}

    if starts.notna().any() and ends.notna().any() and within.any():
        return {"index": int(within[within].index[0]), "status": "within_workbook", "date_source": date_source}

    # Prefer the workbook's explicit start date when available.  The latest
    # period that has started is the correct fallback for gaps and for dates
    # after the workbook's final forecast period.
    anchor_dates = starts if starts.notna().any() else reporting_dates
    if anchor_dates.notna().any():
        valid = anchor_dates.notna()
        first_date = anchor_dates[valid].min()
        last_date = anchor_dates[valid].max()
        if target < first_date:
            first_index = int(valid[valid].index[0])
            return {"index": first_index, "status": "before_earliest", "date_source": date_source or start_source or reporting_source}
        prior = valid & (anchor_dates <= target)
        if prior.any():
            last_index = int(prior[prior].index[-1])
            status = "after_latest" if target > last_date else "within_workbook"
            return {"index": last_index, "status": status, "date_source": date_source or start_source or reporting_source}

    if ends.notna().any():
        valid = ends.notna()
        first_end = ends[valid].min()
        future = valid & (ends >= target)
        index = int(future[future].index[0]) if future.any() else int(valid.index[-1])
        status = "before_earliest" if target < first_end else "after_latest"
        return {"index": index, "status": status, "date_source": date_source or end_source}

    return {**empty_result, "date_source": date_source or reporting_source}


def radar_timeline_key(workbook_version_id: object, period_ids: list[object]) -> str:
    """Build a per-workbook timeline identity for Streamlit session state."""
    version = str(workbook_version_id or "workbook-unidentified")
    periods = ",".join(str(period_id) for period_id in period_ids)
    return f"{version}::{periods}"


def radar_window_bounds(
    period_count: int,
    window_size: int,
    requested_start: int | None = 0,
) -> tuple[int, int, int, int]:
    """Return a safe ``(start, end, max_start, size)`` viewport.

    The viewport is clamped against the periods that can actually be rendered.
    In particular, a short timeline has a single valid window and the final
    window is allowed to be shorter only when there are fewer periods than the
    requested display size.  This keeps navigation from producing an empty
    chart after a rerun.
    """
    count = max(0, int(period_count or 0))
    if count == 0:
        return 0, 0, 0, 0
    size = max(1, min(int(window_size or 1), count))
    max_start = max(0, count - size)
    try:
        start = int(requested_start if requested_start is not None else 0)
    except (TypeError, ValueError):
        start = 0
    start = max(0, min(start, max_start))
    return start, min(count, start + size), max_start, size


def radar_hierarchy_dimensions(display_cells: pd.DataFrame) -> dict[str, dict[str, list[str]]]:
    """Return the active radar's classification → variety → size tree.

    Values are derived only from the normalized display frame.  No workbook
    product or size names are hardcoded here, so new dimensions remain
    discoverable while the UI can persist expansion state safely.
    """
    if display_cells is None or display_cells.empty:
        return {}
    required = {"classification", "variety", "size"}
    if not required.issubset(display_cells.columns):
        return {}
    frame = display_cells[list(required)].dropna().astype("string").drop_duplicates()
    if frame.empty:
        return {}

    def sort_key(value: object) -> tuple[int, str]:
        normalized = str(value).casefold()
        priority = {"conventional": 0, "organic": 1}.get(normalized, 2)
        return priority, normalized

    result: dict[str, dict[str, list[str]]] = {}
    for classification in sorted(frame["classification"].unique().tolist(), key=sort_key):
        class_frame = frame[frame["classification"].eq(classification)]
        varieties: dict[str, list[str]] = {}
        for variety in sorted(class_frame["variety"].unique().tolist(), key=lambda value: str(value).casefold()):
            sizes = sorted(
                class_frame.loc[class_frame["variety"].eq(variety), "size"].unique().tolist(),
                key=lambda value: str(value).casefold(),
            )
            varieties[str(variety)] = [str(size) for size in sizes]
        result[str(classification)] = varieties
    return result


def selected_radar_context(
    periods: pd.DataFrame,
    selection: dict[str, Any] | None,
    fallback_period: pd.Series,
    fallback_varieties: list[str] | None = None,
    fallback_sizes: list[str] | None = None,
) -> dict[str, Any]:
    """Resolve one version-scoped radar selection for every lower panel.

    The heatmap selection is the authoritative context after a cell click.  A
    period is resolved by its stable ``selection_key`` (which includes state,
    year/week and date where available), while product dimensions come from
    the normalized row identity.  If no valid selection exists, the caller's
    existing period and explorer filters remain the safe fallback.
    """
    period = fallback_period.copy() if isinstance(fallback_period, pd.Series) else pd.Series(dtype=object)
    varieties = list(fallback_varieties or [])
    sizes = list(fallback_sizes or [])
    valid_selection = isinstance(selection, dict)
    if valid_selection:
        period_id = str(selection.get("period_id") or "")
        if period_id and periods is not None and not periods.empty and "selection_key" in periods:
            matches = periods[periods["selection_key"].astype(str).eq(period_id)]
            if not matches.empty:
                period = matches.iloc[0].copy()
            else:
                valid_selection = False
        variety = str(selection.get("variety") or "").strip()
        size = canonical_inventory_size(selection.get("size")) or str(selection.get("size") or "").strip()
        if variety and size and valid_selection:
            varieties = [variety]
            sizes = [size]
        else:
            valid_selection = False
    return {
        "period": period,
        "varieties": varieties,
        "sizes": sizes,
        "selection": selection if valid_selection else None,
        "selection_active": bool(valid_selection),
    }


def _period_mask(frame: pd.DataFrame, period: pd.Series, state: str | None = None) -> pd.Series:
    mask = pd.Series(True, index=frame.index)
    if state is not None and "inventory_state" in frame:
        mask &= frame["inventory_state"].astype("string").str.casefold().eq(state.casefold())
    if "week" in frame and pd.notna(period.get("week")):
        mask &= pd.to_numeric(frame["week"], errors="coerce").eq(float(period["week"]))
    if "year" in frame and pd.notna(period.get("year")) and frame["year"].notna().any():
        mask &= pd.to_numeric(frame["year"], errors="coerce").eq(float(period["year"]))
    return mask


def _dimension_filter(frame: pd.DataFrame, varieties: list[str], sizes: list[str]) -> pd.DataFrame:
    result = frame.copy()
    if varieties and "variety" in result:
        result = result[result["variety"].astype("string").isin(varieties)]
    if sizes and "size" in result:
        result = result[result["size"].astype("string").isin(sizes)]
    return result


def build_comparison(
    inventory_frame: pd.DataFrame,
    sales_frame: pd.DataFrame | None,
    period: pd.Series,
    varieties: list[str] | None = None,
    sizes: list[str] | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Aggregate source values for one selected inventory period.

    Inventory is selected from the workbook's explicit ACTUAL/FORECAST state.
    Demand is matched by year/week in Sales by Week when that source is
    available. Missing values remain missing; they are never replaced by zero.
    """
    varieties = varieties or []
    sizes = sizes or []
    selected_state = str(period.get("state", ""))
    inventory = _dimension_filter(inventory_frame, varieties, sizes)
    inventory = inventory.loc[_period_mask(inventory, period, selected_state)].copy()
    if inventory.empty:
        return pd.DataFrame(), {"inventory_rows": 0, "demand_rows": 0, "demand_source": "Sales by Week"}

    group_fields = [field for field in ["product", "variety", "size", "classification"] if field in inventory]
    if not group_fields:
        return pd.DataFrame(), {"inventory_rows": len(inventory), "demand_rows": 0, "demand_source": "Sales by Week"}
    inventory_summary = (
        inventory.groupby(group_fields, dropna=False, as_index=False)["stored_lbs"]
        .sum(min_count=1)
        .rename(columns={"stored_lbs": "inventory_lbs"})
    )

    demand_summary = pd.DataFrame(columns=group_fields + ["demand_lbs"])
    demand_rows = 0
    if sales_frame is not None and not sales_frame.empty and "planned_sales_lbs" in sales_frame:
        sales = _dimension_filter(sales_frame, varieties, sizes)
        sales = sales.loc[_period_mask(sales, period)].copy()
        demand_rows = len(sales)
        demand_group_fields = [field for field in group_fields if field in sales]
        if not sales.empty and demand_group_fields:
            demand_summary = (
                sales.groupby(demand_group_fields, dropna=False, as_index=False)["planned_sales_lbs"]
                .sum(min_count=1)
                .rename(columns={"planned_sales_lbs": "demand_lbs"})
            )

    result = inventory_summary.merge(demand_summary, on=group_fields, how="left")
    result["variety"] = result["variety"].astype("string").fillna("Unmapped") if "variety" in result else "Unmapped"
    result["size"] = result["size"].astype("string").fillna("Unmapped") if "size" in result else "Unmapped"
    result["classification"] = (
        result["classification"].astype("string").fillna("Unclassified")
        if "classification" in result
        else "Unclassified"
    )
    return result.sort_values(["variety", "size", "classification"], kind="stable").reset_index(drop=True), {
        "inventory_rows": len(inventory),
        "demand_rows": demand_rows,
        "demand_source": "Sales by Week",
    }


def organic_horizon_options(inventory_frame: pd.DataFrame, period: pd.Series) -> list[str]:
    """Return horizon choices supported by future forecast periods."""
    if inventory_frame is None or inventory_frame.empty:
        return []
    forecasts = inventory_periods(inventory_frame, "Forecast")
    if forecasts.empty:
        return []
    selected_key = period.get("_sort_key")
    if pd.notna(selected_key) and "_sort_key" in forecasts:
        future = forecasts[forecasts["_sort_key"] > selected_key]
    else:
        selected_week = pd.to_numeric(period.get("week"), errors="coerce")
        future = forecasts[pd.to_numeric(forecasts["week"], errors="coerce") > selected_week]
    count = len(future)
    if count == 0:
        return []
    choices = ["1 week"]
    if count >= 4:
        choices.append("4 weeks")
    if count >= 8:
        choices.append("8 weeks")
    choices.append("Remaining available season")
    return choices


def build_organic_outlook(
    inventory_frame: pd.DataFrame,
    harvest_frame: pd.DataFrame | None,
    sales_frame: pd.DataFrame | None,
    period: pd.Series,
    horizon: str,
    varieties: list[str] | None = None,
    sizes: list[str] | None = None,
) -> dict[str, Any]:
    """Reconcile organic inventory movements without inventing an ending balance.

    Forecasted Inventory Levels is treated as the authoritative projected ending
    balance. Harvest and sales are explanatory workbook components only when
    their periods and units can be aligned to the selected horizon.
    """
    varieties = varieties or []
    sizes = sizes or []
    empty: dict[str, Any] = {
        "starting_lbs": None,
        "harvest_lbs": None,
        "sales_lbs": None,
        "ending_lbs": None,
        "reconciled": False,
        "future_periods": pd.DataFrame(),
        "warnings": [],
        "source_note": "No compatible future forecast periods are available for this selection.",
    }
    if inventory_frame is None or inventory_frame.empty:
        return empty

    forecasts = inventory_periods(inventory_frame, "Forecast")
    if forecasts.empty:
        return empty
    selected_key = period.get("_sort_key")
    if pd.notna(selected_key) and "_sort_key" in forecasts:
        future = forecasts[forecasts["_sort_key"] > selected_key].copy()
    else:
        selected_week = pd.to_numeric(period.get("week"), errors="coerce")
        future = forecasts[pd.to_numeric(forecasts["week"], errors="coerce") > selected_week].copy()
    if future.empty:
        return empty

    horizon_count = {
        "1 week": 1,
        "4 weeks": 4,
        "8 weeks": 8,
        "Remaining available season": len(future),
    }.get(horizon, 1)
    future = future.head(horizon_count).copy()
    future_weeks = set(pd.to_numeric(future["week"], errors="coerce").dropna().astype(int).tolist())
    future_year_weeks = {
        (int(row["year"]), int(row["week"]))
        for _, row in future.iterrows()
        if pd.notna(row.get("year")) and pd.notna(row.get("week"))
    }

    def organic_dimensions(frame: pd.DataFrame | None) -> pd.DataFrame:
        if frame is None or frame.empty or "classification" not in frame:
            return pd.DataFrame()
        result = frame[frame["classification"].astype("string").str.casefold().eq("organic")].copy()
        if varieties and "variety" in result:
            result = result[result["variety"].astype("string").isin(varieties)]
        if sizes and "size" in result:
            result = result[result["size"].astype("string").isin(sizes)]
        return result

    def period_mask(frame: pd.DataFrame, selected: pd.Series, state: str) -> pd.Series:
        mask = frame["inventory_state"].astype("string").str.casefold().eq(state.casefold())
        mask &= pd.to_numeric(frame["week"], errors="coerce").eq(float(selected["week"]))
        if "year" in frame and pd.notna(selected.get("year")):
            mask &= pd.to_numeric(frame["year"], errors="coerce").eq(float(selected["year"]))
        return mask

    inventory = organic_dimensions(inventory_frame)
    starting = inventory.loc[period_mask(inventory, period, str(period.get("state", "Actual")))]
    ending_period = future.iloc[-1]
    ending = inventory.loc[period_mask(inventory, ending_period, "Forecast")]
    starting_lbs = pd.to_numeric(starting.get("stored_lbs"), errors="coerce").sum(min_count=1) if not starting.empty else None
    ending_lbs = pd.to_numeric(ending.get("stored_lbs"), errors="coerce").sum(min_count=1) if not ending.empty else None

    warnings: list[str] = []
    harvest = organic_dimensions(harvest_frame)
    if harvest.empty:
        harvest_lbs = None
        warnings.append("No organic harvest rows match the selected variety and size.")
    else:
        harvest = harvest[pd.to_numeric(harvest["week"], errors="coerce").isin(future_weeks)]
        harvest_lbs = pd.to_numeric(harvest.get("harvest_lbs"), errors="coerce").sum(min_count=1) if not harvest.empty else None
        if "year" not in harvest_frame.columns or harvest_frame["year"].isna().all():
            warnings.append("Forecast Harvest by Week HC does not supply a crop year; harvest is matched by week only.")

    sales = organic_dimensions(sales_frame)
    if sales.empty:
        sales_lbs = None
        warnings.append("No organic planned-sales rows match the selected variety and size.")
    else:
        if future_year_weeks and "year" in sales:
            sales_keys = list(zip(
                pd.to_numeric(sales["year"], errors="coerce"),
                pd.to_numeric(sales["week"], errors="coerce"),
            ))
            sales = sales[[key in future_year_weeks for key in sales_keys]]
        else:
            sales = sales[pd.to_numeric(sales["week"], errors="coerce").isin(future_weeks)]
        sales_lbs = pd.to_numeric(sales.get("planned_sales_lbs"), errors="coerce").sum(min_count=1) if not sales.empty else None

    reconciled = False
    if all(value is not None and pd.notna(value) for value in (starting_lbs, harvest_lbs, sales_lbs, ending_lbs)):
        expected = float(starting_lbs) + float(harvest_lbs) - float(sales_lbs)
        reconciled = abs(expected - float(ending_lbs)) <= max(1.0, abs(float(ending_lbs)) * 0.005)
        if not reconciled:
            warnings.append("Workbook projected ending inventory does not reconcile to the displayed harvest and sales components; the projected balance is shown as authoritative context.")
    elif ending_lbs is None:
        warnings.append("A compatible workbook-projected ending inventory is not available for this selection.")

    source_note = (
        f"Starting balance: Forecasted Inventory Levels · {period.get('label', 'selected period')}. "
        f"Ending balance: Forecasted Inventory Levels · {ending_period.get('label', 'selected forecast')}. "
        "Harvest is from Forecast Harvest by Week HC and planned sales are from Sales by Week."
    )
    return {
        "starting_lbs": starting_lbs,
        "harvest_lbs": harvest_lbs,
        "sales_lbs": sales_lbs,
        "ending_lbs": ending_lbs,
        "reconciled": reconciled,
        "future_periods": future,
        "warnings": warnings,
        "source_note": source_note,
    }


def classification_matrix(comparison: pd.DataFrame) -> pd.DataFrame:
    """Pivot the comparison into organic/conventional display columns."""
    if comparison is None or comparison.empty:
        return pd.DataFrame()
    rows: list[dict[str, Any]] = []
    for (variety, size), group in comparison.groupby(["variety", "size"], dropna=False):
        row: dict[str, Any] = {"Variety": variety, "Size": size}
        for classification, label in (("Organic", "Organic"), ("Conventional", "Conventional")):
            selected = group[group["classification"].astype("string").str.casefold() == classification.casefold()]
            row[f"{label} inventory (lbs)"] = selected["inventory_lbs"].sum(min_count=1) if not selected.empty else pd.NA
            row[f"{label} demand (lbs)"] = selected["demand_lbs"].sum(min_count=1) if not selected.empty else pd.NA
        rows.append(row)
    return pd.DataFrame(rows)


def reconciliation_report(
    inventory_frame: pd.DataFrame,
    sales_frame: pd.DataFrame | None,
    period: pd.Series,
    varieties: list[str] | None = None,
    sizes: list[str] | None = None,
) -> pd.DataFrame:
    """Return row-level source evidence for the selected week.

    Rows are never removed from this audit because they look unusual. A row
    is marked excluded only when it cannot contribute to the organic or
    conventional classified totals (for example, an unrecognized class).
    Process rows remain visible so their treatment can be confirmed against
    the workbook rather than silently being folded into a total.
    """
    varieties = varieties or []
    sizes = sizes or []
    inventory = _dimension_filter(inventory_frame, varieties, sizes)
    inventory = inventory.loc[_period_mask(inventory, period, str(period.get("state", "")))].copy()
    comparison = build_comparison(inventory_frame, sales_frame, period, varieties, sizes)[0]
    totals: dict[str, float | None] = {}
    if not comparison.empty and "classification" in comparison:
        for classification in ("Organic", "Conventional"):
            values = comparison.loc[
                comparison["classification"].astype("string").str.casefold() == classification.casefold(),
                "inventory_lbs",
            ]
            totals[classification] = float(values.sum(min_count=1)) if not values.empty and pd.notna(values.sum(min_count=1)) else None

    rows: list[dict[str, Any]] = []

    def safe_text(value: object, fallback: str = "") -> str:
        if value is None or pd.isna(value):
            return fallback
        return str(value).strip()

    def add_rows(frame: pd.DataFrame, measure: str, worksheet_fallback: str) -> None:
        if frame is None or frame.empty:
            return
        for _, row in frame.iterrows():
            classification = safe_text(row.get("classification"))
            normalized_class = classification.title() if classification else ""
            product = safe_text(row.get("product"))
            process_row = "process" in product.casefold() or "process" in safe_text(row.get("product_description")).casefold()
            classified = normalized_class in {"Organic", "Conventional"}
            if measure == "Inventory":
                included = classified
                reason = (
                    "Included in classified total; process row retained because the workbook supplies a recognized classification."
                    if process_row and included
                    else "Included in classified total."
                    if included
                    else "Excluded from classified totals because organic/conventional classification is missing or unrecognized; retained for review."
                )
                value = row.get("stored_lbs")
                reconciled = totals.get(normalized_class)
            else:
                included = classified
                reason = (
                    "Included in planned-demand total; process row retained for source reconciliation."
                    if process_row and included
                    else "Included in planned-demand total."
                    if included
                    else "Excluded from classified planned-demand totals because organic/conventional classification is missing or unrecognized; retained for review."
                )
                value = row.get("planned_sales_lbs")
                reconciled = None
            rows.append(
                {
                    "Measure": measure,
                    "Source worksheet": safe_text(row.get("source_sheet"), worksheet_fallback),
                    "Source cell": safe_text(row.get("source_cell"), "Unavailable"),
                    "Product code": safe_text(row.get("lookup_identifier"), "—"),
                    "Product": product or "—",
                    "Classification": normalized_class or "Unclassified",
                    "Source value (lbs)": value,
                    "Included": "Yes" if included else "No",
                    "Reason": reason,
                    "Reconciled classified total (lbs)": reconciled,
                }
            )

    add_rows(inventory, "Inventory", "Forecasted Inventory Levels")
    if sales_frame is not None and not sales_frame.empty:
        sales = _dimension_filter(sales_frame, varieties, sizes)
        sales = sales.loc[_period_mask(sales, period)].copy()
        add_rows(sales, "Planned demand", "Sales by Week")
    return pd.DataFrame(rows)
