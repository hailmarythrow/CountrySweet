"""Fast, bounded Excel readers for the Country Sweet inventory workbook.

The source workbook contains many calculation and lookup sheets. The dashboard
reads the small set of verified source views it needs in read-only mode with
explicit ranges and leaves every other sheet deferred.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import logging
import re
from time import perf_counter
from typing import Any, Callable, Iterable
import warnings

import openpyxl
import pandas as pd
from openpyxl.utils import get_column_letter


LOGGER = logging.getLogger("country_sweet.excel")
REPORT_SCHEMA_VERSION = "sheet-report-source-views-v9-dual-current-week-layout"

CANONICAL_COLUMNS = [
    "product", "variety", "classification", "size", "source_size", "packaging_type", "units",
    "stored_lbs", "forecast_demand_lbs", "planned_sales_lbs", "starting_inventory_lbs",
    "contribution_margin", "upcoming_demand_lbs", "harvest_lbs", "sales_lbs", "packout_pct",
    "purchased_loads", "remaining_loads", "year", "week", "reporting_date",
]

# These are deliberately bounded. They cover the real model layouts without
# trusting a worksheet's potentially inflated max_row/max_column metadata.
CURRENT_WEEK_BOUNDS = (1, 60, 1, 35)       # A1:AI60
FORECAST_BOUNDS = (1, 70, 1, 74)           # A1:BV70
HARVEST_BOUNDS = (1, 44, 1, 20)            # A1:T44
SALES_BOUNDS = (1, 61, 1, 67)              # A1:BO61
PACKOUT_BOUNDS = (1, 51, 1, 35)            # A1:AI51
PO_BOUNDS = (1, 44, 1, 7)                  # A1:G44
LOADS_BOUNDS = (1, 46, 1, 71)              # A1:BS46
PRICES_BOUNDS = (1, 250, 1, 8)             # A1:H250 (Prices pivot)
PP_PRICE_TARGET_BOUNDS = (1, 100, 1, 12)  # A1:L100 (pricing/margin support)
MONTH_NAMES = {
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
}
INITIAL_SHEETS = (
    "Current Week Model", "Forecasted Inventory Levels",
    "Forecast Harvest by Week HC", "Sales by Week", "Packout %",
    "POs", "Loads per Week",
    "Prices", "PP Price Target",
)

ALIASES: dict[str, list[str]] = {
    "product": ["product", "product name", "item", "item name", "description", "sku", "product description"],
    "variety": ["variety", "type", "sweet potato variety", "commodity"],
    "classification": ["classification", "class", "organic conventional", "organic/conventional", "production type", "organic type"],
    "size": ["size", "pack size", "grade", "pack", "package size", "size grade"],
    "packaging_type": ["packaging type", "packaging", "package type", "package", "pack style", "pack description"],
    "units": ["units", "unit", "uom", "unit of measure", "measure"],
    "stored_lbs": ["stored lbs", "stored_lbs", "inventory lbs", "inventory pounds", "inventory", "on hand lbs", "on hand", "ending inventory", "forecasted inventory", "pounds in storage", "storage lbs"],
    "forecast_demand_lbs": ["forecast demand lbs", "forecast_demand_lbs", "forecast demand", "demand lbs", "sales forecast", "demand", "planned sales lbs"],
    "harvest_lbs": ["harvest lbs", "harvest_lbs", "harvest pounds", "harvest", "forecast harvest", "harvest plan"],
    "sales_lbs": ["sales lbs", "sales_lbs", "sales pounds", "sales", "shipments", "shipped lbs", "planned sales"],
    "packout_pct": ["packout pct", "packout_pct", "packout %", "packout percentage", "packout"],
    "purchased_loads": ["purchased loads", "purchased_loads", "loads purchased", "purchases", "purchased"],
    "remaining_loads": ["remaining loads", "remaining_loads", "loads remaining", "open loads", "remaining"],
    "year": ["year", "crop year", "crop_year", "reporting year"],
    "week": ["week", "week number", "week #", "wk", "reporting week", "week ending"],
    "reporting_date": ["reporting date", "report date", "date", "week ending date", "period", "as of date"],
}


@dataclass
class SheetReport:
    name: str
    status: str
    semantic: str | None = None
    header_row: int | None = None
    row_count: int = 0
    columns: list[str] = field(default_factory=list)
    missing_values: dict[str, int] = field(default_factory=dict)
    formula_cells: int = 0
    formula_errors: int = 0
    missing_formula_results: int = 0
    formula_error_cells: list[str] = field(default_factory=list)
    missing_formula_cells: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0
    frame: pd.DataFrame | None = None


@dataclass
class WorkbookReport:
    available_sheets: list[str]
    preferred_sheet: str
    frames: dict[str, pd.DataFrame]
    sheet_status: dict[str, str]
    warnings: list[str]
    sheet_reports: dict[str, SheetReport] = field(default_factory=dict)
    semantic_sheets: dict[str, str] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    content_id: str = ""
    deferred_sheets: list[str] = field(default_factory=list)


def workbook_content_id(content: bytes) -> str:
    """Return a stable cache key for the uploaded workbook bytes."""
    return sha256(content).hexdigest()


def _norm(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value).strip().lower()).strip()


def _canonical_empty() -> pd.DataFrame:
    return pd.DataFrame(columns=CANONICAL_COLUMNS)


def _quality_counts(frame: pd.DataFrame) -> dict[str, int]:
    return {str(column): int(frame[column].isna().sum()) for column in frame.columns if frame[column].isna().any()}


def normalize_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Coerce imported fields while preserving missing values and errors."""
    result = frame.copy()
    for field_name in ["product", "variety", "classification", "size", "packaging_type", "units", "inventory_state"]:
        if field_name in result:
            result[field_name] = result[field_name].where(result[field_name].notna(), pd.NA).astype("string").str.strip()
    if "size" in result:
        # Keep the source spelling for auditability while exposing one shared
        # canonical size dimension to every dashboard consumer.
        raw_sizes = result["size"].copy()
        if "source_size" not in result:
            result["source_size"] = raw_sizes
        else:
            result["source_size"] = result["source_size"].where(result["source_size"].notna(), raw_sizes)
        result["source_size"] = result["source_size"].where(result["source_size"].notna(), pd.NA).astype("string").str.strip()
        result["size"] = raw_sizes.map(_canonical_inventory_size).astype("string")
    if "variety" in result:
        result["variety"] = result["variety"].map(_canonical_variety).astype("string")
    if "classification" in result:
        result["classification"] = result["classification"].str.title()
    for field_name in [
        "stored_lbs", "forecast_demand_lbs", "planned_sales_lbs", "starting_inventory_lbs",
        "contribution_margin", "upcoming_demand_lbs", "harvest_lbs", "sales_lbs", "packout_pct",
        "purchased_loads", "remaining_loads", "year", "week",
    ]:
        if field_name in result:
            result[field_name] = pd.to_numeric(result[field_name], errors="coerce")
    if "reporting_date" in result:
        result["reporting_date"] = pd.to_datetime(result["reporting_date"], errors="coerce")
    return result


def _header_map(columns: Iterable[object]) -> dict[str, object]:
    normalized = {_norm(c): c for c in columns if c is not None and str(c).strip()}
    result: dict[str, object] = {}
    for target, aliases in ALIASES.items():
        for alias in aliases:
            if _norm(alias) in normalized:
                result[target] = normalized[_norm(alias)]
                break
    return result


def _rows(ws: Any, bounds: tuple[int, int, int, int]) -> list[tuple[Any, ...]]:
    min_row, max_row, min_col, max_col = bounds
    return list(ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col, values_only=True))


def _formula_quality_bounded(formula_ws: Any, cached_ws: Any, bounds: tuple[int, int, int, int]) -> tuple[int, int, int, list[str], list[str]]:
    """Inspect formulas only inside a target sheet's bounded model range."""
    formula_cells = formula_errors = missing_results = 0
    error_cells: list[str] = []
    missing_cells: list[str] = []
    min_row, max_row, min_col, max_col = bounds
    formula_rows = formula_ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col, values_only=False)
    cached_rows = cached_ws.iter_rows(min_row=min_row, max_row=max_row, min_col=min_col, max_col=max_col, values_only=True)
    for formula_row, cached_row in zip(formula_rows, cached_rows):
        for formula_cell, cached in zip(formula_row, cached_row):
            formula = formula_cell.value
            if not (isinstance(formula, str) and formula.startswith("=")):
                continue
            formula_cells += 1
            if isinstance(cached, str) and cached.startswith("#"):
                formula_errors += 1
                error_cells.append(formula_cell.coordinate)
            elif cached is None:
                missing_results += 1
                missing_cells.append(formula_cell.coordinate)
    return formula_cells, formula_errors, missing_results, error_cells, missing_cells


_SIZE_PATTERNS = (
    "10-12 oz", "10-12oz", "#1 Jewel", "Process", "Petite", "SEED",
    "Medium", "Jumbo", "14oz", "Baby", "Small", "#1",
)

_DISPLAY_VARIETIES = {
    "covington": "Covington",
    "garnet": "Garnet",
    "japanese": "Japanese",
    "o'henry": "O'Henry",
}

_INTERNAL_VARIETY_ALIASES = {
    "bellevue": "Covington",
    "diane": "Garnet",
    "vermillion": "Garnet",
}


def _recognized_description_variety(description: object) -> str | None:
    """Return a canonical customer-facing variety when the description names one.

    Product lookup labels are internal identifiers and can disagree with the
    customer-facing description (for example, Diane/Vermillion rows described
    as Garnet). Only one of the explicitly recognized varieties is accepted;
    ambiguous descriptions remain unmapped rather than being guessed.
    """
    if not isinstance(description, str) or not description.strip():
        return None
    clean = description.replace("’", "'").strip()
    matches = [
        display
        for normalized, display in _DISPLAY_VARIETIES.items()
        if re.search(
            rf"(?<![A-Za-z]){re.escape(normalized)}(?![A-Za-z])",
            clean.casefold(),
        )
    ]
    unique_matches = list(dict.fromkeys(matches))
    return unique_matches[0] if len(unique_matches) == 1 else None


def _canonical_variety(value: object) -> str | None:
    """Canonicalize display spelling while retaining legitimate unknown varieties."""
    if value is None or pd.isna(value):
        return None
    clean = str(value).replace("’", "'").strip()
    if not clean:
        return None
    return _DISPLAY_VARIETIES.get(clean.casefold(), clean)


