"""Pure Python Meteorological Data Converter & QA/QC Validator for AERMOD.

Converts onsite weather data from Excel (.xlsx) to AERMOD-ready surface (.sfc)
and profile (.pfl) meteorological files.

Includes comprehensive Meteorological QA/QC auditing:
- Detects missing/corrupt values and sentinel codes (-999, -99, 999, CALM, N/A)
- Flags physical out-of-bounds extremes with exact Excel row numbers
- Identifies unit confusions (Kelvin vs Celsius, km/h vs m/s, Fahrenheit)
- Audits timestamp continuity, duplicate hours, and time gaps
- Auto-imputes minor isolated missing values with adjacent hour interpolation

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

from dataclasses import dataclass, field
from datetime import datetime
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd


# Sentinel codes commonly used in Indian and international met datasets
SENTINEL_NUMBERS = {-999, -999.0, -9999, -9999.0, -99, -99.0, 999, 999.0, 9999, 9999.0, 99.9, 999.9}
SENTINEL_STRINGS = {
    "calm", "n/a", "na", "null", "none", "--", "---", "-", "#value!",
    "#n/a", "fault", "err", "error", "inv", "nan", "missing", "nd", "nil"
}

# Column alias mapping for case-insensitive matching with unit stripping
COLUMN_ALIASES: Dict[str, List[str]] = {
    "datetime": [
        "datetime", "date_time", "timestamp", "date", "time", "datum", "dt",
        "date & time", "date and time", "date/time", "date-time"
    ],
    "wd": [
        "wd", "wind_dir", "wind_direction", "direction", "dir", "wdir",
        "wind direction (deg)", "wind direction(deg)", "wd (deg)", "wd(deg)",
        "wind dir", "wind_dir_deg", "wd_deg"
    ],
    "ws": [
        "ws", "wind_speed", "wind_spd", "speed", "spd", "wspd",
        "wind speed (m/s)", "wind speed(m/s)", "ws (m/s)", "ws(m/s)",
        "wind_speed_ms", "ws_ms", "wind speed"
    ],
    "temp_c": [
        "temp_c", "temp", "temperature", "temperature_c", "t_c", "t", "tempc",
        "temperature (c)", "temperature (°c)", "temp (c)", "temp (°c)",
        "temp_celsius", "ambient_temp", "ambient temperature"
    ],
    "rh": [
        "rh", "relative_humidity", "rel_humidity", "humidity", "rel_hum",
        "rh (%)", "relative humidity (%)", "rel humidity (%)", "humidity (%)",
        "rh_percent", "rel_humidity_pct"
    ],
    "cloud": [
        "cloud", "cloud_cover", "ccvr", "clouds", "cloudcover", "sky_cover", "cvr",
        "cloud cover (tenths)", "cloud (tenths)", "cloud_cover_tenths",
        "cloud (oktas)", "cloud_oktas", "oktas", "cloud cover (oktas)",
        "cloud (octas)", "cloud_octas", "octas", "cloud cover (octas)",
        "cloud cover (%)", "cloud (%)", "total cloud cover"
    ],
}


@dataclass
class MetQAQCFinding:
    """A single diagnostic observation from the meteorological audit."""
    severity: str          # 'FATAL', 'WARNING', or 'INFO'
    excel_row: Optional[int]  # 1-indexed Excel row number (Row 1 = header, Row 2 = data[0])
    column: str            # Meteorological parameter name
    value: Any             # Offending raw value
    message: str           # Detailed diagnostic description and recommendation


@dataclass
class MetQAQCReport:
    """Comprehensive meteorological audit and validation report."""
    is_valid: bool
    total_rows: int
    findings: List[MetQAQCFinding] = field(default_factory=list)

    @property
    def fatal_errors(self) -> List[MetQAQCFinding]:
        return [f for f in self.findings if f.severity == "FATAL"]

    @property
    def warnings(self) -> List[MetQAQCFinding]:
        return [f for f in self.findings if f.severity == "WARNING"]

    @property
    def info_messages(self) -> List[MetQAQCFinding]:
        return [f for f in self.findings if f.severity == "INFO"]

    def summary_text(self) -> str:
        """Return formatted multi-line human-readable QA/QC audit report."""
        lines = [
            "================================================================================",
            "METEOROLOGICAL DATA QA/QC AUDIT REPORT",
            "================================================================================",
            f"Total Data Rows Evaluated: {self.total_rows}",
            f"Status: {'FAILED - ACTION REQUIRED' if not self.is_valid else 'PASSED'}",
            f"Summary: {len(self.fatal_errors)} Fatal Error(s), {len(self.warnings)} Warning(s), {len(self.info_messages)} Info Note(s)",
            "--------------------------------------------------------------------------------",
        ]

        if self.fatal_errors:
            lines.append("❌ FATAL ERRORS (AERMOD execution blocked until fixed in Excel):")
            for f in self.fatal_errors:
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  • {row_str} {f.column}: {f.message} (Value: {f.value!r})")
            lines.append("--------------------------------------------------------------------------------")

        if self.warnings:
            lines.append("⚠️ WARNINGS & POTENTIAL DATA ABSURDITIES:")
            for f in self.warnings[:25]:  # Limit display to top 25
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  • {row_str} {f.column}: {f.message} (Value: {f.value!r})")
            if len(self.warnings) > 25:
                lines.append(f"  ... and {len(self.warnings) - 25} more warnings.")
            lines.append("--------------------------------------------------------------------------------")

        if self.info_messages and len(self.info_messages) <= 10:
            lines.append("ℹ️ AUTOMATIC ADJUSTMENTS & INFO:")
            for f in self.info_messages:
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  • {row_str} {f.column}: {f.message}")
            lines.append("--------------------------------------------------------------------------------")

        lines.append("================================================================================")
        return "\n".join(lines)


class MetValidationError(ValueError):
    """Raised when meteorological Excel file contains unrecoverable errors."""

    def __init__(self, message: str, report: MetQAQCReport):
        super().__init__(message)
        self.report = report
        self.errors = report.fatal_errors
        self.warnings = report.warnings

    def __str__(self) -> str:
        return f"{super().__str__()}\n\n{self.report.summary_text()}"


class MetConversionTuple(tuple):
    """2-tuple containing (sfc_path, pfl_path) with attached QA/QC report."""

    def __new__(cls, sfc_path: Path, pfl_path: Path, report: Optional[MetQAQCReport] = None):
        obj = super().__new__(cls, (sfc_path, pfl_path))
        obj.sfc_path = sfc_path
        obj.pfl_path = pfl_path
        obj.report = report
        return obj


def _clean_header(name: str) -> str:
    """Normalize header string for fuzzy alias comparison."""
    return re.sub(r"[^a-z0-9]", "", str(name).strip().lower())


def _resolve_column(df_columns: List[str], expected_key: str) -> Optional[str]:
    """Find matching column name in DataFrame using alias list (case-insensitive)."""
    norm_cols = {_clean_header(c): c for c in df_columns}
    aliases = COLUMN_ALIASES.get(expected_key, [expected_key])
    for alias in aliases:
        cleaned_alias = _clean_header(alias)
        if cleaned_alias in norm_cols:
            return norm_cols[cleaned_alias]
    return None


def _is_sentinel_missing(val: Any) -> bool:
    """Check if value represents a missing or error sentinel."""
    if val is None or pd.isna(val):
        return True
    if isinstance(val, (int, float)):
        return val in SENTINEL_NUMBERS or np.isnan(val)
    val_str = str(val).strip().lower()
    return val_str in SENTINEL_STRINGS


def _interpolate_wind_direction(wd_series: pd.Series, limit: int = 3) -> pd.Series:
    """Interpolate missing wind directions using vector decomposition.

    Prevents erroneous 180-degree interpolation between 350 deg and 10 deg.
    Converts angles to unit vectors (x = sin(rad), y = cos(rad)),
    interpolates x and y linearly, and reconstructs angles via atan2.
    """
    rad = np.radians(wd_series)
    sin_s = np.sin(rad)
    cos_s = np.cos(rad)

    sin_interp = sin_s.interpolate(method="linear", limit=limit).bfill().ffill()
    cos_interp = cos_s.interpolate(method="linear", limit=limit).bfill().ffill()

    interp_rad = np.arctan2(sin_interp, cos_interp)
    interp_deg = (np.degrees(interp_rad) + 360.0) % 360.0
    # Map 0.0 to 360.0 as standard in meteorological azimuth
    interp_deg = interp_deg.replace(0.0, 360.0)
    return interp_deg


def validate_and_clean_met_dataframe(
    df: pd.DataFrame,
    matched_cols: Dict[str, str],
    dayfirst: bool = True,
    date_format: Optional[str] = None,
    hour_convention: str = "end_of_hour",
) -> Tuple[pd.DataFrame, MetQAQCReport]:
    """Perform rigorous physical range and continuity QA/QC on met data.

    Points to exact Excel row numbers (header is Row 1, data row i is Row i + 2).

    Args:
        df: Input DataFrame.
        matched_cols: Dictionary mapping standard names to actual columns.
        dayfirst: Whether to interpret the first value in ambiguous dates as the day (DD/MM/YYYY).
        date_format: Optional explicit strftime format string (e.g. "%d/%m/%Y %H:%M").
        hour_convention: Timestamp convention: 'end_of_hour' (default, 00:00 = Hour 24 prev day)
            or 'start_of_hour' (00:00 = Hour 1 same day).

    Returns:
        Tuple of (cleaned_df, qa_qc_report)
    """
    total_rows = len(df)
    findings: List[MetQAQCFinding] = []
    clean_df = df.copy()

    # -------------------------------------------------------------------------
    # 1. Datetime Audit
    # -------------------------------------------------------------------------
    dt_col = matched_cols["datetime"]
    parsed_dates: List[Optional[datetime]] = []

    for idx, raw_val in enumerate(df[dt_col]):
        excel_row = idx + 2
        if _is_sentinel_missing(raw_val):
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="datetime",
                    value=raw_val,
                    message="Missing or empty datetime cell. Every hourly record requires a valid timestamp.",
                )
            )
            parsed_dates.append(None)
            continue

        try:
            raw_str = str(raw_val).strip()
            # If text starts with 4-digit year (e.g. 2025-01-02, 2025/01/02, 2025.01.02, 20250102),
            # force dayfirst=False so Jan 2 is not read as Feb 1
            effective_dayfirst = dayfirst
            if re.match(r"^\d{4}[-/. ]", raw_str) or re.match(r"^\d{8}\b", raw_str):
                effective_dayfirst = False

            if date_format:
                parsed = pd.to_datetime(raw_val, format=date_format)
            else:
                parsed = pd.to_datetime(raw_val, dayfirst=effective_dayfirst)
            parsed_dates.append(parsed.to_pydatetime() if hasattr(parsed, "to_pydatetime") else parsed)
        except Exception:
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="datetime",
                    value=raw_val,
                    message="Cannot parse timestamp. Supported formats: YYYY-MM-DD HH:MM, DD/MM/YYYY HH:MM, MM/DD/YYYY HH:MM.",
                )
            )
            parsed_dates.append(None)

    # Check chronological order, duplicates, and gaps for valid dates
    valid_indices = [i for i, d in enumerate(parsed_dates) if d is not None]
    seen_dates = set()
    for pos, i in enumerate(valid_indices):
        d = parsed_dates[i]
        excel_row = i + 2

        if d in seen_dates:
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="datetime",
                    value=str(d),
                    message=f"Duplicate timestamp '{d}'. Each observation hour must be distinct.",
                )
            )
        seen_dates.add(d)

        if pos > 0:
            prev_i = valid_indices[pos - 1]
            prev_d = parsed_dates[prev_i]
            if d < prev_d:
                findings.append(
                    MetQAQCFinding(
                        severity="FATAL",
                        excel_row=excel_row,
                        column="datetime",
                        value=str(d),
                        message=f"Timestamp '{d}' is earlier than previous row timestamp '{prev_d}' (out of chronological order).",
                    )
                )
            else:
                gap_hours = (d - prev_d).total_seconds() / 3600.0
                if gap_hours > 1.1:
                    findings.append(
                        MetQAQCFinding(
                            severity="WARNING",
                            excel_row=excel_row,
                            column="datetime",
                            value=f"{gap_hours:.1f} hrs gap",
                            message=f"Gap of {int(gap_hours)} hour(s) detected between Row {prev_i + 2} ({prev_d}) and Row {excel_row} ({d}). AERMOD assumes continuous hourly meteorology.",
                        )
                    )

    # Check if first timestamp starts at midnight 00:00 (only relevant for end_of_hour convention)
    is_start_of_hour = str(hour_convention).strip().lower() in ("start_of_hour", "start", "0_indexed")
    if valid_indices and not is_start_of_hour:
        first_idx = valid_indices[0]
        first_d = parsed_dates[first_idx]
        if first_d.hour == 0 and first_d.minute == 0:
            prev_day = first_d.date() - pd.Timedelta(days=1).to_pytimedelta()
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=first_idx + 2,
                    column="datetime",
                    value=str(first_d),
                    message=(
                        f"First record starts at 00:00 ({first_d}). Under default 'End of Hour' convention, "
                        f"00:00 is treated as Hour 24 of the preceding day ({prev_day}), "
                        f"which shifts full-year datasets into the previous calendar year. "
                        f"If 00:00 represents the observation beginning at midnight, select 'Start of Hour' (00:00 = Hour 1)."
                    ),
                )
            )

    # -------------------------------------------------------------------------
    # 2. Temperature Audit (temp_c)
    # -------------------------------------------------------------------------
    temp_col = matched_cols["temp_c"]
    temp_vals = []
    for idx, raw_val in enumerate(df[temp_col]):
        excel_row = idx + 2
        if _is_sentinel_missing(raw_val):
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="temp_c",
                    value=raw_val,
                    message="Missing sentinel detected in temperature. Will be auto-imputed from adjacent hours.",
                )
            )
            temp_vals.append(np.nan)
            continue

        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="temp_c",
                    value=raw_val,
                    message=f"Non-numeric temperature value '{raw_val}'.",
                )
            )
            temp_vals.append(np.nan)
            continue

        # Physical bounds checks
        if val > 180.0:
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="temp_c",
                    value=val,
                    message=f"Temperature is {val}°C (>180°C). This was likely recorded in Kelvin (e.g. {val} K = {val - 273.15:.1f}°C)! AERMOD requires Celsius.",
                )
            )
        elif 60.0 < val <= 180.0:
            c_conv = (val - 32.0) * (5.0 / 9.0)
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="temp_c",
                    value=val,
                    message=f"Abnormally high temperature ({val}°C). Values in this range typically indicate Fahrenheit ({val}°F = {c_conv:.1f}°C). Check your units.",
                )
            )
        elif val < -50.0:
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="temp_c",
                    value=val,
                    message=f"Temperature is {val}°C (below realistic ambient air limits of -50°C).",
                )
            )

        temp_vals.append(val)

    # -------------------------------------------------------------------------
    # 3. Wind Speed Audit (ws)
    # -------------------------------------------------------------------------
    ws_col = matched_cols["ws"]
    ws_vals = []
    for idx, raw_val in enumerate(df[ws_col]):
        excel_row = idx + 2
        # Special check for 'CALM' string in wind speed
        if isinstance(raw_val, str) and raw_val.strip().lower() == "calm":
            findings.append(
                MetQAQCFinding(
                    severity="INFO",
                    excel_row=excel_row,
                    column="ws",
                    value=raw_val,
                    message="'CALM' wind speed recorded. Converted to AERMOD minimum threshold (0.5 m/s).",
                )
            )
            ws_vals.append(0.5)
            continue

        if _is_sentinel_missing(raw_val):
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="ws",
                    value=raw_val,
                    message="Missing sentinel detected in wind speed. Will be auto-imputed.",
                )
            )
            ws_vals.append(np.nan)
            continue

        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="ws",
                    value=raw_val,
                    message=f"Non-numeric wind speed value '{raw_val}'.",
                )
            )
            ws_vals.append(np.nan)
            continue

        if val < 0.0:
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="ws",
                    value=val,
                    message=f"Negative wind speed ({val} m/s) is physically impossible.",
                )
            )
        elif val > 45.0:
            kmh_eq = val * 3.6
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="ws",
                    value=val,
                    message=f"Wind speed {val} m/s is abnormally high (>45 m/s or {kmh_eq:.1f} km/h). If your anemometer records in km/h or knots, convert to m/s (1 m/s = 3.6 km/h).",
                )
            )
        elif 0.0 <= val < 0.5:
            findings.append(
                MetQAQCFinding(
                    severity="INFO",
                    excel_row=excel_row,
                    column="ws",
                    value=val,
                    message=f"Calm wind speed ({val:.2f} m/s) detected.",
                )
            )

        ws_vals.append(val)

    # -------------------------------------------------------------------------
    # 4. Wind Direction Audit (wd)
    # -------------------------------------------------------------------------
    wd_col = matched_cols["wd"]
    wd_vals = []
    for idx, raw_val in enumerate(df[wd_col]):
        excel_row = idx + 2
        if _is_sentinel_missing(raw_val):
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="wd",
                    value=raw_val,
                    message="Missing sentinel detected in wind direction. Will be auto-imputed.",
                )
            )
            wd_vals.append(np.nan)
            continue

        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=excel_row,
                    column="wd",
                    value=raw_val,
                    message=f"Non-numeric wind direction value '{raw_val}'.",
                )
            )
            wd_vals.append(np.nan)
            continue

        if val < 0.0 or val > 360.0:
            wrapped = val % 360.0
            if wrapped == 0.0:
                wrapped = 360.0
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="wd",
                    value=val,
                    message=f"Wind direction {val}° is outside azimuth [0°, 360°]. Wrapped to {wrapped:.1f}°.",
                )
            )

        wd_vals.append(val)

    # Check for prolonged consecutive missing periods (>= 4 hours) in wind
    consec_ws = 0
    for idx, v in enumerate(ws_vals):
        if np.isnan(v):
            consec_ws += 1
            if consec_ws == 4:
                findings.append(
                    MetQAQCFinding(
                        severity="WARNING",
                        excel_row=idx + 2,
                        column="ws",
                        value=">=4 missing",
                        message="Extended gap in wind speed (>= 4 consecutive hours). "
                                "Linear interpolation over extended gaps may compromise EIA validity; "
                                "consider using AERMET with onsite/NWS data for regulatory submissions.",
                    )
                )
        else:
            consec_ws = 0

    consec_wd = 0
    for idx, v in enumerate(wd_vals):
        if np.isnan(v):
            consec_wd += 1
            if consec_wd == 4:
                findings.append(
                    MetQAQCFinding(
                        severity="WARNING",
                        excel_row=idx + 2,
                        column="wd",
                        value=">=4 missing",
                        message="Extended gap in wind direction (>= 4 consecutive hours). "
                                "Vector interpolation over extended gaps may compromise EIA validity; "
                                "consider using AERMET with onsite/NWS data for regulatory submissions.",
                    )
                )
        else:
            consec_wd = 0

    # -------------------------------------------------------------------------
    # 5. Relative Humidity Audit (rh)
    # -------------------------------------------------------------------------
    rh_col = matched_cols["rh"]
    rh_vals = []
    for idx, raw_val in enumerate(df[rh_col]):
        excel_row = idx + 2
        if _is_sentinel_missing(raw_val):
            rh_vals.append(np.nan)
            continue

        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            rh_vals.append(np.nan)
            continue

        if val < 0.0 or val > 100.0:
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="rh",
                    value=val,
                    message=f"Relative humidity {val}% outside [0%, 100%]. Clamped to bounds.",
                )
            )

        rh_vals.append(val)

    # -------------------------------------------------------------------------
    # 6. Cloud Cover Audit (cloud)
    # -------------------------------------------------------------------------
    cloud_col = matched_cols["cloud"]
    cloud_vals = []
    for idx, raw_val in enumerate(df[cloud_col]):
        excel_row = idx + 2
        if _is_sentinel_missing(raw_val):
            cloud_vals.append(np.nan)
            continue

        try:
            val = float(raw_val)
        except (ValueError, TypeError):
            cloud_vals.append(np.nan)
            continue

        if val < 0.0:
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="cloud",
                    value=val,
                    message=f"Negative cloud cover {val}. Reset to 0.",
                )
            )
        elif val > 100.0:
            findings.append(
                MetQAQCFinding(
                    severity="WARNING",
                    excel_row=excel_row,
                    column="cloud",
                    value=val,
                    message=f"Cloud cover {val} exceeds 100%. Clamped to 100%.",
                )
            )

        cloud_vals.append(val)

    # Build clean dataframe series with intelligent interpolation of minor gaps
    clean_df["_clean_dt"] = parsed_dates
    clean_df["_clean_temp"] = pd.Series(temp_vals).interpolate(method="linear", limit=3).bfill().ffill()
    clean_df["_clean_ws"] = pd.Series(ws_vals).interpolate(method="linear", limit=3).bfill().ffill()
    clean_df["_clean_wd"] = _interpolate_wind_direction(pd.Series(wd_vals), limit=3)
    clean_df["_clean_rh"] = pd.Series(rh_vals).fillna(50.0).clip(0.0, 100.0)
    clean_df["_clean_cloud"] = pd.Series(cloud_vals).fillna(0.0).clip(0.0, 100.0)

    # Determine validation status: valid if NO fatal errors
    is_valid = not any(f.severity == "FATAL" for f in findings)
    report = MetQAQCReport(is_valid=is_valid, total_rows=total_rows, findings=findings)

    return clean_df, report


def validate_met_excel(
    xlsx_path: Union[str, Path],
    dayfirst: bool = True,
    date_format: Optional[str] = None,
    cloud_unit: str = "auto",
    hour_convention: str = "end_of_hour",
) -> MetQAQCReport:
    """Run standalone QA/QC audit on a meteorological Excel file without generating files.

    Args:
        xlsx_path: Path to the input .xlsx file.
        dayfirst: Whether to interpret the first value in ambiguous dates as the day.
        date_format: Optional explicit strftime format string (e.g. "%d/%m/%Y %H:%M").
        cloud_unit: Unit system for cloud cover: 'auto', 'tenths', 'oktas', or 'percent'.

    Returns:
        MetQAQCReport with all findings, fatal errors, and warnings.
    """
    xlsx_file = Path(xlsx_path).resolve()
    if not xlsx_file.is_file():
        raise FileNotFoundError(f"Meteorological Excel file not found: {xlsx_file}")

    try:
        df = pd.read_excel(xlsx_file, engine="openpyxl")
    except Exception as exc:
        rep = MetQAQCReport(is_valid=False, total_rows=0)
        rep.findings.append(
            MetQAQCFinding(
                severity="FATAL",
                excel_row=None,
                column="File",
                value=str(xlsx_file.name),
                message=f"Failed to open/read Excel file: {exc}",
            )
        )
        return rep

    if df.empty:
        rep = MetQAQCReport(is_valid=False, total_rows=0)
        rep.findings.append(
            MetQAQCFinding(
                severity="FATAL",
                excel_row=None,
                column="File",
                value="Empty",
                message="Excel spreadsheet contains no data rows.",
            )
        )
        return rep

    matched_cols: Dict[str, str] = {}
    missing_cols: List[str] = []
    for key in ("datetime", "wd", "ws", "temp_c", "rh", "cloud"):
        col = _resolve_column(df.columns.tolist(), key)
        if col is not None:
            matched_cols[key] = col
        else:
            missing_cols.append(key)

    if missing_cols:
        rep = MetQAQCReport(is_valid=False, total_rows=len(df))
        avail = ", ".join(f"'{c}'" for c in df.columns)
        for m in missing_cols:
            rep.findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=1,
                    column=m,
                    value="Missing",
                    message=f"Column for '{m}' could not be identified among available headers: [{avail}].",
                )
            )
        return rep

    _, report = validate_and_clean_met_dataframe(
        df, matched_cols, dayfirst=dayfirst, date_format=date_format, hour_convention=hour_convention
    )
    return report


def excel_to_sfc_pfl(
    xlsx_path: Union[str, Path],
    out_dir: Union[str, Path],
    lat: float,
    lon: float,
    site_name: str = "SITE",
    dayfirst: bool = True,
    date_format: Optional[str] = None,
    cloud_unit: str = "auto",
    hour_convention: str = "end_of_hour",
) -> Tuple[Path, Path]:
    """Convert an Excel meteorological file to AERMOD .sfc and .pfl files with QA/QC validation.

    Expected columns in Excel file (case-insensitive matching):
    - datetime: Date and time timestamps
    - wd: Wind direction in degrees (0-360)
    - ws: Wind speed in m/s
    - temp_c: Ambient temperature in degrees Celsius
    - rh: Relative humidity in percent (0-100)
    - cloud: Cloud cover in tenths (0-10), oktas (0-8), or percentage (0-100)

    Args:
        xlsx_path: Path to the input .xlsx file.
        out_dir: Output directory where .sfc and .pfl files will be created.
        lat: Site latitude in decimal degrees (-90.0 to 90.0).
        lon: Site longitude in decimal degrees (-180.0 to 180.0).
        site_name: Station/site name identifier (up to 8 alphanumeric chars).
        dayfirst: Whether to interpret the first value in ambiguous dates as the day.
        date_format: Optional explicit strftime format string (e.g. "%d/%m/%Y %H:%M").
        cloud_unit: Unit system for cloud cover: 'auto', 'tenths', 'oktas', or 'percent'.

    Returns:
        MetConversionTuple of (sfc_path, pfl_path) which unpacks as a 2-tuple,
        and has an attached .report attribute containing the full MetQAQCReport.

    Raises:
        FileNotFoundError: If xlsx_path does not exist.
        MetValidationError (subclass of ValueError): If required columns are missing
            or fatal physical errors exist in the dataset.
    """
    xlsx_file = Path(xlsx_path).resolve()
    if not xlsx_file.is_file():
        raise FileNotFoundError(f"Meteorological Excel file not found: {xlsx_file}")

    out_directory = Path(out_dir).resolve()
    out_directory.mkdir(parents=True, exist_ok=True)

    clean_site = "".join(c for c in str(site_name) if c.isalnum() or c == "_")[:8].upper() or "SITE"

    try:
        df = pd.read_excel(xlsx_file, engine="openpyxl")
    except Exception as exc:
        raise ValueError(f"Failed to read Excel file '{xlsx_file}': {exc}") from exc

    if df.empty:
        raise ValueError(f"Excel file '{xlsx_file}' contains no data rows.")

    # Map expected columns
    matched_cols: Dict[str, str] = {}
    missing_cols: List[str] = []
    for key in ("datetime", "wd", "ws", "temp_c", "rh", "cloud"):
        col = _resolve_column(df.columns.tolist(), key)
        if col is not None:
            matched_cols[key] = col
        else:
            missing_cols.append(key)

    if missing_cols:
        avail = ", ".join(f"'{c}'" for c in df.columns)
        missing_str = ", ".join(f"'{m}'" for m in missing_cols)
        rep = MetQAQCReport(is_valid=False, total_rows=len(df))
        for m in missing_cols:
            rep.findings.append(
                MetQAQCFinding(
                    severity="FATAL",
                    excel_row=1,
                    column=m,
                    value="Missing",
                    message=f"Missing column '{m}'. Available: [{avail}].",
                )
            )
        raise MetValidationError(
            f"Missing required meteorological column(s): {missing_str}. Available headers: [{avail}].",
            report=rep,
        )

    # Perform comprehensive QA/QC Audit
    clean_df, report = validate_and_clean_met_dataframe(
        df, matched_cols, dayfirst=dayfirst, date_format=date_format, hour_convention=hour_convention
    )

    # If any FATAL errors exist, abort conversion and point specifically to the errors
    if not report.is_valid:
        n_fatal = len(report.fatal_errors)
        err_msg = (
            f"Meteorological validation failed with {n_fatal} FATAL error(s). "
            f"Please correct the data in '{xlsx_file.name}'."
        )
        raise MetValidationError(err_msg, report=report)

    # 1. Parse Datetime & Hour (AERMOD 1-24 convention)
    dt_series = pd.Series(clean_df["_clean_dt"])
    raw_hours = dt_series.dt.hour.to_numpy()

    # Check if a dedicated 'hour' column with 1-24 already exists
    hour_col = _resolve_column(df.columns.tolist(), "hour")
    if hour_col and df[hour_col].min() >= 1 and df[hour_col].max() <= 24:
        hours = df[hour_col].astype(int).to_numpy()
        dt_adjusted = dt_series
    elif str(hour_convention).strip().lower() in ("start_of_hour", "start", "0_indexed"):
        # 00:00 = Hour 1, 23:00 = Hour 24 (no day shift needed)
        hours = raw_hours + 1
        dt_adjusted = dt_series
    else:
        # Default: "end_of_hour" (01:00 = Hour 1, ..., 23:00 = Hour 23, 00:00 = Hour 24 of previous day)
        hours = np.where(raw_hours == 0, 24, raw_hours)
        dt_adjusted = dt_series.copy()
        mask_midnight = (raw_hours == 0)
        if mask_midnight.any():
            # In meteorological convention, midnight 00:00 is Hour 24 of the PRECEDING day.
            # Subtract 1 day so that dates and Julian days run monotonically 1..24 for each day.
            dt_adjusted.loc[mask_midnight] = dt_series.loc[mask_midnight] - pd.Timedelta(days=1)
        if len(raw_hours) > 0 and raw_hours[0] == 0:
            import warnings
            warnings.warn(
                "First met record starts at 00:00. Under 'End of Hour' convention, 00:00 shifts to Hour 24 of previous day. "
                "Consider selecting 'Start of Hour' if dataset begins at midnight.",
                UserWarning,
                stacklevel=2,
            )

    years = dt_adjusted.dt.year.to_numpy()
    months = dt_adjusted.dt.month.to_numpy()
    days = dt_adjusted.dt.day.to_numpy()
    if hasattr(dt_adjusted.dt, "day_of_year"):
        jdays = dt_adjusted.dt.day_of_year.to_numpy()
    else:
        jdays = dt_adjusted.dt.dayofyear.to_numpy()

    # 2. Temperature in Celsius and Kelvin
    t_c = clean_df["_clean_temp"].to_numpy(dtype=float)
    temp_k = t_c + 273.15

    # 3. Wind speed: allow calm winds (0.0 m/s) so AERMOD calm-hour processing applies;
    # cap maximum to 50.0 m/s
    ws = np.clip(clean_df["_clean_ws"].to_numpy(dtype=float), 0.0, 50.0)

    # 4. Wind direction: handle wd % 360, zero converted to 360
    wd = clean_df["_clean_wd"].to_numpy(dtype=float) % 360.0
    wd = np.where(wd == 0.0, 360.0, wd)

    # 5. Cloud cover: convert to tenths (0-10)
    cloud_raw = clean_df["_clean_cloud"].to_numpy(dtype=float)
    max_cloud = float(np.nanmax(cloud_raw)) if len(cloud_raw) > 0 else 0.0
    c_unit = str(cloud_unit).strip().lower() if cloud_unit else "auto"
    header_lower = matched_cols["cloud"].lower()

    if c_unit == "oktas" or (c_unit == "auto" and any(k in header_lower for k in ("okta", "octa"))):
        ccvr = np.clip(np.round(cloud_raw * (10.0 / 8.0)), 0, 10).astype(int)
    elif c_unit in ("percent", "%") or (c_unit == "auto" and ("%" in header_lower or "percent" in header_lower or max_cloud > 10.0)):
        ccvr = np.clip(np.round(cloud_raw / 10.0), 0, 10).astype(int)
    else:
        # Default tenths (0-10) without falsely scaling when max_cloud <= 8
        ccvr = np.clip(np.round(cloud_raw), 0, 10).astype(int)

    # 6. Relative humidity
    rh = np.clip(clean_df["_clean_rh"].to_numpy(dtype=float), 0.0, 100.0)

    # =========================================================================
    # Boundary Layer Parameters (Screening Defaults)
    # =========================================================================
    n_rows = len(df)
    z0 = 0.1000
    albedo = 0.20
    bowen = 1.00
    zref_wind = 10.0
    zref_temp = 2.0
    von_karman = 0.40
    g = 9.81
    rho_cp = 1205.0

    ln_z_ratio = math.log(zref_wind / z0)
    ws_eff_ustar = np.maximum(ws, 0.20)
    ustar = np.clip((von_karman * ws_eff_ustar) / ln_z_ratio, 0.05, 3.0)

    is_day = (hours >= 7) & (hours <= 18)
    h_flux = np.where(is_day, 150.0 * (1.0 - 0.05 * ccvr), -15.0)

    l_m = np.zeros(n_rows, dtype=float)
    denom = von_karman * g * h_flux
    valid_denom = np.abs(denom) > 1e-4
    l_m[valid_denom] = - (rho_cp * temp_k[valid_denom] * (ustar[valid_denom] ** 3)) / denom[valid_denom]
    l_m = np.where(is_day, np.clip(l_m, -500.0, -10.0), np.clip(l_m, 10.0, 500.0))

    zic = np.where(is_day, 1000.0, -999.0)
    safe_zic = np.where(is_day, 1000.0, 0.0)
    safe_flux = np.where(is_day, np.maximum(h_flux, 0.0), 0.0)
    wstar_calc = np.maximum(0.1, (g * safe_flux * safe_zic / (rho_cp * temp_k)) ** (1.0 / 3.0))
    wstar = np.where(is_day, wstar_calc, -9.000)
    vptg = np.where(is_day, 0.020, -9.000)

    zim = np.clip(2400.0 * (ustar ** 1.5), 200.0, 1500.0)

    sfc_path = out_directory / f"{site_name.lower()}.sfc"
    pfl_path = out_directory / f"{site_name.lower()}.pfl"

    # Write .sfc file
    lat_card = "N" if lat >= 0 else "S"
    lon_card = "E" if lon >= 0 else "W"
    sfc_header = (
        f"  {abs(lat):6.3f}{lat_card}  {abs(lon):6.3f}{lon_card}  "
        f"UA_ID:  {clean_site}  SF_ID:  {clean_site}  OS_ID:  {clean_site}  "
        f"VERSION: 23132  SCREENING_DIAGNOSTIC\n"
    )

    sfc_lines = [sfc_header]
    for i in range(n_rows):
        yr_2d = int(years[i] % 100)
        mo = int(months[i])
        dy = int(days[i])
        jd = int(jdays[i])
        hr = int(hours[i])
        h_val = float(h_flux[i])
        us_val = float(ustar[i])
        ws_star = float(wstar[i])
        vptg_val = float(vptg[i])
        zic_val = float(zic[i])
        zim_val = float(zim[i])
        l_val = float(l_m[i])
        ws_val = float(ws[i])
        wd_val = float(wd[i])
        tk_val = float(temp_k[i])
        rh_val = float(rh[i])
        cc_val = int(ccvr[i])

        line = (
            f" {yr_2d:02d} {mo:02d} {dy:02d} {jd:3d} {hr:2d} "
            f"{h_val:7.1f} {us_val:7.3f} {ws_star:7.3f} {vptg_val:7.3f} "
            f"{zic_val:7.0f}. {zim_val:6.0f}. {l_val:7.1f} {z0:7.4f} "
            f"{bowen:6.2f} {albedo:6.2f} {ws_val:7.2f} {wd_val:6.1f} "
            f"{zref_wind:6.1f} {tk_val:7.1f} {zref_temp:6.1f}      "
            f"0   0.00 {rh_val:6.1f} 1013.2 {cc_val:5d}  NAD-OS  NO\n"
        )
        sfc_lines.append(line)

    sfc_path.write_text("".join(sfc_lines), encoding="ascii")

    # Write .pfl file
    pfl_lines = []
    for i in range(n_rows):
        yr_2d = int(years[i] % 100)
        mo = int(months[i])
        dy = int(days[i])
        hr = int(hours[i])
        wd_val = float(wd[i])
        ws_val = float(ws[i])
        tc_val = float(t_c[i])

        pfl_line = (
            f"{yr_2d:02d} {mo:02d} {dy:02d} {hr:02d}  "
            f"{zref_wind:5.1f} 1 {wd_val:6.1f} {ws_val:6.2f} {tc_val:6.2f} -99.0 -99.0\n"
        )
        pfl_lines.append(pfl_line)

    pfl_path.write_text("".join(pfl_lines), encoding="ascii")

    return MetConversionTuple(sfc_path, pfl_path, report=report)


def export_aermet_onsite_format(df: pd.DataFrame, out_path: Union[str, Path]) -> Path:
    """Hook for future AERMET ONSITE meteorological format export."""
    out_file = Path(out_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_file, sep=" ", index=False)
    return out_file