def _canonical_inventory_variety(value: object) -> str | None:
    """Canonicalize a product family using the workbook's verified aliases."""
    canonical = _canonical_variety(value)
    if canonical is None:
        return None
    return _INTERNAL_VARIETY_ALIASES.get(canonical.casefold(), canonical)


def _canonical_inventory_size(value: object) -> str | None:
    """Normalize equivalent size spellings to one reporting category.

    Country Sweet treats ``#1`` as shorthand for ``#1 Jewel``.  The source
    spelling is retained separately by :func:`normalize_frame` so source
    lineage and historical snapshots remain auditable.
    """
    if value is None or pd.isna(value):
        return None
    clean = re.sub(r"\s+", " ", str(value).strip())
    if not clean:
        return None
    normalized = clean.casefold().replace(" ", "")
    jewel_normalized = normalized.replace("-", "").replace("–", "").replace("—", "")
    aliases = {
        "10-12oz": "10-12oz",
        "10–12oz": "10-12oz",
        "#1jewel": "#1 Jewel",
        "#1": "#1 Jewel",
        "14oz": "14oz",
    }
    if jewel_normalized in {"#1", "#1jewel"}:
        return "#1 Jewel"
    return aliases.get(normalized, clean)


def canonical_inventory_size(value: object) -> str | None:
    """Public shared size normalizer for downstream dashboard components."""
    return _canonical_inventory_size(value)


def _normalize_inventory_dimensions(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Repair malformed persisted dimensions from the immutable product label.

    Older Firebase snapshots can contain a valid ``product`` label alongside
    shifted ``variety``/``size`` fields.  Re-derive only suspicious fields from
    that label, preserving the original label and all inventory quantities.
    """
    if frame is None or frame.empty:
        return frame, {"variety": 0, "size": 0, "classification": 0}
    result = frame.copy()
    repairs = {"variety": 0, "size": 0, "classification": 0}
    valid_classifications = {"organic", "conventional"}
    valid_sizes = {
        _canonical_inventory_size(size).casefold()
        for size in _SIZE_PATTERNS
        if _canonical_inventory_size(size)
    }
    # Keep legacy source spellings in the malformed-dimension detector even
    # though they now normalize to the canonical ``#1 Jewel`` category.
    valid_size_spellings = valid_sizes | {
        re.sub(r"\s+", "", str(size).strip().casefold())
        for size in _SIZE_PATTERNS
    }
    recognized_varieties = {value.casefold() for value in _DISPLAY_VARIETIES.values()}
    recognized_varieties.update(_INTERNAL_VARIETY_ALIASES)

    for row_index in result.index:
        row = result.loc[row_index]
        product = row.get("product")
        classification = str(row.get("classification") or "").strip()
        classification_key = classification.casefold()
        if classification_key not in valid_classifications:
            classification = None
        parsed_classification = (
            "Conventional" if isinstance(product, str) and product.startswith("Conv. ")
            else "Organic" if isinstance(product, str) and product.startswith("Org. ")
            else None
        )
        if classification is None and parsed_classification is not None:
            result.at[row_index, "classification"] = parsed_classification
            classification = parsed_classification
            repairs["classification"] += 1

        parsed_variety = parsed_size = None
        if product is not None and not pd.isna(product):
            _, parsed_variety, parsed_size = _split_product_label(str(product), classification)
        parsed_variety = _canonical_inventory_variety(parsed_variety)
        parsed_size = _canonical_inventory_size(parsed_size)

        explicit_variety = _canonical_inventory_variety(row.get("variety"))
        explicit_size = _canonical_inventory_size(row.get("size"))
        explicit_variety_key = str(explicit_variety or "").casefold()
        explicit_size_key = str(explicit_size or "").casefold()
        variety_suspicious = (
            not explicit_variety
            or explicit_variety_key in valid_size_spellings
            or explicit_variety_key.startswith(("conv.", "org."))
            or any(explicit_variety_key.endswith(size) for size in valid_size_spellings)
        )
        size_suspicious = (
            not explicit_size
            or explicit_size_key in recognized_varieties
            or explicit_size_key in _INTERNAL_VARIETY_ALIASES
            or explicit_size_key.startswith(("conv.", "org."))
            or bool(re.fullmatch(r"[+-]?\d+(?:\.\d+)?", explicit_size_key))
        )
        if parsed_variety and variety_suspicious and explicit_variety != parsed_variety:
            result.at[row_index, "variety"] = parsed_variety
            repairs["variety"] += 1
        elif explicit_variety is not None and explicit_variety != row.get("variety"):
            result.at[row_index, "variety"] = explicit_variety
        if parsed_size and size_suspicious and explicit_size != parsed_size:
            result.at[row_index, "size"] = parsed_size
            repairs["size"] += 1
        elif explicit_size is not None and explicit_size != row.get("size"):
            result.at[row_index, "size"] = explicit_size

    return normalize_frame(result), repairs


def _verified_variety_aliases(frame: pd.DataFrame) -> dict[str, str]:
    """Infer internal-to-display aliases only when the workbook supplies evidence.

    Forecast descriptions are parsed into the customer-facing ``variety``
    field. When a compact product identifier contains an internal name and
    that same row resolves to a recognized display variety, the relationship
    is safe to carry to the other worksheet views in this workbook.
    """
    candidates: dict[str, set[str]] = {}
    if frame.empty or not {"product", "variety"}.issubset(frame.columns):
        return {}
    for _, row in frame.iterrows():
        display = _canonical_variety(row.get("variety"))
        if display not in set(_DISPLAY_VARIETIES.values()):
            continue
        product = row.get("product")
        if product is None or pd.isna(product):
            continue
        _, inferred, _ = _split_product_label(str(product), row.get("classification"))
        alias_key = str(inferred or "").replace("’", "'").strip().casefold()
        if alias_key in _INTERNAL_VARIETY_ALIASES and alias_key != display.casefold():
            candidates.setdefault(alias_key, set()).add(display)
    return {
        alias: next(iter(values))
        for alias, values in candidates.items()
        if len(values) == 1
    }


def _apply_verified_variety_aliases(frames: dict[str, pd.DataFrame], aliases: dict[str, str]) -> int:
    """Apply workbook-supported aliases in place and return changed row count."""
    changed = 0
    if not aliases:
        return changed
    for frame in frames.values():
        if "variety" not in frame:
            continue

        def normalize(value: object) -> object:
            nonlocal changed
            canonical = _canonical_variety(value)
            key = str(canonical or "").replace("’", "'").strip().casefold()
            mapped = aliases.get(key)
            if mapped and mapped != canonical:
                changed += 1
                return mapped
            return canonical

        frame["variety"] = frame["variety"].map(normalize).astype("string")
    return changed


def _split_product_label(label: str, classification: str | None) -> tuple[str, str | None, str | None]:
    clean = str(label).strip()
    prefix = "Conv. " if clean.startswith("Conv. ") else "Org. " if clean.startswith("Org. ") else ""
    inferred_class = classification or ("Conventional" if prefix == "Conv. " else "Organic" if prefix == "Org. " else None)
    base = clean[len(prefix):].strip() if prefix else clean
    for suffix in _SIZE_PATTERNS:
        if base.lower().endswith(suffix.lower()):
            variety = base[: -len(suffix)].strip()
            return clean, variety or None, suffix
    return clean, base or None, None


def _split_description_fallback(label: str, classification: str | None) -> tuple[str, str | None, str | None, str | None]:
    """Extract reliable fields from a description when the lookup is blank.

    Forecasted Inventory Levels occasionally leaves column F blank while column
    G contains a descriptive product string such as ``... Conv. Japanese ...
    10-12oz``. Only an explicit Conv./Org. marker is used to infer the variety;
    otherwise the row remains unmapped rather than being guessed.
    """
    clean = str(label).strip()
    marker = re.search(r"\b(Conv\.|Org\.)\s+([A-Za-z][A-Za-z'’-]*)", clean, flags=re.IGNORECASE)
    size = next((suffix for suffix in _SIZE_PATTERNS if clean.lower().endswith(suffix.lower())), None)
    if not marker:
        return clean, None, size, classification
    marker_classification = "Conventional" if marker.group(1).casefold().startswith("conv") else "Organic"
    variety = marker.group(2).strip()
    if size and variety.lower().endswith(size.lower()):
        variety = variety[: -len(size)].strip()
    return clean, variety or None, size, classification or marker_classification


def _parse_forecasted_inventory(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse the forecast matrix from F:BV without touching other sheets."""
    if len(rows) < 9:
        return _canonical_empty(), {"actual_date": None, "columns": 0}
    state_row, week_row, label_row, date_row = rows[2], rows[3], rows[4], rows[5]
    timeline_columns = [index for index, value in enumerate(date_row) if value is not None and hasattr(value, "year") and index >= 7]
    actual_dates = [date_row[index] for index in timeline_columns if str(state_row[index]).upper() == "ACTUAL"]
    actual_date = max(actual_dates) if actual_dates else None
    output: list[dict[str, Any]] = []
    classification: str | None = None
    for row_index, row in enumerate(rows[6:51], start=6):
        first = row[5] if len(row) > 5 else None
        description = row[6] if len(row) > 6 else None
        if isinstance(description, str) and description.strip() in {"Conventional", "Organic"}:
            classification = description.strip()
            continue
        if row_index < 8:
            continue
        if first in (None, "Lookups", "Total") and not (isinstance(description, str) and description.startswith(("CSP", "Sweet Potatoes"))):
            continue
        lookup_blank = first is None or (isinstance(first, str) and not first.strip())
        product_label = str(first or description or "").strip()
        if not product_label or product_label in {"Bulk Variety/Size", "Total"}:
            continue
        row_classification = classification
        product, variety, size = _split_product_label(product_label, classification)
        description_source = description if lookup_blank and isinstance(description, str) else product_label
        if isinstance(description_source, str) and re.search(r"\b(?:Conv\.|Org\.)\s+", description_source, flags=re.IGNORECASE):
            _, fallback_variety, fallback_size, fallback_classification = _split_description_fallback(description_source, classification)
            if fallback_variety:
                variety, size, row_classification = fallback_variety, fallback_size, fallback_classification
        described_variety = _recognized_description_variety(description)
        if described_variety:
            # The worksheet description is the authoritative customer-facing
            # variety when it explicitly names one, even if column F uses an
            # internal lookup label such as Diane or Vermillion.
            variety = described_variety
        else:
            # Keep only recognized lookup varieties. Any unresolved lookup or
            # description is retained as an unmapped row instead of creating a
            # misleading chart category from an internal identifier.
            variety = _canonical_variety(variety)
        for index in timeline_columns:
            value = row[index] if index < len(row) else None
            if value is None:
                continue
            report_date = date_row[index]
            output.append({
                "product": product, "lookup_identifier": first, "product_description": description,
                "variety": variety, "classification": row_classification, "size": size,
                "packaging_type": "Bulk Bin", "units": "lbs", "stored_lbs": value,
                "forecast_demand_lbs": pd.NA, "planned_sales_lbs": pd.NA, "starting_inventory_lbs": pd.NA,
                "contribution_margin": pd.NA, "upcoming_demand_lbs": pd.NA,
                "harvest_lbs": pd.NA, "sales_lbs": pd.NA, "packout_pct": pd.NA,
                "purchased_loads": pd.NA, "remaining_loads": pd.NA,
                "year": report_date.year if hasattr(report_date, "year") else pd.NA,
                "week": week_row[index], "reporting_date": report_date,
                "inventory_state": str(state_row[index]).title() if state_row[index] is not None else pd.NA,
                "source_row": row_index + 1,
                "source_cell": f"{get_column_letter(index + 1)}{row_index + 1}",
                "source_sheet": "Forecasted Inventory Levels",
            })
    return normalize_frame(pd.DataFrame(output)), {"actual_date": actual_date, "columns": len(timeline_columns)}


def _header_column(row: tuple[Any, ...], label: str, fallback: int) -> int:
    """Return a bounded model-table column by its worksheet header."""
    wanted = _norm(label)
    for index, value in enumerate(row):
        if _norm(value) == wanted:
            return index
    return fallback


def _model_period_value(rows: list[tuple[Any, ...]], label: str) -> object:
    """Read a Current Week Model period selector from either workbook layout."""
    wanted = _norm(label)
    for row in rows[:12]:
        for index, value in enumerate(row[:-1]):
            if _norm(value) == wanted:
                return row[index + 1]
    return None


def _parse_current_week(rows: list[tuple[Any, ...]], year_hint: int | None, reporting_date: Any) -> pd.DataFrame:
    """Parse Current Week Model using the sheet's own table headers.

    The original workbook stores the table at E:AC (week in G6), while the
    updated workbook inserts a lookup column and stores it at F:AD (week in
    H6 and year in H7).  Header-driven offsets preserve both layouts and avoid
    treating valid Original cached values as missing.
    """
    if len(rows) < 13:
        return _canonical_empty()
    header_row = rows[11]
    product_index = _header_column(header_row, "Lookup", 5)
    variety_index = _header_column(header_row, "Variety ID", product_index + 1)
    size_index = _header_column(header_row, "Size ID", variety_index + 1)
    plan_index = _header_column(header_row, "Plan LBs", size_index + 1)
    starting_index = _header_column(header_row, "Starting Inventory", 24)
    stored_index = _header_column(header_row, "Inventory", 29)
    contribution_index = _header_column(header_row, "Total CM", 20)
    upcoming_indices = [
        index for index, value in enumerate(header_row)
        if index > stored_index and _norm(value) == _norm("Plan LBs")
    ][:4]
    week_value = _model_period_value(rows, "Week")
    if week_value is None and len(rows) > 5 and len(rows[5]) > 7:
        week_value = rows[5][7]
    selected_year = _model_period_value(rows, "Year")
    if selected_year is None and len(rows) > 6 and len(rows[6]) > 7:
        selected_year = rows[6][7]
    selected_year = selected_year or year_hint
    if selected_year is not None and pd.notna(selected_year):
        try:
            selected_year = int(selected_year)
        except (TypeError, ValueError):
            selected_year = year_hint
    output: list[dict[str, Any]] = []
    for excel_row, row in enumerate(rows[12:55], start=13):
        product_source = row[product_index] if len(row) > product_index else None
        fallback_product = row[product_index - 1] if product_index > 0 and len(row) > product_index - 1 else None
        product_label = str(product_source or fallback_product or "").strip()
        if not product_label or product_label in {"Total", "Lookups"}:
            continue
        variety_source = row[variety_index] if len(row) > variety_index else None
        size = row[size_index] if len(row) > size_index else None
        classification = "Conventional" if product_label.startswith("Conv. ") else "Organic" if product_label.startswith("Org. ") else None
        _, inferred_variety, inferred_size = _split_product_label(product_label, classification)
        variety = str(variety_source).strip() if variety_source is not None else inferred_variety
        if variety.startswith("Conv. ") or variety.startswith("Org. "):
            variety = variety.split(". ", 1)[1]
        upcoming_values = [
            row[index] for index in upcoming_indices
            if len(row) > index and row[index] is not None
        ]
        upcoming_demand = sum(upcoming_values) if upcoming_values else pd.NA
        output.append({
            "product": product_label, "variety": variety, "classification": classification,
            "size": str(size).strip() if size is not None else inferred_size,
            "packaging_type": "Bulk Bin", "units": "lbs",
            "stored_lbs": row[stored_index] if len(row) > stored_index else pd.NA,
            "forecast_demand_lbs": row[plan_index] if len(row) > plan_index else pd.NA,
            "planned_sales_lbs": row[plan_index] if len(row) > plan_index else pd.NA,
            "starting_inventory_lbs": row[starting_index] if len(row) > starting_index else pd.NA,
            "contribution_margin": row[contribution_index] if len(row) > contribution_index else pd.NA,
            "upcoming_demand_lbs": upcoming_demand,
            "harvest_lbs": pd.NA, "sales_lbs": pd.NA, "packout_pct": pd.NA,
            "purchased_loads": pd.NA, "remaining_loads": pd.NA,
            "year": selected_year if selected_year is not None else pd.NA, "week": week_value,
            "reporting_date": reporting_date, "inventory_state": "Current",
            "source_row": excel_row, "source_cell": f"{get_column_letter(stored_index + 1)}{excel_row}",
            "source_sheet": "Current Week Model",
        })
    return normalize_frame(pd.DataFrame(output))


def _label_metadata(label: object, variety: object = None, size: object = None) -> tuple[str, str | None, str | None, str | None]:
    """Normalize the workbook's compact product labels without changing source values elsewhere."""
    clean = str(label or "").strip()
    if not clean:
        return "", None, None, None
    # Source matrices sometimes carry the compact ``Conv.``/``Org.`` marker
    # after a SKU and description prefix rather than at the start of the cell.
    classification = "Conventional" if re.search(r"(?:^|\s)Conv\.", clean) else "Organic" if re.search(r"(?:^|\s)Org\.", clean) else None
    product = clean
    inferred_variety = str(variety).strip() if variety is not None and str(variety).strip() else None
    inferred_size = str(size).strip() if size is not None and str(size).strip() else None
    if inferred_variety:
        inferred_variety = re.sub(r"^(?:Conv\.|Org\.)\s*", "", inferred_variety).strip()
        if inferred_variety.casefold().startswith("conv,"):
            inferred_variety = inferred_variety.split(",", 1)[1].strip()
    if inferred_size is None or inferred_variety is None:
        descriptive = re.sub(r"^.*?Sweet Potatoes\s+", "", clean).strip()
        descriptive = re.sub(r"\bBulk Bin\b", "", descriptive, flags=re.IGNORECASE).strip()
        if descriptive.startswith("Conv."):
            descriptive = descriptive[6:].strip()
        elif descriptive.startswith("Org."):
            descriptive = descriptive[5:].strip()
        _, inferred_variety_from_label, inferred_size_from_label = _split_product_label(
            ("Conv. " if classification == "Conventional" else "Org. " if classification == "Organic" else "") + descriptive,
            classification,
        )
        inferred_variety = inferred_variety or inferred_variety_from_label
        inferred_size = inferred_size or inferred_size_from_label
    if inferred_variety:
        inferred_variety = re.sub(r"\s+Bulk Bin$", "", inferred_variety, flags=re.IGNORECASE).strip()
        if inferred_size and inferred_variety.casefold().endswith(str(inferred_size).casefold()):
            inferred_variety = inferred_variety[: -len(str(inferred_size))].strip(" -")
    return product, inferred_variety, inferred_size, classification


def _numeric(value: object) -> float | int | pd.NA:
    if isinstance(value, str) and value.strip().startswith("#"):
        return pd.NA
    converted = pd.to_numeric(value, errors="coerce")
    return converted if pd.notna(converted) else pd.NA


def _parse_forecast_harvest(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse Forecast Harvest by Week HC using its fixed B:T matrix."""
    if len(rows) < 3:
        return _canonical_empty(), {"packout_factor": None, "weeks": []}
    week_row = rows[0]
    week_labels = {index: _numeric(value) for index, value in enumerate(week_row) if index >= 2 and pd.notna(_numeric(value))}
    packout_factor = _numeric(rows[1][1] if len(rows[1]) > 1 else None)
    output: list[dict[str, Any]] = []
    for row_number, row in enumerate(rows[2:], start=3):
        raw_label = row[1] if len(row) > 1 else None
        if not raw_label or str(raw_label).strip() in {"Total", "PACKOUT"}:
            continue
        product, variety, size, classification = _label_metadata(raw_label)
        if not product:
            continue
        for column_index, week in week_labels.items():
            value = _numeric(row[column_index] if column_index < len(row) else None)
            if pd.isna(value):
                continue
            output.append({
                "product": product, "variety": variety, "classification": classification, "size": size,
                "packaging_type": "Bulk Bin", "units": "lbs", "harvest_lbs": value,
                "year": pd.NA, "week": week, "period_label": f"Week {int(week)}",
                "source_period": "Weeks 34–51 (crop year not supplied)",
                "reporting_date": pd.NaT,
            })
    return normalize_frame(pd.DataFrame(output)), {"packout_factor": packout_factor, "weeks": sorted({int(v) for v in week_labels.values()})}


def _parse_sales_by_week(rows: list[tuple[Any, ...]]) -> pd.DataFrame:
    """Parse planned sales pounds from the J:BO weekly matrix."""
    if len(rows) < 5:
        return _canonical_empty()
    years, weeks = rows[0], rows[3]
    output: list[dict[str, Any]] = []
    for row_number, row in enumerate(rows[4:], start=5):
        raw_product = row[5] if len(row) > 5 else None
        if not raw_product or str(raw_product).strip() in {"Total", "Lookups"}:
            continue
        product, variety, size, classification = _label_metadata(raw_product, row[7] if len(row) > 7 else None, row[8] if len(row) > 8 else None)
        for column_index in range(9, min(len(row), len(years))):
            year = _numeric(years[column_index])
            week = _numeric(weeks[column_index] if column_index < len(weeks) else None)
            value = _numeric(row[column_index])
            if pd.isna(value) or pd.isna(week):
                continue
            output.append({
                "product": product, "lookup_identifier": raw_product,
                "variety": variety, "classification": classification, "size": size,
                "packaging_type": "Bulk Bin", "units": "lbs", "planned_sales_lbs": value,
                "year": year, "week": week, "period_label": f"{int(year)} W{int(week):02d}",
                "source_period": "Crop years 2026–2027; weeks 1–53",
                "reporting_date": pd.NaT,
                "source_row": row_number,
                "source_cell": f"{get_column_letter(column_index + 1)}{row_number}",
                "source_sheet": "Sales by Week",
            })
    return normalize_frame(pd.DataFrame(output))


def _parse_packout(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse monthly packout percentages from the Conventional and Organic blocks."""
    if len(rows) < 5:
        return _canonical_empty(), {"invalid_cells": []}
    months = rows[3]
    year_headers = rows[2]
    output: list[dict[str, Any]] = []
    invalid_cells: list[str] = []
    classification = None
    for row_number, row in enumerate(rows[4:], start=5):
        section = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ""
        if section in {"Conventional", "Organic"}:
            classification = section
            continue
        raw_product = row[1] if len(row) > 1 else None
        if not raw_product:
            continue
        product, variety, size, inferred_classification = _label_metadata(raw_product)
        row_classification = inferred_classification or classification
        current_year = None
        for column_index in range(3, min(len(row), len(months))):
            if column_index < len(year_headers) and year_headers[column_index] is not None:
                current_year = _numeric(year_headers[column_index])
            month = months[column_index]
            # The sheet continues into a separate weekly projection block
            # whose headers are strings such as ``Week``. This view is
            # intentionally monthly, so do not misclassify those cells as
            # percentages.
            month_name = str(month).strip() if month is not None else ""
            if month_name not in MONTH_NAMES:
                continue
            value = _numeric(row[column_index])
            if not month or pd.isna(value):
                continue
            if float(value) < 0 or float(value) > 1:
                invalid_cells.append(f"{get_column_letter(column_index + 1)}{row_number}")
                continue
            year = current_year if current_year is not None else pd.NA
            period_label = f"{month_name} {int(year)}" if pd.notna(year) else f"{month_name} (year not supplied)"
            output.append({
                "product": product, "variety": variety, "classification": row_classification, "size": size,
                "packaging_type": "Bulk Bin", "units": "%", "packout_pct": value,
                "year": year, "month": month_name, "period_label": period_label,
                "source_cell": f"{get_column_letter(column_index + 1)}{row_number}",
                "source_period": "Monthly packout inputs; August year not supplied, September 2026 onward labeled",
                "reporting_date": pd.to_datetime(f"{int(year)}-{month}-01", errors="coerce") if pd.notna(year) else pd.NaT,
            })
    return normalize_frame(pd.DataFrame(output)), {"invalid_cells": invalid_cells}


def _parse_pos(rows: list[tuple[Any, ...]]) -> pd.DataFrame:
    """Parse POs while coercing spreadsheet errors to missing values."""
    output: list[dict[str, Any]] = []
    update_text = str(rows[0][3]).strip() if rows and len(rows[0]) > 3 and rows[0][3] is not None else "Unknown"
    source_period = f"POs updated {update_text} (date format is ambiguous; verify recency)"
    for excel_row, row in enumerate(rows[2:43], start=3):
        product = row[1] if len(row) > 1 else None
        if not product:
            continue
        product, variety, size, classification = _label_metadata(product, row[2] if len(row) > 2 else None, row[3] if len(row) > 3 else None)
        output.append({
            "product": product, "variety": variety, "classification": classification, "size": size,
            "packaging_type": "Bulk Bin", "units": "loads",
            "total_loads_needed": _numeric(row[4] if len(row) > 4 else None),
            "purchased_loads": _numeric(row[5] if len(row) > 5 else None),
            "remaining_loads": _numeric(row[6] if len(row) > 6 else None),
            "source_cells": f"E{excel_row}, F{excel_row}, G{excel_row}",
            "source_period": source_period, "year": pd.NA, "week": pd.NA, "reporting_date": pd.NaT,
        })
    return normalize_frame(pd.DataFrame(output))


def _parse_loads_per_week(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse weekly load quantities from the H:BS matrix."""
    if len(rows) < 3:
        return _canonical_empty()
    weeks = rows[0]
    output: list[dict[str, Any]] = []
    observed_weeks: set[int] = set()
    duplicate_weeks: set[int] = set()
    week_columns: list[tuple[int, int]] = []
    seen_weeks: set[int] = set()
    for column_index in range(7, len(weeks)):
        week = _numeric(weeks[column_index])
        if pd.isna(week):
            continue
        week_number = int(week)
        if week_number in seen_weeks:
            duplicate_weeks.add(week_number)
            continue
        seen_weeks.add(week_number)
        week_columns.append((column_index, week_number))
    for row in rows[2:]:
        raw_product = (row[4] if len(row) > 4 and row[4] else row[3] if len(row) > 3 else None)
        if not raw_product:
            continue
        product, variety, size, classification = _label_metadata(raw_product, row[5] if len(row) > 5 else None, row[6] if len(row) > 6 else None)
        for column_index, week_number in week_columns:
            value = _numeric(row[column_index])
            if pd.isna(value):
                continue
            observed_weeks.add(week_number)
            output.append({
                "product": product, "variety": variety, "classification": classification, "size": size,
                "packaging_type": "Bulk Bin", "units": "loads", "loads_per_week": value,
                "year": pd.NA, "week": week_number, "period_label": f"Week {week_number}",
                "source_period": "", "reporting_date": pd.NaT,
            })
    if observed_weeks:
        source_period = f"Weeks {min(observed_weeks)}–{max(observed_weeks)} (crop year not supplied)"
        for record in output:
            record["source_period"] = source_period
    return normalize_frame(pd.DataFrame(output)), {"duplicate_weeks": sorted(duplicate_weeks), "weeks": sorted(observed_weeks)}


def _pricing_period(rows: list[tuple[Any, ...]], sheet_name: str) -> str:
    """Describe the period selector shown on a pricing worksheet."""
    for row in rows[:12]:
        for index, value in enumerate(row[:-1]):
            if _norm(value) in {"year", "crop year", "reporting year", "period"}:
                selected = row[index + 1]
                if selected is None or not str(selected).strip():
                    selected = "not supplied"
                return f"{sheet_name} · {str(value).strip()} = {str(selected).strip()}"
    return f"{sheet_name} · period not supplied"


def _price_classification(*values: object) -> str | None:
    """Infer classification only from an explicit Organic/Conventional marker."""
    text = " ".join(str(value) for value in values if value is not None and not pd.isna(value))
    if re.search(r"\b(?:org\.?|organic)\b", text, flags=re.IGNORECASE):
        return "Organic"
    if re.search(r"\b(?:conv\.?|conventional)\b", text, flags=re.IGNORECASE):
        return "Conventional"
    return None


def _parse_prices(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse the Prices pivot without treating its all-year selector as current-week data."""
    output: list[dict[str, Any]] = []
    source_period = _pricing_period(rows, "Prices")
    for row_number, row in enumerate(rows[4:], start=5):
        raw_product = row[1] if len(row) > 1 else None
        variety_id = row[2] if len(row) > 2 else None
        size_id = row[3] if len(row) > 3 else None
        if raw_product is None or not str(raw_product).strip():
            continue
        product = str(raw_product).strip()
        if product.casefold() in {"grand total", "total", "variety idsize id"}:
            continue
        classification = _price_classification(product, variety_id)
        _, inferred_variety, inferred_size, inferred_classification = _label_metadata(product, variety_id, size_id)
        classification = classification or inferred_classification
        variety = _canonical_variety(inferred_variety)
        size = str(size_id).strip() if size_id is not None and str(size_id).strip() else inferred_size
        plan_lbs = _numeric(row[4] if len(row) > 4 else None)
        plan_revenue = _numeric(row[5] if len(row) > 5 else None)
        reference_price = _numeric(row[6] if len(row) > 6 else None)
        price_40 = _numeric(row[7] if len(row) > 7 else None)
        calculated_price = pd.NA
        price_consistent = False
        if pd.notna(plan_lbs) and float(plan_lbs) > 0 and pd.notna(plan_revenue) and pd.notna(reference_price):
            calculated_price = float(plan_revenue) / float(plan_lbs)
            price_consistent = abs(float(reference_price) - calculated_price) <= max(0.005, abs(calculated_price) * 0.005)
        output.append({
            "product": product,
            "variety": variety,
            "classification": classification,
            "size": size,
            "planned_lbs": plan_lbs,
            "planned_revenue": plan_revenue,
            "reference_price_lbs": reference_price,
            "reference_price_40lb": price_40,
            "calculated_price_lbs": calculated_price,
            "price_consistent": price_consistent,
            "price_validation": "Verified against plan revenue ÷ plan lbs" if price_consistent else "Not verified",
            "source_row": row_number,
            "source_cell": f"G{row_number}",
            "source_sheet": "Prices",
            "source_period": source_period,
        })
    return normalize_frame(pd.DataFrame(output)), {"source_period": source_period}


def _parse_pp_price_target(rows: list[tuple[Any, ...]]) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse PP Price Target for separate margin context; do not use it as a price source."""
    output: list[dict[str, Any]] = []
    source_period = _pricing_period(rows, "PP Price Target")
    for row_number, row in enumerate(rows[2:], start=3):
        raw_product = row[2] if len(row) > 2 else None
        variety_id = row[3] if len(row) > 3 else None
        size_id = row[4] if len(row) > 4 else None
        if raw_product is None or not str(raw_product).strip():
            continue
        product = str(raw_product).strip()
        if product.casefold() in {"grand total", "total"}:
            continue
        _, inferred_variety, inferred_size, inferred_classification = _label_metadata(product, variety_id, size_id)
        output.append({
            "product": product,
            "variety": _canonical_variety(inferred_variety),
            "classification": _price_classification(product, variety_id) or inferred_classification,
            "size": str(size_id).strip() if size_id is not None and str(size_id).strip() else inferred_size,
            "avg_sales_price_40lb": _numeric(row[5] if len(row) > 5 else None),
            "avg_standard_cost_40lb": _numeric(row[6] if len(row) > 6 else None),
            "contribution_margin_40lb": _numeric(row[7] if len(row) > 7 else None),
            "pp_price_target_40lb": _numeric(row[8] if len(row) > 8 else None),
            "source_row": row_number,
            "source_cell": f"F{row_number}:I{row_number}",
            "source_sheet": "PP Price Target",
            "source_period": source_period,
        })
    return normalize_frame(pd.DataFrame(output)), {"source_period": source_period}


def _report_for_frame(name: str, status: str, semantic: str, frame: pd.DataFrame, elapsed_ms: float, formula_quality: tuple[int, int, int, list[str], list[str]]) -> SheetReport:
    formula_cells, formula_errors, missing_results, error_cells, missing_cells = formula_quality
    return SheetReport(
        name=name, status=status, semantic=semantic, row_count=len(frame),
        columns=[str(column) for column in frame.columns], missing_values=_quality_counts(frame),
        formula_cells=formula_cells, formula_errors=formula_errors,
        missing_formula_results=missing_results, formula_error_cells=error_cells,
        missing_formula_cells=missing_cells, elapsed_ms=elapsed_ms, frame=frame,
    )


def load_inventory_workbook(content: bytes, progress_callback: Callable[[str], None] | None = None) -> WorkbookReport:
    """Recognize the workbook and parse only the bounded dashboard source views."""
    total_started = perf_counter()
    content_id = workbook_content_id(content)
    timings: dict[str, float] = {}

    def stage(message: str) -> None:
        LOGGER.info("excel.stage %s", message)
        if progress_callback:
            progress_callback(message)

    stage("Opening workbook in read-only mode")
    open_started = perf_counter()
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Slicer List extension is not supported and will be removed")
        values_wb = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
    timings["workbook_open_ms"] = (perf_counter() - open_started) * 1000
    available = list(values_wb.sheetnames)
    timings["sheet_recognition_ms"] = (perf_counter() - open_started) * 1000
    LOGGER.info("excel.sheet_recognition sheets=%d elapsed_ms=%.1f", len(available), timings["sheet_recognition_ms"])

    # Formula inspection is also bounded to the two target ranges.
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Slicer List extension is not supported and will be removed")
        formula_wb = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=False)
    frames: dict[str, pd.DataFrame] = {}
    reports: dict[str, SheetReport] = {}
    statuses: dict[str, str] = {}
    semantic_sheets: dict[str, str] = {}
    quality_warnings: list[str] = []
    deferred = [sheet for sheet in available if sheet not in INITIAL_SHEETS]
    for sheet in deferred:
        reports[sheet] = SheetReport(sheet, "Deferred until this worksheet is explicitly requested.", semantic=None)
        statuses[sheet] = reports[sheet].status

    forecast_meta: dict[str, Any] = {"actual_date": None, "columns": 0}
    forecast_frame = _canonical_empty()
    parse_started = perf_counter()
    # Forecast first so Current Week Model can inherit its verified year/date.
    for sheet in ("Forecasted Inventory Levels", "Current Week Model"):
        if sheet not in available:
            continue
        stage(f"Parsing {sheet} using a bounded model range")
        sheet_started = perf_counter()
        bounds = FORECAST_BOUNDS if sheet == "Forecasted Inventory Levels" else CURRENT_WEEK_BOUNDS
        values_rows = _rows(values_wb[sheet], bounds)
        formula_quality = _formula_quality_bounded(formula_wb[sheet], values_wb[sheet], bounds)
        if sheet == "Forecasted Inventory Levels":
            frame, forecast_meta = _parse_forecasted_inventory(values_rows)
            forecast_frame = frame
            semantic = "inventory_timeline"
        else:
            # Resolve the selected current-week date from the timeline rather
            # than inheriting the newest ACTUAL date.  A workbook can select
            # week 46 while the timeline already contains week 47; reporting
            # the latter date for the former period makes stale fallback data
            # look current and breaks exact period matching.
            selected_week = _model_period_value(values_rows, "Week")
            selected_year = _model_period_value(values_rows, "Year")
            try:
                selected_week = int(selected_week) if pd.notna(selected_week) else None
            except (TypeError, ValueError):
                selected_week = None
            try:
                selected_year = int(selected_year) if pd.notna(selected_year) else None
            except (TypeError, ValueError):
                selected_year = None
            current_date = None
            period_year = selected_year or (
                int(forecast_meta["actual_date"].year)
                if forecast_meta.get("actual_date") is not None
                and hasattr(forecast_meta["actual_date"], "year")
                else None
            )
            if selected_week is not None and period_year is not None:
                period_dates = forecast_frame.loc[
                    pd.to_numeric(forecast_frame.get("year"), errors="coerce").eq(period_year)
                    & pd.to_numeric(forecast_frame.get("week"), errors="coerce").eq(selected_week),
                    "reporting_date",
                ] if "forecast_frame" in locals() and not forecast_frame.empty else pd.Series(dtype="datetime64[ns]")
                if not period_dates.empty:
                    current_date = pd.to_datetime(period_dates, errors="coerce").dropna().min()
            if current_date is None:
                current_date = forecast_meta.get("actual_date")
            year_hint = period_year or (int(current_date.year) if current_date is not None and hasattr(current_date, "year") else None)
            frame = _parse_current_week(values_rows, year_hint, current_date)
            semantic = "inventory"
        elapsed_ms = (perf_counter() - sheet_started) * 1000
        frames[sheet] = frame
        status = f"Imported bounded range ({len(frame):,} rows) in {elapsed_ms:.1f} ms."
        reports[sheet] = _report_for_frame(sheet, status, semantic, frame, elapsed_ms, formula_quality)
        statuses[sheet] = status
        semantic_sheets[semantic] = sheet
        if formula_quality[1]:
            cells = ", ".join(formula_quality[3])
            quality_warnings.append(f"{sheet}: {formula_quality[1]} spreadsheet formula error(s) were found at {cells}; values remain flagged.")
        if formula_quality[2]:
            cells = ", ".join(formula_quality[4])
            quality_warnings.append(f"{sheet}: {formula_quality[2]} formula result(s) have no cached value at {cells}; they were not treated as zero.")
        LOGGER.info("excel.sheet_parse sheet=%s rows=%d elapsed_ms=%.1f", sheet, len(frame), elapsed_ms)

    # These worksheet-specific readers preserve the workbook's matrix layouts
    # and are intentionally bounded to the small used ranges of each model.
    extra_specs: list[tuple[str, tuple[int, int, int, int], str, Callable[[list[tuple[Any, ...]]], Any]]] = [
        ("Forecast Harvest by Week HC", HARVEST_BOUNDS, "harvest_source", _parse_forecast_harvest),
        ("Sales by Week", SALES_BOUNDS, "sales_source", _parse_sales_by_week),
        ("Packout %", PACKOUT_BOUNDS, "packout_source", _parse_packout),
        ("POs", PO_BOUNDS, "po_source", _parse_pos),
        ("Loads per Week", LOADS_BOUNDS, "loads_source", _parse_loads_per_week),
        ("Prices", PRICES_BOUNDS, "prices_source", _parse_prices),
        ("PP Price Target", PP_PRICE_TARGET_BOUNDS, "pp_price_target_source", _parse_pp_price_target),
    ]
    extra_meta: dict[str, Any] = {}
    for sheet, bounds, semantic, parser in extra_specs:
        if sheet not in available:
            continue
        stage(f"Parsing {sheet} using a bounded worksheet parser")
        sheet_started = perf_counter()
        values_rows = _rows(values_wb[sheet], bounds)
        formula_quality = _formula_quality_bounded(formula_wb[sheet], values_wb[sheet], bounds)
        parsed = parser(values_rows)
        if isinstance(parsed, tuple):
            frame, metadata = parsed
            extra_meta[sheet] = metadata
        else:
            frame = parsed
        elapsed_ms = (perf_counter() - sheet_started) * 1000
        frames[sheet] = frame
        status = f"Imported bounded range ({len(frame):,} rows) in {elapsed_ms:.1f} ms."
        reports[sheet] = _report_for_frame(sheet, status, semantic, frame, elapsed_ms, formula_quality)
        statuses[sheet] = status
        semantic_sheets[semantic] = sheet
        if formula_quality[1]:
            cells = ", ".join(formula_quality[3])
            quality_warnings.append(f"{sheet}: {formula_quality[1]} spreadsheet formula error(s) were found at {cells}; invalid values were excluded from aggregations.")
        if formula_quality[2]:
            cells = ", ".join(formula_quality[4])
            quality_warnings.append(f"{sheet}: {formula_quality[2]} formula result(s) have no cached value at {cells}; they were not treated as zero.")
        LOGGER.info("excel.sheet_parse sheet=%s rows=%d elapsed_ms=%.1f", sheet, len(frame), elapsed_ms)

    # Use the Forecasted Inventory Levels descriptions as the workbook-local
    # evidence for internal aliases used by Current Week Model and other
    # views. This preserves unknown varieties for future workbooks rather than
    # globally assuming that every Diane/Vermillion/Bellevue label means the
    # same thing.
    verified_aliases = _verified_variety_aliases(frames.get("Forecasted Inventory Levels", _canonical_empty()))
    mapped_variety_rows = _apply_verified_variety_aliases(frames, verified_aliases)
    if verified_aliases:
        mapping_text = ", ".join(f"{alias.title()} → {display}" for alias, display in sorted(verified_aliases.items()))
        LOGGER.info("excel.variety_normalization aliases=%s changed_rows=%d", mapping_text, mapped_variety_rows)

    harvest_parts = [frames[sheet] for sheet in ("Forecast Harvest by Week HC", "Sales by Week", "Packout %") if sheet in frames and not frames[sheet].empty]
    if harvest_parts:
        harvest_frame = pd.concat(harvest_parts, ignore_index=True, sort=False)
        harvest_periods: list[str] = []
        harvest_source = frames.get("Forecast Harvest by Week HC")
        if harvest_source is not None and "week" in harvest_source and harvest_source["week"].notna().any():
            harvest_periods.append(
                f"Forecast Harvest by Week HC weeks {int(harvest_source['week'].min())}–{int(harvest_source['week'].max())} (crop year not supplied)"
            )
        sales_source = frames.get("Sales by Week")
        if sales_source is not None and "year" in sales_source and sales_source["year"].notna().any():
            years = sorted(int(value) for value in sales_source["year"].dropna().unique())
            harvest_periods.append(f"Sales by Week crop years {years[0]}–{years[-1]}")
        harvest_periods.append("Packout % monthly inputs")
        harvest_frame["source_period"] = "; ".join(harvest_periods)
        frames["Forecast Harvest by Week HC + Sales by Week + Packout %"] = harvest_frame
        semantic_sheets["harvest_sales"] = "Forecast Harvest by Week HC + Sales by Week + Packout %"

    purchasing_parts = [frames[sheet] for sheet in ("POs", "Loads per Week") if sheet in frames and not frames[sheet].empty]
    if purchasing_parts:
        purchasing_frame = pd.concat(purchasing_parts, ignore_index=True, sort=False)
        po_source = frames.get("POs")
        loads_source = frames.get("Loads per Week")
        po_period = str(po_source["source_period"].dropna().iloc[0]) if po_source is not None and "source_period" in po_source and po_source["source_period"].notna().any() else "POs source date not supplied"
        loads_period = str(loads_source["source_period"].dropna().iloc[0]) if loads_source is not None and "source_period" in loads_source and loads_source["source_period"].notna().any() else "Loads per Week source period not supplied"
        purchasing_frame["source_period"] = f"{po_period}; {loads_period}"
        frames["POs + Loads per Week"] = purchasing_frame
        semantic_sheets["purchasing_loads"] = "POs + Loads per Week"

    harvest_metadata = extra_meta.get("Forecast Harvest by Week HC", {})
    if harvest_metadata.get("packout_factor") is not None:
        quality_warnings.append(
            f"Forecast Harvest by Week HC includes a PACKOUT factor of {float(harvest_metadata['packout_factor']):.0%}; harvest values were imported as supplied and no additional packout adjustment was applied."
        )
    if "Loads per Week" in frames:
        quality_warnings.append("Loads per Week supplies week numbers but no crop year; weekly load quantities are shown by week only.")
        duplicate_weeks = extra_meta.get("Loads per Week", {}).get("duplicate_weeks", [])
        if duplicate_weeks:
            quality_warnings.append(
                f"Loads per Week repeats unlabeled week headers for weeks {', '.join(str(week) for week in duplicate_weeks)}; duplicate columns were excluded from the verified weekly series."
            )
    invalid_packout_cells = extra_meta.get("Packout %", {}).get("invalid_cells", [])
    if invalid_packout_cells:
        quality_warnings.append(
            f"Packout % excluded {len(invalid_packout_cells)} value(s) outside the valid 0–100% range at {', '.join(invalid_packout_cells)}."
        )
    if "POs" in frames:
        quality_warnings.append("POs reports update text '12.8.25', which is ambiguous and may be outdated; verify the source date before operational use.")
    timings["target_sheet_parsing_ms"] = (perf_counter() - parse_started) * 1000

    validation_started = perf_counter()
    if "inventory" not in semantic_sheets:
        quality_warnings.append("Current Week Model was not available, so current inventory cards remain unavailable.")
    if "inventory_timeline" not in semantic_sheets:
        quality_warnings.append("Forecasted Inventory Levels was not available, so the inventory timeline remains unavailable.")
    if "harvest_sales" not in semantic_sheets:
        quality_warnings.append("Forecast Harvest by Week HC, Sales by Week, and Packout % were not available, so Harvest & Sales remains unavailable.")
    if "purchasing_loads" not in semantic_sheets:
        quality_warnings.append("POs and Loads per Week were not available, so Purchasing & Loads remains unavailable.")
    timings["validation_ms"] = (perf_counter() - validation_started) * 1000
    timings["total_ms"] = (perf_counter() - total_started) * 1000
    LOGGER.info("excel.validation elapsed_ms=%.1f", timings["validation_ms"])
    LOGGER.info("excel.total content_id=%s elapsed_ms=%.1f deferred=%d", content_id[:12], timings["total_ms"], len(deferred))
    values_wb.close()
    formula_wb.close()

    return WorkbookReport(
        available_sheets=available,
        preferred_sheet=semantic_sheets.get("inventory", ""),
        frames=frames,
        sheet_status=statuses,
        warnings=quality_warnings,
        sheet_reports=reports,
        semantic_sheets=semantic_sheets,
        timings=timings,
        content_id=content_id,
        deferred_sheets=deferred,
    )


def frame_for(report: WorkbookReport, semantic: str) -> tuple[str | None, pd.DataFrame | None]:
    sheet = report.semantic_sheets.get(semantic)
    if not sheet or sheet not in report.frames:
        return None, None
    return sheet, report.frames[sheet]


def _inventory_identity_key(row: pd.Series) -> tuple[str, ...]:
    """Build a stable product identity for cross-sheet inventory reconciliation."""
    fields = ("product", "variety", "size", "classification")
    values: list[str] = []
    for field in fields:
        value = row.get(field)
        if value is None or pd.isna(value):
            values.append("")
        else:
            values.append(re.sub(r"\s+", " ", str(value).replace("’", "'").strip()).casefold())
    return tuple(values)


def _inventory_period_key(row: pd.Series) -> tuple[tuple[str, ...], int | None, int | None, str]:
    """Key a product identity and its reporting period for safe source merges."""
    year_value = pd.to_numeric(row.get("year"), errors="coerce")
    week_value = pd.to_numeric(row.get("week"), errors="coerce")
    report_date = pd.to_datetime(row.get("reporting_date"), errors="coerce")
    return (
        _inventory_identity_key(row),
        int(year_value) if pd.notna(year_value) else None,
        int(week_value) if pd.notna(week_value) else None,
        report_date.normalize().isoformat() if pd.notna(report_date) else "",
    )


def _inventory_period_pairs(frame: pd.DataFrame) -> set[tuple[int | None, int | None]]:
    if frame is None or frame.empty:
        return set()
    pairs: set[tuple[int | None, int | None]] = set()
    for _, row in frame.iterrows():
        year_value = pd.to_numeric(row.get("year"), errors="coerce")
        week_value = pd.to_numeric(row.get("week"), errors="coerce")
        if pd.notna(year_value) or pd.notna(week_value):
            pairs.add(
                (
                    int(year_value) if pd.notna(year_value) else None,
                    int(week_value) if pd.notna(week_value) else None,
                )
            )
    return pairs


def _period_pair_sort_key(pair: tuple[int | None, int | None]) -> tuple[int, int, int, int]:
    """Sort complete periods chronologically and incomplete periods safely."""
    year_value, week_value = pair
    return (
        1 if year_value is None else 0,
        int(year_value) if year_value is not None else 0,
        1 if week_value is None else 0,
        int(week_value) if week_value is not None else 0,
    )


def _format_period_pair(pair: tuple[int | None, int | None]) -> str:
    year_value, week_value = pair
    return f"{year_value if year_value is not None else '?'} W{week_value if week_value is not None else '?'}"


def _period_label(frame: pd.DataFrame) -> str | None:
    """Return a stable label without comparing integers to missing values."""
    if frame is None or frame.empty:
        return None
    pairs = _inventory_period_pairs(frame)
    if pairs:
        return ", ".join(
            _format_period_pair(pair)
            for pair in sorted(pairs, key=_period_pair_sort_key)
        )
    dates = (
        pd.to_datetime(frame.get("reporting_date"), errors="coerce").dropna()
        if "reporting_date" in frame
        else pd.Series(dtype="datetime64[ns]")
    )
    return dates.dt.normalize().min().date().isoformat() if not dates.empty else None


def _period_diagnostics(frame: pd.DataFrame) -> dict[str, Any]:
    """Summarize missing period fields without manufacturing replacements."""
    if frame is None or frame.empty:
        return {
            "rows": 0,
            "missing_year": 0,
            "missing_week": 0,
            "missing_both": 0,
            "incomplete_pairs": [],
            "incomplete_records": [],
        }
    years = (
        pd.to_numeric(frame.get("year"), errors="coerce")
        if "year" in frame
        else pd.Series(pd.NA, index=frame.index, dtype="Float64")
    )
    weeks = (
        pd.to_numeric(frame.get("week"), errors="coerce")
        if "week" in frame
        else pd.Series(pd.NA, index=frame.index, dtype="Float64")
    )
    incomplete = {
        (int(year) if pd.notna(year) else None, int(week) if pd.notna(week) else None)
        for year, week in zip(years, weeks)
        if (pd.notna(year) or pd.notna(week)) and (pd.isna(year) or pd.isna(week))
    }
    incomplete_records: list[dict[str, Any]] = []
    for index in frame.index[years.isna() | weeks.isna()]:
        row = frame.loc[index]
        incomplete_records.append({
            "product": str(row.get("product") or ""),
            "source_sheet": str(row.get("source_sheet") or ""),
            "source_row": row.get("source_row"),
            "source_cell": str(row.get("source_cell") or ""),
            "year": int(years.loc[index]) if pd.notna(years.loc[index]) else None,
            "week": int(weeks.loc[index]) if pd.notna(weeks.loc[index]) else None,
        })
    return {
        "rows": int(len(frame)),
        "missing_year": int(years.isna().sum()),
        "missing_week": int(weeks.isna().sum()),
        "missing_both": int((years.isna() & weeks.isna()).sum()),
        "incomplete_pairs": [_format_period_pair(pair) for pair in sorted(incomplete, key=_period_pair_sort_key)],
        "incomplete_records": incomplete_records,
    }


def _periods_compatible(current: pd.DataFrame, actual: pd.DataFrame) -> bool:
    """Require matching workbook periods before combining two sources."""
    current_dates = set(pd.to_datetime(current.get("reporting_date"), errors="coerce").dropna().dt.normalize()) if "reporting_date" in current else set()
    actual_dates = set(pd.to_datetime(actual.get("reporting_date"), errors="coerce").dropna().dt.normalize()) if "reporting_date" in actual else set()
    if current_dates and actual_dates:
        return bool(current_dates & actual_dates)
    current_pairs = _inventory_period_pairs(current)
    actual_pairs = _inventory_period_pairs(actual)
    if current_pairs and actual_pairs:
        return bool(current_pairs & actual_pairs)
    # Missing period metadata is not proof of incompatibility, but it is also
    # not used to override an explicitly different period.
    return not current_dates and not current_pairs


def _latest_actual_inventory(frame: pd.DataFrame) -> pd.DataFrame:
    """Return the newest verified ACTUAL inventory period from the timeline."""
    if frame is None or frame.empty or "stored_lbs" not in frame:
        return pd.DataFrame()
    result = normalize_frame(frame)
    if "inventory_state" not in result:
        return pd.DataFrame()
    result = result[result["inventory_state"].astype("string").str.casefold().eq("actual")].copy()
    result["stored_lbs"] = pd.to_numeric(result["stored_lbs"], errors="coerce")
    result = result.dropna(subset=["stored_lbs"])
    if result.empty:
        return result
    dates = (
        pd.to_datetime(result["reporting_date"], errors="coerce")
        if "reporting_date" in result
        else pd.Series(pd.NaT, index=result.index, dtype="datetime64[ns]")
    )
    if dates.notna().any():
        latest_date = dates.max().normalize()
        return result.loc[dates.dt.normalize().eq(latest_date)].copy()
    year_values = (
        pd.to_numeric(result["year"], errors="coerce")
        if "year" in result
        else pd.Series(pd.NA, index=result.index, dtype="Float64")
    )
    week_values = (
        pd.to_numeric(result["week"], errors="coerce")
        if "week" in result
        else pd.Series(pd.NA, index=result.index, dtype="Float64")
    )
    pairs = result.assign(_year=year_values.fillna(-1), _week=week_values.fillna(-1))
    if pairs["_year"].ge(0).any() or pairs["_week"].ge(0).any():
        latest = pairs.sort_values(["_year", "_week"]).iloc[-1]
        return result.loc[year_values.eq(latest["_year"]) & week_values.eq(latest["_week"])].copy()
    return result


def build_shared_inventory_dataset(report: WorkbookReport) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Build the shared, provenance-bearing inventory view used by KPI/charts.

    Current Week Model remains the preferred source. Forecasted Inventory
    Levels contributes only the newest ACTUAL period when Current Week Model
    has missing coverage or a zero-only placeholder that conflicts with a
    positive equivalent ACTUAL population. Rows are keyed before combining so
    the same inventory is never counted twice.
    """
    empty = _canonical_empty().copy()
    for column, default in {
        "inventory_quantity": pd.Series(dtype="float64"),
        "metric_type": pd.Series(dtype="string"),
        "source_provenance": pd.Series(dtype="string"),
        "source_sheet": pd.Series(dtype="string"),
    }.items():
        empty[column] = default
    diagnostics: dict[str, Any] = {
        "current_rows": 0,
        "current_valid_rows": 0,
        "forecast_actual_rows": 0,
        "used_forecast_fallback": False,
        "filled_from_forecast": 0,
        "filled_planned_sales": 0,
        "filled_current_week_metrics": 0,
        "warnings": [],
    }
    if report is None:
        diagnostics["warnings"].append("No workbook report is available.")
        return empty, diagnostics

    current_sheet = report.semantic_sheets.get("inventory", "Current Week Model")
    forecast_sheet = report.semantic_sheets.get("inventory_timeline", "Forecasted Inventory Levels")
    current = normalize_frame(report.frames.get(current_sheet, _canonical_empty())).copy()
    forecast_actual = _latest_actual_inventory(report.frames.get(forecast_sheet, _canonical_empty()))
    diagnostics["current_rows"] = int(len(current))
    diagnostics["forecast_actual_rows"] = int(len(forecast_actual))
    if "stored_lbs" not in current:
        current["stored_lbs"] = pd.NA
    current["stored_lbs"] = pd.to_numeric(current["stored_lbs"], errors="coerce")
    current_valid = current.dropna(subset=["stored_lbs"]).copy() if "stored_lbs" in current else current.iloc[0:0].copy()
    current_missing_inventory = current.loc[current["stored_lbs"].isna()].copy() if "stored_lbs" in current else current.iloc[0:0].copy()
    diagnostics["current_valid_rows"] = int(len(current_valid))
    diagnostics["current_missing_inventory_rows"] = int(len(current_missing_inventory))

    diagnostics["current_period"] = _period_label(current_valid)
    diagnostics["actual_period"] = _period_label(forecast_actual)
    diagnostics["period_diagnostics"] = {
        "current": _period_diagnostics(current_valid),
        "actual": _period_diagnostics(forecast_actual),
    }

    if current_valid.empty and forecast_actual.empty:
        diagnostics["warnings"].append("No verified stored-pound values were found in Current Week Model or the ACTUAL inventory timeline.")
        return empty, diagnostics

    current_positive_total = float(current_valid["stored_lbs"].sum()) if not current_valid.empty else 0.0
    actual_positive_total = float(forecast_actual["stored_lbs"].sum()) if not forecast_actual.empty else 0.0
    current_keys = {_inventory_identity_key(row) for _, row in current_valid.iterrows()}
    actual_keys = {_inventory_identity_key(row) for _, row in forecast_actual.iterrows()}
    equivalent_population = bool(current_keys & actual_keys)
    compatible_period = _periods_compatible(current_valid, forecast_actual) if not forecast_actual.empty else False
    stale_zero_placeholder = (
        not current_valid.empty
        and current_positive_total == 0
        and actual_positive_total > 0
        and equivalent_population
        and compatible_period
    )

    use_actual_as_base = current_valid.empty or stale_zero_placeholder
    if use_actual_as_base and not forecast_actual.empty and (current_valid.empty or compatible_period):
        combined = forecast_actual.copy()
        diagnostics["used_forecast_fallback"] = True
        provenance = "Forecasted Inventory Levels · ACTUAL fallback"
    else:
        combined = current_valid.copy()
        provenance = f"{current_sheet} · verified stored pounds"
        if not forecast_actual.empty and not compatible_period:
            diagnostics["warnings"].append(
                "Forecasted ACTUAL inventory was not merged because its period "
                f"({diagnostics.get('actual_period')}) differs from the selected "
                f"Current Week Model period ({diagnostics.get('current_period')}); "
                "it is not presented as current."
            )
        if stale_zero_placeholder:
            diagnostics["warnings"].append("Current Week Model contains a zero-only stored-pound result that conflicts with the compatible ACTUAL timeline; the timeline was used.")

    if not use_actual_as_base and not forecast_actual.empty and compatible_period:
        existing_keys = {_inventory_period_key(row) for _, row in combined.iterrows()}
        fill_rows = forecast_actual.loc[
            ~forecast_actual.apply(_inventory_period_key, axis=1).isin(existing_keys)
        ].copy()
        if not fill_rows.empty:
            fill_rows["source_provenance"] = "Forecasted Inventory Levels · ACTUAL coverage fill"
            combined = pd.concat([combined, fill_rows], ignore_index=True, sort=False)
            diagnostics["filled_from_forecast"] = int(len(fill_rows))

    # Keep rows whose inventory formula is genuinely unavailable when the
    # selected Current Week Model is otherwise usable.  Their planned-sales
    # value can still be reconciled from Sales by Week, while charts and
    # inventory totals continue to exclude the missing quantity rather than
    # silently converting it to zero.
    if not use_actual_as_base and not current_missing_inventory.empty:
        current_missing_inventory = current_missing_inventory.copy()
        current_missing_inventory["source_provenance"] = f"{current_sheet} · inventory value unavailable"
        combined = pd.concat([combined, current_missing_inventory], ignore_index=True, sort=False)

    if combined.empty:
        diagnostics["warnings"].append("No compatible inventory rows remain after period and metric validation.")
        return empty, diagnostics

    combined, dimension_repairs = _normalize_inventory_dimensions(combined)
    diagnostics["dimension_repairs"] = dimension_repairs
    if any(dimension_repairs.values()):
        diagnostics["warnings"].append(
            "Repaired malformed persisted product dimensions from source product labels: "
            + ", ".join(f"{field}={count}" for field, count in dimension_repairs.items() if count)
            + "."
        )
    combined["stored_lbs"] = pd.to_numeric(combined["stored_lbs"], errors="coerce")
    if "forecast_demand_lbs" not in combined:
        combined["forecast_demand_lbs"] = pd.NA
    if "planned_sales_lbs" not in combined:
        combined["planned_sales_lbs"] = pd.NA
    combined = combined.loc[
        combined["stored_lbs"].notna()
        | pd.to_numeric(combined["forecast_demand_lbs"], errors="coerce").notna()
        | pd.to_numeric(combined["planned_sales_lbs"], errors="coerce").notna()
    ].copy()
    diagnostics["selected_period"] = _period_label(combined)
    diagnostics["period_diagnostics"]["selected"] = _period_diagnostics(combined)
    incomplete_sources = {
        name: details["incomplete_pairs"]
        for name, details in diagnostics["period_diagnostics"].items()
        if details["incomplete_pairs"]
    }
    if incomplete_sources:
        diagnostics["warnings"].append(
            "Incomplete reporting period metadata was preserved: "
            + "; ".join(f"{name} ({', '.join(periods)})" for name, periods in incomplete_sources.items())
            + "."
        )
    missing_sources = {
        name: details
        for name, details in diagnostics["period_diagnostics"].items()
        if details["missing_year"] or details["missing_week"]
    }
    if missing_sources:
        diagnostics["warnings"].append(
            "Reporting period fields are missing from some retained rows: "
            + "; ".join(
                f"{name} missing year={details['missing_year']}, week={details['missing_week']}"
                for name, details in missing_sources.items()
            )
            + "."
        )

    # Planned sales are a separate workbook metric.  Current Week Model can
    # legitimately have an empty formula result, so fill only exact
    # product/variety/size/classification + crop-year/week matches from the
    # verified Sales by Week matrix.  Never infer a value from a different
    # period or turn an unavailable result into zero.
    sales_sheet = report.semantic_sheets.get("sales_source", "Sales by Week")
    sales = normalize_frame(report.frames.get(sales_sheet, _canonical_empty()))
    if not sales.empty and "planned_sales_lbs" in sales:
        sales["planned_sales_lbs"] = pd.to_numeric(sales["planned_sales_lbs"], errors="coerce")
        sales = sales.dropna(subset=["planned_sales_lbs"]).copy()
        if not sales.empty and {"year", "week"}.issubset(sales.columns) and {"year", "week"}.issubset(combined.columns):
            sales_lookup: dict[tuple[tuple[str, ...], int, int], float] = {}
            for _, sales_row in sales.iterrows():
                year_value = pd.to_numeric(sales_row.get("year"), errors="coerce")
                week_value = pd.to_numeric(sales_row.get("week"), errors="coerce")
                if pd.isna(year_value) or pd.isna(week_value):
                    continue
                key = (_inventory_identity_key(sales_row), int(year_value), int(week_value))
                sales_lookup[key] = sales_lookup.get(key, 0.0) + float(sales_row["planned_sales_lbs"])
            if sales_lookup:
                if "planned_sales_lbs" not in combined:
                    combined["planned_sales_lbs"] = pd.NA
                combined["planned_sales_lbs"] = pd.to_numeric(combined["planned_sales_lbs"], errors="coerce")
                filled_sales = 0
                for row_index, inventory_row in combined.iterrows():
                    year_value = pd.to_numeric(inventory_row.get("year"), errors="coerce")
                    week_value = pd.to_numeric(inventory_row.get("week"), errors="coerce")
                    if pd.isna(year_value) or pd.isna(week_value):
                        continue
                    lookup_key = (_inventory_identity_key(inventory_row), int(year_value), int(week_value))
                    if lookup_key in sales_lookup:
                        source_value = sales_lookup[lookup_key]
                        # Sales by Week is the authoritative plan matrix.  A
                        # cached GETPIVOTDATA zero in Current Week Model can be
                        # stale even when the exact period has a non-zero plan;
                        # overwrite it with the verified exact-match value.
                        if pd.isna(inventory_row["planned_sales_lbs"]) or float(inventory_row["planned_sales_lbs"]) != source_value:
                            combined.at[row_index, "planned_sales_lbs"] = source_value
                            filled_sales += 1
                diagnostics["filled_planned_sales"] = filled_sales
                if filled_sales:
                    combined["demand_provenance"] = combined.get("demand_provenance", pd.Series(pd.NA, index=combined.index, dtype="string"))
                    combined.loc[combined["demand_provenance"].isna() & combined["planned_sales_lbs"].notna(), "demand_provenance"] = "Sales by Week · exact year/week/product match"

    # The current-week parser defines forecast_demand_lbs and planned_sales_lbs
    # as the same workbook field. Keep that equivalence explicit for fallback
    # rows, then leave genuinely missing demand unavailable.
    if "planned_sales_lbs" not in combined:
        combined["planned_sales_lbs"] = pd.NA
    if "forecast_demand_lbs" not in combined:
        combined["forecast_demand_lbs"] = pd.NA
    combined["planned_sales_lbs"] = pd.to_numeric(combined["planned_sales_lbs"], errors="coerce")
    combined["forecast_demand_lbs"] = pd.to_numeric(combined["forecast_demand_lbs"], errors="coerce")
    if "demand_provenance" in combined:
        exact_sales = combined["demand_provenance"].astype("string").eq("Sales by Week · exact year/week/product match")
        combined.loc[exact_sales, "forecast_demand_lbs"] = combined.loc[exact_sales, "planned_sales_lbs"]
    demand_missing = combined["forecast_demand_lbs"].isna() & combined["planned_sales_lbs"].notna()
    combined.loc[demand_missing, "forecast_demand_lbs"] = combined.loc[demand_missing, "planned_sales_lbs"]
    if not combined["forecast_demand_lbs"].notna().any():
        diagnostics["warnings"].append("No verified planned-sales values matched the shared inventory period; planned sales remain unavailable.")

    # Current Week Model is the only workbook source for the contribution
    # margin and four-week forward plan used by the executive cards. When
    # inventory quantities come from a compatible ACTUAL timeline fallback,
    # those fields would otherwise disappear because the timeline contains
    # inventory only. Re-attach them by complete product identity and an
    # exact year/week pair. A different period is never used, so a Week 40
    # Current Week Model cannot be presented with Week 42 ACTUAL inventory.
    current_metric_columns = ("contribution_margin", "upcoming_demand_lbs")
    if not current.empty and not combined.empty and {"year", "week"}.issubset(combined.columns):
        current_metrics = current.copy()
        current_metrics, _ = _normalize_inventory_dimensions(current_metrics)
        for column in current_metric_columns:
            if column not in current_metrics:
                current_metrics[column] = pd.NA
        current_year = pd.to_numeric(current_metrics.get("year"), errors="coerce")
        current_week = pd.to_numeric(current_metrics.get("week"), errors="coerce")
        current_metrics = current_metrics.loc[current_year.notna() & current_week.notna()].copy()
        selected_pairs = {
            (int(year), int(week))
            for year, week in zip(
                pd.to_numeric(combined["year"], errors="coerce"),
                pd.to_numeric(combined["week"], errors="coerce"),
            )
            if pd.notna(year) and pd.notna(week)
        }
        if selected_pairs and not current_metrics.empty:
            current_metrics["_period_pair"] = list(zip(
                pd.to_numeric(current_metrics["year"], errors="coerce"),
                pd.to_numeric(current_metrics["week"], errors="coerce"),
            ))
            current_metrics = current_metrics.loc[current_metrics["_period_pair"].isin(selected_pairs)].copy()
            for column in current_metric_columns:
                if column not in combined:
                    combined[column] = pd.NA
                combined[column] = pd.to_numeric(combined[column], errors="coerce")
            current_keys = current_metrics.apply(_inventory_identity_key, axis=1)
            for row_index, inventory_row in combined.iterrows():
                year_value = pd.to_numeric(inventory_row.get("year"), errors="coerce")
                week_value = pd.to_numeric(inventory_row.get("week"), errors="coerce")
                if pd.isna(year_value) or pd.isna(week_value):
                    continue
                pair = (int(year_value), int(week_value))
                identity = _inventory_identity_key(inventory_row)
                candidates = current_metrics.loc[
                    current_metrics["_period_pair"].map(lambda value: value == pair)
                    & current_keys.map(lambda value: value == identity)
                ]
                if candidates.empty:
                    continue
                filled_any = False
                for column in current_metric_columns:
                    if pd.notna(combined.at[row_index, column]):
                        continue
                    values = pd.to_numeric(candidates[column], errors="coerce").dropna()
                    if values.empty:
                        continue
                    combined.at[row_index, column] = float(values.sum())
                    filled_any = True
                if filled_any:
                    diagnostics["filled_current_week_metrics"] += 1
            combined.drop(columns=["_period_pair"], inplace=True, errors="ignore")

    combined["inventory_quantity"] = combined["stored_lbs"]
    combined["metric_type"] = "stored_inventory"
    combined["units"] = combined.get("units", "lbs").fillna("lbs") if hasattr(combined.get("units", "lbs"), "fillna") else "lbs"
    combined["source_sheet"] = combined.get("source_sheet", provenance)
    combined["source_sheet"] = combined["source_sheet"].fillna(provenance).astype("string")
    if "source_provenance" not in combined:
        combined["source_provenance"] = provenance
    combined["source_provenance"] = combined["source_provenance"].fillna(provenance).astype("string")
    combined["inventory_state"] = combined.get("inventory_state", "Actual").fillna("Actual") if hasattr(combined.get("inventory_state", "Actual"), "fillna") else "Actual"
    dedupe_fields = [field for field in ["product", "variety", "size", "classification"] if field in combined]
    # Crop year/week is the preferred period identity.  In particular, do
    # not count a Current Week row with a missing date again when the matching
    # ACTUAL timeline row carries the same year/week and a concrete date.
    if {"year", "week"}.issubset(combined.columns) and combined[["year", "week"]].notna().any(axis=None):
        dedupe_fields.extend(field for field in ["year", "week"] if field in combined)
    elif "reporting_date" in combined:
        dedupe_fields.append("reporting_date")
    combined = combined.drop_duplicates(subset=dedupe_fields, keep="first").reset_index(drop=True)
    return combined, diagnostics


def report_to_frame(report: WorkbookReport) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for item in report.sheet_reports.values():
        formula_cells = getattr(item, "formula_cells", 0)
        formula_errors = getattr(item, "formula_errors", 0)
        missing_formula_results = getattr(item, "missing_formula_results", 0)
        error_cells = getattr(item, "formula_error_cells", None)
        missing_cells = getattr(item, "missing_formula_cells", None)
        # Reports cached by an older parser may not have the newer cell lists.
        # Keep the counts, but say that locations were not captured rather than
        # fabricating an empty result.
        error_cell_label = ", ".join(error_cells) if error_cells else ("Not captured by cached parser" if formula_errors else "None")
        missing_cell_label = ", ".join(missing_cells) if missing_cells else ("Not captured by cached parser" if missing_formula_results else "None")
        rows.append({
            "Worksheet": getattr(item, "name", "Unknown worksheet"),
            "Status": getattr(item, "status", "Unknown status"),
            "Use": getattr(item, "semantic", None) or "Deferred",
            "Rows": getattr(item, "row_count", 0), "Elapsed ms": round(getattr(item, "elapsed_ms", 0.0), 1),
            "Formula cells": formula_cells, "Formula errors": formula_errors,
            "Missing cached results": missing_formula_results,
            "Formula error cells": error_cell_label,
            "Missing cached cells": missing_cell_label,
            "Missing values": ", ".join(f"{field} ({count})" for field, count in getattr(item, "missing_values", {}).items()) or "None",
        })
    return pd.DataFrame(rows)


def timings_to_frame(report: WorkbookReport) -> pd.DataFrame:
    return pd.DataFrame([{"Stage": key.replace("_", " ").title(), "Elapsed ms": round(value, 1)} for key, value in report.timings.items()])
