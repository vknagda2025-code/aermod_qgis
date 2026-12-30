"""Pure Python AERMET workflow wrapper (Routes A, B, and C).

Delegates all meteorological physics, QA, merging, and boundary-layer
calculations to official US EPA AERMET executables via ``pyaermod``:
- Route A: Existing AERMET-generated ``.sfc`` / ``.pfl`` files
- Route C: EPA MMIF-generated ``.sfc`` / ``.pfl`` files (``MMIFConfig``)
- Route B: Raw upper-air + surface and/or Excel on-site observations run
  through ``AERMETStage1`` + ``AERMETStage3`` (EPA Stage 2 METPREP) using
  ``pyaermod.aermet_runner.run_aermet_pipeline(stage1, None, stage3, ...)``

Rules enforced here:
- NO boundary-layer physics calculated in Python.
- NO gap filling, calm modification, or interpolation of on-site Excel data.
- NO silent fallback to AERMETStage3 default albedo/Bowen/roughness values.
- NO automatic rounding of IST (UTC+5:30) GMT-to-LST adjustment; user must
  choose an explicit integer (e.g. -5 or -6 for India GMT data).
- NO separate Stage 2 MERGE stage (removed in AERMET 11+).
- Pure Python: DO NOT IMPORT ``qgis.core`` or ``PyQt``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
import math
import numbers
from pathlib import Path
import re
import shutil
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import uuid

import pandas as pd

from pyaermod.aermet import (
    AERMETStage1,
    AERMETStage3,
    AERMETStation,
    FREQUENCIES,
    OnsiteData,
    SURFACE_FORMATS,
    SiteChar,
    UPPER_AIR_FORMATS,
    UpperAirStation,
    _GMT_SURFACE_FORMATS,
    _LST_SURFACE_FORMATS,
    _surface_station_id,
    parse_sfc_header,
    read_profile_file,
    read_surface_file,
    read_surface_period,
)
from pyaermod.aermet_runner import (
    AERMETRunner,
    AERMETRunResult,
    _FINISHED_SUCCESSFULLY,
    _FINISHED_UNSUCCESSFULLY,
    _job_files,
    _read_text,
    _summary_counts,
    parse_aermet_messages,
    read_aermet_messages,
)
from .process_control import run_cancellable_process
from pyaermod.met_ingest import MMIFConfig

# Missing value sentinel written to fixed-format ONSITE files (no gap filling)
ONSITE_MISSING_CODE = -999.0

# Sentinel codes recognized when reading raw on-site Excel observations
SENTINEL_NUMBERS = {
    -999, -999.0, -9999, -9999.0, -99, -99.0, 999, 999.0, 9999, 9999.0, 99.9, 999.9,
}
SENTINEL_STRINGS = {
    "calm", "n/a", "na", "null", "none", "--", "---", "-", "#value!",
    "#n/a", "fault", "err", "error", "inv", "nan", "missing", "nd", "nil",
}

COLUMN_ALIASES: Dict[str, List[str]] = {
    "datetime": [
        "datetime", "date_time", "timestamp", "date", "time", "datum", "dt",
        "date & time", "date and time", "date/time", "date-time",
    ],
    "wd": [
        "wd", "wind_dir", "wind_direction", "direction", "dir", "wdir",
        "wind direction (deg)", "wind direction(deg)", "wd (deg)", "wd(deg)",
        "wind dir", "wind_dir_deg", "wd_deg",
    ],
    "ws": [
        "ws", "wind_speed", "wind_spd", "speed", "spd", "wspd",
        "wind speed (m/s)", "wind speed(m/s)", "ws (m/s)", "ws(m/s)",
        "wind_speed_ms", "ws_ms", "wind speed",
    ],
    "temp_c": [
        "temp_c", "temp", "temperature", "temperature_c", "t_c", "t", "tempc",
        "temperature (c)", "temperature (°c)", "temp (c)", "temp (°c)",
        "temp_celsius", "ambient_temp", "ambient temperature",
    ],
    "rh": [
        "rh", "relative_humidity", "rel_humidity", "humidity", "rel_hum",
        "rh (%)", "relative humidity (%)", "rel humidity (%)", "humidity (%)",
        "rh_percent", "rel_humidity_pct",
    ],
    "cloud": [
        "cloud", "cloud_cover", "ccvr", "clouds", "cloudcover", "sky_cover", "cvr",
        "cloud cover (tenths)", "cloud (tenths)", "cloud_cover_tenths",
        "cloud (oktas)", "cloud_oktas", "oktas", "cloud cover (oktas)",
        "cloud (octas)", "cloud_octas", "octas", "cloud cover (octas)",
        "cloud cover (%)", "cloud (%)", "total cloud cover",
    ],
}

# Explicit surface-characteristic bounds (validated, never defaulted)
_SEASON_PERIODS = FREQUENCIES  # {"ANNUAL": 1, "SEASONAL": 4, "MONTHLY": 12}


@dataclass
class MetQAQCFinding:
    """Single diagnostic finding from raw on-site Excel validation."""

    severity: str  # "FATAL", "WARNING", or "INFO"
    excel_row: Optional[int]  # 1-indexed (Row 1 = header, Row 2 = first data row)
    column: str
    value: Any
    message: str


@dataclass
class MetQAQCReport:
    """Validation report for raw on-site Excel observations."""

    is_valid: bool
    total_rows: int
    findings: List[MetQAQCFinding] = field(default_factory=list)
    missing_counts: Dict[str, int] = field(default_factory=dict)
    calm_count: int = 0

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
        lines = [
            "================================================================================",
            "ON-SITE METEOROLOGICAL EXCEL QA REPORT (NO GAP FILLING / NO INTERPOLATION)",
            "================================================================================",
            f"Total Data Rows Evaluated: {self.total_rows}",
            f"Status: {'FAILED - ACTION REQUIRED' if not self.is_valid else 'PASSED'}",
            (
                f"Summary: {len(self.fatal_errors)} Fatal Error(s), "
                f"{len(self.warnings)} Warning(s), {len(self.info_messages)} Info Note(s)"
            ),
        ]
        if self.total_rows > 0:
            calm_pct = 100.0 * self.calm_count / self.total_rows
            lines.append(f"Calm hours (ws == 0.0, preserved untouched): {self.calm_count} ({calm_pct:.1f}%)")
            if self.missing_counts:
                miss_str = ", ".join(
                    f"{k}: {v} ({100.0 * v / self.total_rows:.1f}%)"
                    for k, v in self.missing_counts.items()
                )
                lines.append(f"Missing hours (written as {ONSITE_MISSING_CODE}): {miss_str}")
        lines.append("--------------------------------------------------------------------------------")

        if self.fatal_errors:
            lines.append("FATAL ERRORS (AERMET run blocked until fixed in Excel):")
            for f in self.fatal_errors:
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  - {row_str} {f.column}: {f.message} (Value: {f.value!r})")
            lines.append("--------------------------------------------------------------------------------")

        if self.warnings:
            lines.append("WARNINGS:")
            for f in self.warnings[:25]:
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  - {row_str} {f.column}: {f.message} (Value: {f.value!r})")
            if len(self.warnings) > 25:
                lines.append(f"  ... and {len(self.warnings) - 25} more warnings.")
            lines.append("--------------------------------------------------------------------------------")

        if self.info_messages:
            lines.append("INFO:")
            for f in self.info_messages[:15]:
                row_str = f"[Excel Row {f.excel_row}]" if f.excel_row else "[Dataset]"
                lines.append(f"  - {row_str} {f.column}: {f.message}")
            lines.append("--------------------------------------------------------------------------------")

        lines.append("================================================================================")
        return "\n".join(lines)


class MetValidationError(ValueError):
    """Raised when raw on-site Excel data contains fatal validation errors."""

    def __init__(self, message: str, report: MetQAQCReport):
        super().__init__(message)
        self.report = report
        self.errors = report.fatal_errors
        self.warnings = report.warnings

    def __str__(self) -> str:
        return f"{super().__str__()}\n\n{self.report.summary_text()}"


def find_aermet_executable(bin_dir: Optional[Union[str, Path]]) -> Optional[Path]:
    """Locate ``aermet.exe`` / ``aermet`` strictly inside ``bin_dir`` (no PATH fallback)."""
    if not bin_dir:
        return None
    bdir = Path(bin_dir)
    if not bdir.is_dir():
        return None
    for name in ("aermet.exe", "AERMET.exe", "aermet", "AERMET"):
        cand = bdir / name
        if cand.is_file():
            return cand
    return None


def _clean_header(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name).strip().lower())


def _resolve_column(df_columns: Sequence[Any], expected_key: str) -> Optional[str]:
    norm_cols = {_clean_header(c): str(c) for c in df_columns}
    for alias in COLUMN_ALIASES.get(expected_key, [expected_key]):
        cleaned = _clean_header(alias)
        if cleaned in norm_cols:
            return norm_cols[cleaned]
    return None


def _is_sentinel_missing(val: Any) -> bool:
    if val is None:
        return True
    try:
        if pd.isna(val):
            return True
    except (TypeError, ValueError):
        pass
    if isinstance(val, numbers.Real) and not isinstance(val, bool):
        fval = float(val)
        if math.isnan(fval):
            return True
        return fval in SENTINEL_NUMBERS
    return str(val).strip().lower() in SENTINEL_STRINGS


def _parse_float_strict(val: Any) -> Tuple[Optional[float], Optional[str]]:
    """Parse float strictly. Returns (value, error_reason). Missing sentinels return (None, None)."""
    if _is_sentinel_missing(val):
        return None, None
    if isinstance(val, numbers.Real) and not isinstance(val, bool):
        fval = float(val)
        if not math.isfinite(fval):
            return None, "Non-finite numeric value"
        return fval, None
    text = str(val).strip()
    if not text:
        return None, None
    try:
        fval = float(text)
    except ValueError:
        return None, f"Unreadable numeric value {val!r} (strip units or fix text)"
    if not math.isfinite(fval):
        return None, "Non-finite numeric value"
    return fval, None


def _create_aermet_run_dir(output_dir: Union[str, Path]) -> Path:
    base = Path(output_dir)
    base.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = base / f"aermet_{ts}_{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


# =============================================================================
# Route A & Route C: Existing AERMET / MMIF .SFC and .PFL inspection
# =============================================================================


def _compute_sfc_stats(sfc_path: Path) -> Dict[str, Any]:
    """Compute calm and missing percentages directly from an AERMET/MMIF .SFC file.

    Does NOT alter any value in the file.
    """
    parsed = read_surface_file(sfc_path)
    df: pd.DataFrame = parsed["data"]
    total = len(df)
    if total == 0:
        return {
            "total_hours": 0,
            "calm_hours": 0,
            "calm_pct": 0.0,
            "missing_any_hours": 0,
            "missing_any_pct": 0.0,
            "missing_ws_hours": 0,
            "missing_ws_pct": 0.0,
            "missing_wd_hours": 0,
            "missing_wd_pct": 0.0,
            "missing_temp_hours": 0,
            "missing_temp_pct": 0.0,
            "missing_h_hours": 0,
            "missing_h_pct": 0.0,
            "missing_ustar_hours": 0,
            "missing_ustar_pct": 0.0,
            "missing_l_hours": 0,
            "missing_l_pct": 0.0,
            "missing_ccvr_hours": 0,
            "missing_ccvr_pct": 0.0,
        }

    ws = df["wind_speed"]
    wd = df["wind_dir"]
    temp = df["temp"]
    h_col = df["H"]
    ustar = df["ustar"]
    l_col = df["L"]

    # In AERMET/AERMOD .SFC output:
    # - Calm wind speed == 0.0 (processed by AERMOD's calm routine, not missing)
    # - Missing ws: >= 900 or < 0 (999.0); wd: >= 900 or < 0 (999.0)
    # - Missing temp: >= 900 or <= 0 K (999.0)
    # - Missing PBL parameters: H <= -900 (-999.0), ustar <= -9 (-9.0), L <= -90000 (-99999.0)
    # - Missing cloud cover (if present): ccvr >= 90 (99)
    # Note: Zic == -999 at night is normal (stable boundary layer), so NOT counted as missing.
    calm_mask = ws == 0.0
    miss_ws_mask = (ws >= 900.0) | (ws < 0.0)
    miss_wd_mask = (wd >= 900.0) | (wd < 0.0)
    miss_temp_mask = (temp >= 900.0) | (temp <= 0.0)
    miss_h_mask = h_col <= -900.0
    miss_ustar_mask = ustar <= -9.0
    miss_l_mask = l_col <= -90000.0
    miss_ccvr_mask = (df["ccvr"] >= 90) if "ccvr" in df.columns else (ws < -1e99)

    miss_any_mask = (
        miss_ws_mask | miss_wd_mask | miss_temp_mask | miss_h_mask | miss_ustar_mask | miss_l_mask
    )

    calm_hours = int(calm_mask.sum())
    missing_any = int(miss_any_mask.sum())
    missing_ws = int(miss_ws_mask.sum())
    missing_wd = int(miss_wd_mask.sum())
    missing_temp = int(miss_temp_mask.sum())
    missing_h = int(miss_h_mask.sum())
    missing_ustar = int(miss_ustar_mask.sum())
    missing_l = int(miss_l_mask.sum())
    missing_ccvr = int(miss_ccvr_mask.sum())

    return {
        "total_hours": total,
        "calm_hours": calm_hours,
        "calm_pct": round(100.0 * calm_hours / total, 2),
        "missing_any_hours": missing_any,
        "missing_any_pct": round(100.0 * missing_any / total, 2),
        "missing_ws_hours": missing_ws,
        "missing_ws_pct": round(100.0 * missing_ws / total, 2),
        "missing_wd_hours": missing_wd,
        "missing_wd_pct": round(100.0 * missing_wd / total, 2),
        "missing_temp_hours": missing_temp,
        "missing_temp_pct": round(100.0 * missing_temp / total, 2),
        "missing_h_hours": missing_h,
        "missing_h_pct": round(100.0 * missing_h / total, 2),
        "missing_ustar_hours": missing_ustar,
        "missing_ustar_pct": round(100.0 * missing_ustar / total, 2),
        "missing_l_hours": missing_l,
        "missing_l_pct": round(100.0 * missing_l / total, 2),
        "missing_ccvr_hours": missing_ccvr,
        "missing_ccvr_pct": round(100.0 * missing_ccvr / total, 2),
    }


def inspect_existing_met_files(
    sfc_path: Union[str, Path],
    pfl_path: Union[str, Path],
    *,
    source_type: str = "AERMET",
) -> Dict[str, Any]:
    """Validate and inspect existing AERMET or MMIF ``.sfc`` and ``.pfl`` files.

    Uses ``pyaermod.aermet.parse_sfc_header``, ``read_surface_period``,
    ``read_surface_file``, and ``read_profile_file``. Never modifies files.
    """
    errors: List[str] = []
    warnings: List[str] = []
    sfc = Path(sfc_path) if sfc_path else None
    pfl = Path(pfl_path) if pfl_path else None

    if sfc is None or not sfc.is_file():
        errors.append(f"Surface file (.sfc) not found: {sfc_path}")
    if pfl is None or not pfl.is_file():
        errors.append(f"Profile file (.pfl) not found: {pfl_path}")
    if errors:
        return {
            "ok": False,
            "route": source_type,
            "sfc_path": str(sfc_path or ""),
            "pfl_path": str(pfl_path or ""),
            "warnings": warnings,
            "errors": errors,
        }

    assert sfc is not None and pfl is not None
    try:
        first_line = sfc.read_text(encoding="latin-1").splitlines()[0]
    except Exception as exc:
        return {
            "ok": False,
            "route": source_type,
            "sfc_path": str(sfc),
            "pfl_path": str(pfl),
            "warnings": warnings,
            "errors": [f"Cannot read surface file header: {exc}"],
        }

    header = parse_sfc_header(first_line)
    if not header.version:
        warnings.append(
            f"Surface file '{sfc.name}' header has no AERMET VERSION field. "
            "Confirm it was generated by US EPA AERMET or MMIF."
        )
    if not header.sf_id and not header.ua_id:
        warnings.append(
            f"Surface file '{sfc.name}' header has no SF_ID/UA_ID station identifiers."
        )

    try:
        period = read_surface_period(sfc)
    except Exception as exc:
        return {
            "ok": False,
            "route": source_type,
            "sfc_path": str(sfc),
            "pfl_path": str(pfl),
            "warnings": warnings,
            "errors": [f"Failed to read surface period from '{sfc.name}': {exc}"],
        }

    try:
        stats = _compute_sfc_stats(sfc)
    except Exception as exc:
        return {
            "ok": False,
            "route": source_type,
            "sfc_path": str(sfc),
            "pfl_path": str(pfl),
            "warnings": warnings,
            "errors": [f"Failed to parse surface data rows from '{sfc.name}': {exc}"],
        }

    try:
        pfl_info = read_profile_file(pfl)
        pfl_header = pfl_info["header"]
        if pfl_header.num_hours == 0:
            errors.append(f"Profile file '{pfl.name}' contains no readable profile records.")
    except Exception as exc:
        errors.append(f"Failed to read profile file '{pfl.name}': {exc}")
        pfl_header = None

    if errors:
        return {
            "ok": False,
            "route": source_type,
            "sfc_path": str(sfc),
            "pfl_path": str(pfl),
            "warnings": warnings,
            "errors": errors,
        }

    if period.complete_years < 1:
        warnings.append(
            f"Surface file covers {period.describe()} (< 1 complete year). "
            "AERMOD ANNUAL averages require at least 1 complete year."
        )
    if stats["missing_any_pct"] > 10.0:
        warnings.append(
            f"Missing/unusable meteorology is {stats['missing_any_pct']:.2f}% "
            f"({stats['missing_any_hours']}/{stats['total_hours']} hours; "
            f"ws={stats['missing_ws_pct']:.2f}%, H={stats['missing_h_pct']:.2f}%, "
            f"u*={stats['missing_ustar_pct']:.2f}%, L={stats['missing_l_pct']:.2f}%, "
            f"temp={stats['missing_temp_pct']:.2f}%)."
        )

    return {
        "ok": True,
        "route": source_type,
        "sfc_path": str(sfc.resolve()),
        "pfl_path": str(pfl.resolve()),
        "header": {
            "latitude": header.latitude,
            "longitude": header.longitude,
            "ua_id": header.ua_id,
            "sf_id": header.sf_id,
            "os_id": header.os_id,
            "version": header.version,
            "options": header.options,
        },
        "period": {
            "first": period.first.isoformat(),
            "last": period.last.isoformat(),
            "hours": period.hours,
            "days": period.days,
            "complete_years": period.complete_years,
            "description": period.describe(),
        },
        "profile": {
            "num_hours": pfl_header.num_hours if pfl_header else 0,
            "num_levels": pfl_header.num_levels if pfl_header else 0,
            "heights": list(pfl_header.heights) if pfl_header else [],
        },
        "stats": stats,
        "missing_pct": stats["missing_any_pct"],
        "calm_pct": stats["calm_pct"],
        "warnings": warnings,
        "errors": [],
    }


def validate_mmif_files(
    sfc_path: Union[str, Path],
    pfl_path: Union[str, Path],
    *,
    surface_station_id: str = "MMIF",
    upper_air_station_id: str = "MMIF",
) -> Dict[str, Any]:
    """Validate EPA MMIF-generated ``.sfc`` and ``.pfl`` files via ``MMIFConfig`` (Route C)."""
    sfc_str = str(sfc_path or "").strip()
    pfl_str = str(pfl_path or "").strip()
    if not sfc_str or not pfl_str:
        return {
            "ok": False,
            "route": "MMIF",
            "sfc_path": sfc_str,
            "pfl_path": pfl_str,
            "warnings": [],
            "errors": ["Both MMIF surface (.sfc) and profile (.pfl) files are required."],
        }

    cfg = MMIFConfig(
        surface_file=sfc_str,
        profile_file=pfl_str,
        surface_station_id=str(surface_station_id).strip() or "MMIF",
        upper_air_station_id=str(upper_air_station_id).strip() or "MMIF",
    )
    res = inspect_existing_met_files(cfg.surface_file, cfg.profile_file, source_type="MMIF")
    res["mmif_config"] = cfg.to_meteorology()
    if res["ok"]:
        res["warnings"].append(
            "Meteorology source is EPA MMIF (prognostic WRF/MM5/RAMS output). "
            "Record the MMIF version, WRF run details, and grid cell in your EIA report."
        )
    return res


# =============================================================================
# Route B: Raw on-site Excel validation (NO gap filling, NO calm changes)
# =============================================================================


def validate_onsite_excel(
    xlsx_path: Union[str, Path],
    *,
    dayfirst: bool = True,
    date_format: Optional[str] = None,
    hour_convention: str = "end_of_hour",
    cloud_unit: str = "tenths",
) -> Tuple[pd.DataFrame, MetQAQCReport]:
    """Strictly validate raw on-site hourly meteorological Excel observations.

    Does NOT interpolate, fill gaps, clip calms, or estimate boundary-layer values.
    Missing/sentinel values become ``None`` so they are written as AERMET's
    missing-value code (``-999.0``). Calm winds (``ws == 0.0``) are preserved.
    """
    path = Path(xlsx_path)
    if not path.is_file():
        raise FileNotFoundError(f"On-site Excel file not found: {path}")

    df = pd.read_excel(path, engine="openpyxl")
    if df.empty:
        report = MetQAQCReport(
            is_valid=False,
            total_rows=0,
            findings=[
                MetQAQCFinding("FATAL", None, "dataset", "", "Excel sheet contains no data rows.")
            ],
        )
        raise MetValidationError("Empty on-site meteorological Excel file.", report)

    matched: Dict[str, str] = {}
    missing_req: List[str] = []
    for key in ("datetime", "wd", "ws", "temp_c"):
        col = _resolve_column(df.columns, key)
        if col is None:
            missing_req.append(key)
        else:
            matched[key] = col
    for key in ("rh", "cloud"):
        col = _resolve_column(df.columns, key)
        if col is not None:
            matched[key] = col

    if missing_req:
        report = MetQAQCReport(
            is_valid=False,
            total_rows=len(df),
            findings=[
                MetQAQCFinding(
                    "FATAL",
                    None,
                    "headers",
                    list(df.columns),
                    f"Missing required column(s): {', '.join(missing_req)}.",
                )
            ],
        )
        raise MetValidationError(
            f"Missing required column(s) in Excel: {', '.join(missing_req)}", report
        )

    findings: List[MetQAQCFinding] = []
    total_rows = len(df)
    is_start_of_hour = str(hour_convention).strip().lower() in ("start_of_hour", "start", "0_indexed")

    parsed_dates: List[Optional[datetime]] = []
    aermet_dates: List[Optional[Tuple[int, int, int, int]]] = []
    wd_vals: List[Optional[float]] = []
    ws_vals: List[Optional[float]] = []
    temp_vals: List[Optional[float]] = []

    missing_counts = {"wd": 0, "ws": 0, "temp_c": 0}
    calm_count = 0

    for idx in range(total_rows):
        excel_row = idx + 2
        raw_dt = df[matched["datetime"]].iloc[idx]
        if _is_sentinel_missing(raw_dt):
            findings.append(MetQAQCFinding(
                "FATAL", excel_row, "datetime", raw_dt,
                "Missing or empty timestamp cell.",
            ))
            parsed_dates.append(None)
            aermet_dates.append(None)
        else:
            try:
                raw_str = str(raw_dt).strip()
                eff_dayfirst = dayfirst
                if re.match(r"^\d{4}[-/. ]", raw_str) or re.match(r"^\d{8}\b", raw_str):
                    eff_dayfirst = False
                if date_format:
                    dt_obj = pd.to_datetime(raw_dt, format=date_format).to_pydatetime()
                else:
                    dt_obj = pd.to_datetime(raw_dt, dayfirst=eff_dayfirst).to_pydatetime()
                parsed_dates.append(dt_obj)
                if is_start_of_hour:
                    # 00:00 -> Hour 1 same day, ..., 23:00 -> Hour 24 same day
                    aermet_dates.append((dt_obj.year, dt_obj.month, dt_obj.day, dt_obj.hour + 1))
                else:
                    # End-of-hour: 00:00 -> Hour 24 previous day, 01:00 -> Hour 1 same day
                    if dt_obj.hour == 0:
                        prev_d = dt_obj - timedelta(days=1)
                        aermet_dates.append((prev_d.year, prev_d.month, prev_d.day, 24))
                    else:
                        aermet_dates.append((dt_obj.year, dt_obj.month, dt_obj.day, dt_obj.hour))
            except Exception:
                findings.append(MetQAQCFinding(
                    "FATAL", excel_row, "datetime", raw_dt,
                    "Cannot parse timestamp. Use YYYY-MM-DD HH:MM, DD/MM/YYYY HH:MM, or an explicit date format.",
                ))
                parsed_dates.append(None)
                aermet_dates.append(None)

        # Wind direction (deg) — missing stays None (written as -999.0)
        wd_val, wd_err = _parse_float_strict(df[matched["wd"]].iloc[idx])
        if wd_err:
            findings.append(MetQAQCFinding("FATAL", excel_row, "wd", df[matched["wd"]].iloc[idx], wd_err))
            wd_vals.append(None)
        elif wd_val is None:
            missing_counts["wd"] += 1
            wd_vals.append(None)
        elif wd_val < 0.0 or wd_val > 360.0:
            findings.append(MetQAQCFinding(
                "FATAL", excel_row, "wd", wd_val,
                "Wind direction must be within [0, 360] degrees.",
            ))
            wd_vals.append(None)
        else:
            wd_vals.append(wd_val)

        # Wind speed (m/s) — calm 0.0 preserved untouched!
        ws_val, ws_err = _parse_float_strict(df[matched["ws"]].iloc[idx])
        if ws_err:
            findings.append(MetQAQCFinding("FATAL", excel_row, "ws", df[matched["ws"]].iloc[idx], ws_err))
            ws_vals.append(None)
        elif ws_val is None:
            missing_counts["ws"] += 1
            ws_vals.append(None)
        elif ws_val < 0.0 or ws_val >= 50.0:
            findings.append(MetQAQCFinding(
                "FATAL", excel_row, "ws", ws_val,
                "Wind speed must be in [0, 50) m/s (check for km/h vs m/s unit confusion).",
            ))
            ws_vals.append(None)
        else:
            if ws_val == 0.0:
                calm_count += 1
            ws_vals.append(ws_val)

        # Temperature (deg C)
        t_val, t_err = _parse_float_strict(df[matched["temp_c"]].iloc[idx])
        if t_err:
            findings.append(MetQAQCFinding("FATAL", excel_row, "temp_c", df[matched["temp_c"]].iloc[idx], t_err))
            temp_vals.append(None)
        elif t_val is None:
            missing_counts["temp_c"] += 1
            temp_vals.append(None)
        elif t_val < -50.0 or t_val >= 60.0:
            findings.append(MetQAQCFinding(
                "FATAL", excel_row, "temp_c", t_val,
                "Temperature must be in [-50, 60) deg C (check for Kelvin or Fahrenheit unit confusion).",
            ))
            temp_vals.append(None)
        else:
            temp_vals.append(t_val)

        # Optional QA-only validation for RH and cloud if columns exist
        if "rh" in matched:
            rh_raw = df[matched["rh"]].iloc[idx]
            rh_val, rh_err = _parse_float_strict(rh_raw)
            if rh_err:
                findings.append(MetQAQCFinding("FATAL", excel_row, "rh", rh_raw, rh_err))
            elif rh_val is not None and (rh_val < 0.0 or rh_val > 100.0):
                findings.append(MetQAQCFinding(
                    "FATAL", excel_row, "rh", rh_val, "Relative humidity must be in [0, 100]%."
                ))

        if "cloud" in matched:
            c_raw = df[matched["cloud"]].iloc[idx]
            c_val, c_err = _parse_float_strict(c_raw)
            if c_err:
                findings.append(MetQAQCFinding("FATAL", excel_row, "cloud", c_raw, c_err))
            elif c_val is not None:
                c_unit = str(cloud_unit).strip().lower()
                max_map = {"tenths": 10.0, "oktas": 8.0, "percent": 100.0}
                if c_unit in max_map and (c_val < 0.0 or c_val > max_map[c_unit]):
                    findings.append(MetQAQCFinding(
                        "FATAL", excel_row, "cloud", c_val,
                        f"Cloud cover out of range for unit '{c_unit}' (expected 0..{max_map[c_unit]:.0f}).",
                    ))

    # Chronological / duplicate / gap checks
    valid_indices = [i for i, d in enumerate(parsed_dates) if d is not None]
    seen_dates = set()
    for pos, i in enumerate(valid_indices):
        d = parsed_dates[i]
        assert d is not None
        excel_row = i + 2
        if d in seen_dates:
            findings.append(MetQAQCFinding(
                "FATAL", excel_row, "datetime", str(d),
                f"Duplicate timestamp '{d}'. Each observation hour must be distinct.",
            ))
        seen_dates.add(d)
        if pos > 0:
            prev_i = valid_indices[pos - 1]
            prev_d = parsed_dates[prev_i]
            assert prev_d is not None
            if d < prev_d:
                findings.append(MetQAQCFinding(
                    "FATAL", excel_row, "datetime", str(d),
                    f"Timestamp '{d}' is earlier than previous row '{prev_d}' (out of order).",
                ))
            else:
                gap_hours = (d - prev_d).total_seconds() / 3600.0
                if gap_hours > 1.1:
                    findings.append(MetQAQCFinding(
                        "WARNING", excel_row, "datetime", f"{gap_hours:.1f} hrs gap",
                        f"Time gap of {int(round(gap_hours))} hour(s) between Row {prev_i + 2} and Row {excel_row}. "
                        "Gaps are NOT filled in Python; AERMET handles missing hours directly.",
                    ))

    if valid_indices and not is_start_of_hour:
        first_idx = valid_indices[0]
        first_d = parsed_dates[first_idx]
        assert first_d is not None
        if first_d.hour == 0 and first_d.minute == 0:
            prev_day = (first_d - timedelta(days=1)).date()
            findings.append(MetQAQCFinding(
                "WARNING", first_idx + 2, "datetime", str(first_d),
                f"First record starts at 00:00 ({first_d}). Under 'End of Hour' convention, "
                f"this shifts to Hour 24 of {prev_day}. Select 'Start of Hour' if your logger stamps hour start.",
            ))

    if "rh" in matched or "cloud" in matched:
        extra_names = [k for k in ("rh", "cloud") if k in matched]
        findings.append(MetQAQCFinding(
            "INFO", None, ",".join(extra_names), "",
            "Optional column(s) validated for QA only. AERMET's ONSITE export writes "
            "OSYR, OSMO, OSDY, OSHR, WD01, WS01, TT01; cloud cover/sky cover come from the SURFACE file.",
        ))

    if any(missing_counts.values()):
        findings.append(MetQAQCFinding(
            "INFO", None, "missing_values", dict(missing_counts),
            f"Missing/sentinel cells are NOT filled or interpolated; they are written as {ONSITE_MISSING_CODE} for AERMET.",
        ))

    out_df = pd.DataFrame({
        "datetime": parsed_dates,
        "osyr": [d[0] if d else None for d in aermet_dates],
        "osmo": [d[1] if d else None for d in aermet_dates],
        "osdy": [d[2] if d else None for d in aermet_dates],
        "oshr": [d[3] if d else None for d in aermet_dates],
        "wd": wd_vals,
        "ws": ws_vals,
        "temp_c": temp_vals,
    })

    report = MetQAQCReport(
        is_valid=not any(f.severity == "FATAL" for f in findings),
        total_rows=total_rows,
        findings=findings,
        missing_counts=missing_counts,
        calm_count=calm_count,
    )
    if not report.is_valid:
        raise MetValidationError(
            f"Found {len(report.fatal_errors)} fatal error(s) in on-site Excel '{path.name}'.",
            report,
        )
    return out_df, report


def write_onsite_fixed_format(
    validated_df: pd.DataFrame,
    out_path: Union[str, Path],
    *,
    wind_height_m: float,
    temp_height_m: float,
    missing_code: float = ONSITE_MISSING_CODE,
) -> Tuple[Path, List[List[str]], List[str], List[float]]:
    """Write validated raw on-site observations as plain fixed-format ASCII for AERMET ONSITE.

    Preserves missing values as ``missing_code`` and calm winds as ``0.00``.
    Returns ``(data_path, read_records, format_records, osheights)``.
    """
    if wind_height_m <= 0:
        raise ValueError(f"wind_height_m must be > 0, got {wind_height_m}")
    if temp_height_m <= 0:
        raise ValueError(f"temp_height_m must be > 0, got {temp_height_m}")
    if validated_df.empty:
        raise ValueError("Cannot write ONSITE data file from an empty DataFrame.")

    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    same_height = abs(float(wind_height_m) - float(temp_height_m)) < 1e-6

    def _fmt(v: Any) -> float:
        if v is None or pd.isna(v):
            return float(missing_code)
        return float(v)

    lines: List[str] = []
    for _, row in validated_df.iterrows():
        yr = int(row["osyr"])
        mo = int(row["osmo"])
        dy = int(row["osdy"])
        hr = int(row["oshr"])
        wd = _fmt(row["wd"])
        ws = _fmt(row["ws"])
        tt = _fmt(row["temp_c"])
        if same_height:
            lines.append(f"{yr:4d} {mo:2d} {dy:2d} {hr:2d} {wd:8.2f} {ws:8.2f} {tt:8.2f}")
        else:
            lines.append(f"{yr:4d} {mo:2d} {dy:2d} {hr:2d} {float(wind_height_m):7.2f} {wd:8.2f} {ws:8.2f}")
            lines.append(f"{float(temp_height_m):7.2f} {tt:8.2f}")

    out_file.write_text("\n".join(lines) + "\n", encoding="ascii")

    if same_height:
        read_records = [["OSYR", "OSMO", "OSDY", "OSHR", "WD01", "WS01", "TT01"]]
        format_records = ["(I4,1X,I2,1X,I2,1X,I2,1X,F8.2,1X,F8.2,1X,F8.2)"]
        osheights = [float(wind_height_m)]
    else:
        read_records = [
            ["OSYR", "OSMO", "OSDY", "OSHR", "HT01", "WD01", "WS01"],
            ["HT02", "TT02"],
        ]
        format_records = [
            "(I4,1X,I2,1X,I2,1X,I2,1X,F7.2,1X,F8.2,1X,F8.2)",
            "(F7.2,1X,F8.2)",
        ]
        osheights = [float(wind_height_m), float(temp_height_m)]

    return out_file, read_records, format_records, osheights


def validate_ist_gmt_offset(gmt_to_lst_adj: Optional[int]) -> Tuple[int, List[str]]:
    """Validate explicit integer GMT-to-LST adjustment for AERMET LOCATION.

    AERMET's convention (mod_main1.f90): ``LST = GMT - adj``.
    For India Standard Time (UTC+5:30), ``adj`` must be explicitly chosen by
    the user as ``-5`` (UTC+5:00) or ``-6`` (UTC+6:00). Never auto-rounded.
    """
    if gmt_to_lst_adj is None or isinstance(gmt_to_lst_adj, bool):
        raise ValueError(
            "Explicit integer GMT-to-LST adjustment is required for GMT meteorological data "
            "(for IST UTC+5:30, choose -5 or -6; AERMET accepts whole hours only)."
        )
    try:
        adj = int(gmt_to_lst_adj)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"GMT-to-LST adjustment must be an integer, got {gmt_to_lst_adj!r}") from exc
    if float(gmt_to_lst_adj) != float(adj):
        raise ValueError(
            f"AERMET accepts whole-hour GMT-to-LST adjustments only, got {gmt_to_lst_adj!r}."
        )
    if adj < -12 or adj > 12:
        raise ValueError(f"GMT-to-LST adjustment must be between -12 and 12, got {adj}.")

    warnings: List[str] = []
    if adj in (-5, -6):
        warnings.append(
            f"GMT-to-LST adjustment set by user to {adj} (UTC+{abs(adj)}:00). "
            "For India Standard Time (UTC+5:30), this differs from exact IST by 30 minutes "
            "because AERMET LOCATION accepts whole hours only."
        )
    return adj, warnings


def validate_surface_characteristics(
    *,
    frequency: str = "ANNUAL",
    sectors: Optional[Sequence[Tuple[float, float]]] = None,
    site_char: Optional[Sequence[SiteChar]] = None,
    source_of_values: str = "",
    aersurf_file: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Validate explicit surface characteristics (no silent AERMETStage3 defaults allowed)."""
    src_note = str(source_of_values or "").strip()
    if aersurf_file:
        ap = Path(aersurf_file)
        if not ap.is_file():
            raise FileNotFoundError(f"AERSURFACE output file not found: {ap}")
        if not src_note:
            raise ValueError(
                "Please enter 'Source of surface values' documenting the origin of the AERSURFACE file."
            )
        return {
            "mode": "AERSURF",
            "aersurf_file": ap,
            "source_of_values": src_note,
        }

    if not src_note:
        raise ValueError(
            "Required field missing: 'Source of surface values' "
            "(document the reference/basis for albedo, Bowen ratio, and surface roughness)."
        )

    freq = str(frequency or "").strip().upper()
    if freq not in _SEASON_PERIODS:
        raise ValueError(f"frequency must be one of {list(_SEASON_PERIODS)}, got {frequency!r}")

    sec_list = list(sectors or [])
    if not sec_list:
        raise ValueError(
            "Explicit wind-direction sectors are required for SITE_CHAR (e.g. [(0.0, 360.0)])."
        )
    for i, sec in enumerate(sec_list, start=1):
        if len(sec) != 2:
            raise ValueError(f"Sector {i} must be (start_deg, end_deg), got {sec!r}")
        s_deg, e_deg = float(sec[0]), float(sec[1])
        if not (0.0 <= s_deg <= 360.0 and 0.0 <= e_deg <= 360.0) or s_deg == e_deg:
            raise ValueError(f"Sector {i} bounds out of range or zero-width: {(s_deg, e_deg)}")

    rec_list = list(site_char or [])
    expected = _SEASON_PERIODS[freq] * len(sec_list)
    if len(rec_list) != expected:
        raise ValueError(
            f"Expected {expected} SITE_CHAR record(s) for frequency={freq} and "
            f"{len(sec_list)} sector(s), got {len(rec_list)}."
        )

    validated_records: List[Tuple[int, int, float, float, float]] = []
    for idx, rec in enumerate(rec_list, start=1):
        if isinstance(rec, str):
            parts = rec.split()
            if len(parts) != 5:
                raise ValueError(f"SITE_CHAR record {idx} must have 5 fields, got {rec!r}")
            p_i, s_i = int(parts[0]), int(parts[1])
            albedo, bowen, z0 = float(parts[2]), float(parts[3]), float(parts[4])
        else:
            if len(rec) != 5:
                raise ValueError(f"SITE_CHAR record {idx} must be (period, sector, albedo, bowen, z0), got {rec!r}")
            p_i, s_i = int(rec[0]), int(rec[1])
            albedo, bowen, z0 = float(rec[2]), float(rec[3]), float(rec[4])

        if not (1 <= p_i <= _SEASON_PERIODS[freq]):
            raise ValueError(f"SITE_CHAR record {idx}: period {p_i} out of range for {freq}.")
        if not (1 <= s_i <= len(sec_list)):
            raise ValueError(f"SITE_CHAR record {idx}: sector {s_i} out of range.")
        if not (0.0 < albedo <= 1.0):
            raise ValueError(f"SITE_CHAR record {idx}: albedo must be in (0, 1], got {albedo}.")
        if not (bowen > 0.0 and math.isfinite(bowen)):
            raise ValueError(f"SITE_CHAR record {idx}: Bowen ratio must be > 0, got {bowen}.")
        if not (z0 > 0.0 and math.isfinite(z0)):
            raise ValueError(f"SITE_CHAR record {idx}: roughness length z0 must be > 0 m, got {z0}.")
        validated_records.append((p_i, s_i, albedo, bowen, z0))

    return {
        "mode": "SITE_CHAR",
        "frequency": freq,
        "num_sectors": len(sec_list),
        "sectors": [(float(a), float(b)) for a, b in sec_list],
        "site_char": validated_records,
        "source_of_values": src_note,
    }


def _infer_dates_from_onsite_df(df: pd.DataFrame) -> Tuple[str, str]:
    first = df.iloc[0]
    last = df.iloc[-1]
    start_s = f"{int(first['osyr']):04d}/{int(first['osmo']):02d}/{int(first['osdy']):02d}"
    end_s = f"{int(last['osyr']):04d}/{int(last['osmo']):02d}/{int(last['osdy']):02d}"
    return start_s, end_s


def _serialize_aermet_result(res: AERMETRunResult) -> Dict[str, Any]:
    return {
        "stage": res.stage,
        "success": res.success,
        "return_code": res.return_code,
        "runtime_seconds": res.runtime_seconds,
        "finished_successfully": res.finished_successfully,
        "error_message": res.error_message,
        "message_counts": dict(res.message_counts),
        "report_file": res.report_file,
        "message_file": res.message_file,
        "messages": [
            {
                "pathway": m.pathway,
                "severity": m.severity,
                "code": m.code,
                "module": m.module,
                "text": m.text,
                "formatted": str(m),
            }
            for m in res.messages
        ],
    }


def run_aermet_workflow(
    *,
    bin_dir: Union[str, Path],
    output_dir: Union[str, Path],
    start_date: str,
    end_date: str,
    # Upper-air (required for AERMET)
    upper_air_file: Union[str, Path],
    upper_air_format: str,
    upper_air_station_id: str,
    upper_air_lat: float,
    upper_air_lon: float,
    upper_air_elevation_m: float,
    # Explicit GMT-to-LST adjustment (required; IST users must choose -5 or -6)
    gmt_to_lst_adj: int,
    # Surface (optional if onsite Excel provided; integer station ID required!)
    surface_file: Optional[Union[str, Path]] = None,
    surface_format: str = "ISHD",
    surface_station_id: Optional[str] = None,
    surface_lat: Optional[float] = None,
    surface_lon: Optional[float] = None,
    surface_elevation_m: Optional[float] = None,
    surface_anemometer_height_m: Optional[float] = None,
    surface_time_adjustment: Optional[int] = None,
    # On-site Excel (optional if surface_file provided)
    onsite_excel_path: Optional[Union[str, Path]] = None,
    onsite_station_id: Optional[str] = None,
    onsite_lat: Optional[float] = None,
    onsite_lon: Optional[float] = None,
    onsite_elevation_m: Optional[float] = None,
    onsite_wind_height_m: Optional[float] = None,
    onsite_temp_height_m: Optional[float] = None,
    onsite_threshold_ms: Optional[float] = None,
    onsite_hour_convention: str = "end_of_hour",
    onsite_dayfirst: bool = True,
    onsite_date_format: Optional[str] = None,
    onsite_cloud_unit: str = "tenths",
    # Surface characteristics (explicit; NO silent defaults!)
    site_char_frequency: str = "ANNUAL",
    site_char_sectors: Optional[Sequence[Tuple[float, float]]] = None,
    site_char_records: Optional[Sequence[SiteChar]] = None,
    surface_char_source: str = "",
    aersurf_file: Optional[Union[str, Path]] = None,
    # Optional AERMET methods (ADJ_U* OFF unless user explicitly selects)
    adj_ustar: bool = False,
    timeout_seconds: int = 600,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Run EPA AERMET Stage 1 + Stage 2 (METPREP) via ``pyaermod.aermet_runner``.

    Never creates a Stage 2 MERGE deck, never fills gaps or changes calms,
    never uses ``AERMETStage3`` default surface characteristics, and never
    falls back if ``aermet.exe`` is missing or fails.
    """
    errors: List[str] = []
    warnings: List[str] = []

    aermet_exe = find_aermet_executable(bin_dir)
    if aermet_exe is None:
        return {
            "ok": False,
            "route": "AERMET",
            "warnings": warnings,
            "errors": [
                f"AERMET executable (aermet.exe / aermet) not found in '{bin_dir}'. "
                "Download official US EPA AERMET from EPA SCRAM and place it in that folder."
            ],
        }

    # 1. Explicit GMT-to-LST offset
    try:
        ua_tadjust, tz_warnings = validate_ist_gmt_offset(gmt_to_lst_adj)
        warnings.extend(tz_warnings)
    except ValueError as exc:
        return {"ok": False, "route": "AERMET", "warnings": warnings, "errors": [str(exc)]}

    # 2. Validate upper-air inputs
    ua_path = Path(upper_air_file) if upper_air_file else None
    if ua_path is None or not ua_path.is_file():
        errors.append(f"Upper-air sounding file not found: {upper_air_file}")
    ua_fmt = str(upper_air_format or "").strip().upper()
    if ua_fmt not in UPPER_AIR_FORMATS:
        errors.append(f"Unsupported upper-air format {upper_air_format!r}. Use one of {UPPER_AIR_FORMATS}.")
    if upper_air_elevation_m is None:
        errors.append("Upper-air station elevation (m) is required (AERMET error E05 without it).")
    if not str(upper_air_station_id or "").strip():
        errors.append("Upper-air station ID is required.")

    # 3. Require at least one of surface_file or onsite_excel_path
    has_surface = bool(surface_file)
    has_onsite = bool(onsite_excel_path)
    if not has_surface and not has_onsite:
        errors.append("Provide an hourly SURFACE file and/or an on-site Excel (.xlsx) file.")
    elif has_onsite and not has_surface:
        errors.append(
            "On-site Excel cannot be run alone without a cloud/sky-cover source. "
            "AERMET ONSITE export writes OSYR, OSMO, OSDY, OSHR, WD01, WS01, TT01 only "
            "(no cloud cover, solar radiation, or delta-T). Provide an hourly SURFACE file "
            "(e.g., ISHD/CD144/SAMSON/HUSWO/SCRAM/GHCN) alongside on-site Excel."
        )

    # Validate surface inputs if provided
    sf_path: Optional[Path] = None
    sf_fmt = str(surface_format or "").strip().upper()
    sf_tadjust: Optional[int] = None
    if has_surface:
        sf_path = Path(str(surface_file))
        if not sf_path.is_file():
            errors.append(f"Hourly surface file not found: {sf_path}")
        if sf_fmt not in SURFACE_FORMATS:
            errors.append(f"Unsupported surface format {surface_format!r}. Use one of {SURFACE_FORMATS}.")
        try:
            _surface_station_id(str(surface_station_id or ""))
        except ValueError as exc:
            errors.append(str(exc))
        if surface_lat is None or surface_lon is None:
            errors.append("Surface station latitude and longitude are required.")
        if surface_elevation_m is None:
            errors.append("Surface station elevation (m) is required.")
        if surface_anemometer_height_m is None or float(surface_anemometer_height_m) <= 0:
            errors.append("Surface anemometer height (m, > 0) is required (AERMET NWS_HGT).")
        if sf_fmt in _GMT_SURFACE_FORMATS:
            sf_tadjust = ua_tadjust if surface_time_adjustment is None else int(surface_time_adjustment)
        elif sf_fmt in _LST_SURFACE_FORMATS:
            sf_tadjust = 0 if surface_time_adjustment is None else int(surface_time_adjustment)
        else:
            if surface_time_adjustment is None:
                errors.append(
                    f"Explicit surface_time_adjustment is required for {sf_fmt} surface data."
                )
            else:
                sf_tadjust = int(surface_time_adjustment)

    # Validate onsite inputs if provided
    os_report: Optional[MetQAQCReport] = None
    os_df: Optional[pd.DataFrame] = None
    if has_onsite:
        if not str(onsite_station_id or "").strip():
            errors.append("On-site station ID is required.")
        if onsite_lat is None or onsite_lon is None:
            errors.append("On-site station latitude and longitude are required.")
        if onsite_elevation_m is None:
            errors.append("On-site station elevation (m) is required.")
        if onsite_wind_height_m is None or float(onsite_wind_height_m) <= 0:
            errors.append("On-site wind measurement height (m, > 0) is required.")
        if onsite_temp_height_m is None or float(onsite_temp_height_m) <= 0:
            errors.append("On-site temperature measurement height (m, > 0) is required.")
        if onsite_threshold_ms is None or float(onsite_threshold_ms) <= 0:
            errors.append("On-site anemometer threshold wind speed (m/s, > 0) is required (THRESHOLD keyword).")
        try:
            os_df, os_report = validate_onsite_excel(
                str(onsite_excel_path),
                dayfirst=onsite_dayfirst,
                date_format=onsite_date_format,
                hour_convention=onsite_hour_convention,
                cloud_unit=onsite_cloud_unit,
            )
        except MetValidationError as exc:
            errors.append(str(exc))
            os_report = exc.report
        except Exception as exc:
            errors.append(f"Failed to read on-site Excel: {exc}")

    # 4. Validate explicit surface characteristics (NO defaults!)
    try:
        surf_char_cfg = validate_surface_characteristics(
            frequency=site_char_frequency,
            sectors=site_char_sectors,
            site_char=site_char_records,
            source_of_values=surface_char_source,
            aersurf_file=aersurf_file,
        )
    except (ValueError, FileNotFoundError) as exc:
        errors.append(str(exc))
        surf_char_cfg = {}

    if not start_date or not end_date:
        if os_df is not None and not os_df.empty:
            start_date, end_date = _infer_dates_from_onsite_df(os_df)
        else:
            errors.append("Start date and end date (YYYY/MM/DD) are required.")

    if errors:
        return {
            "ok": False,
            "route": "AERMET",
            "onsite_qa_report": os_report.summary_text() if os_report else None,
            "warnings": warnings,
            "errors": errors,
        }

    # 5. Prepare fresh empty run directory with short relative file names
    run_dir = _create_aermet_run_dir(output_dir)
    assert ua_path is not None
    ua_local_name = f"upper_air{ua_path.suffix or '.fsl'}"
    shutil.copy2(ua_path, run_dir / ua_local_name)

    ua_station = UpperAirStation(
        station_id=str(upper_air_station_id).strip(),
        station_name=str(upper_air_station_id).strip(),
        latitude=float(upper_air_lat),
        longitude=float(upper_air_lon),
        elevation=float(upper_air_elevation_m),
        time_zone=-ua_tadjust,  # UpperAirStation stores UTC offset; overridden explicitly below
    )

    sf_station: Optional[AERMETStation] = None
    sf_local_name: Optional[str] = None
    if has_surface and sf_path is not None and sf_tadjust is not None:
        sf_local_name = f"surface{sf_path.suffix or '.dat'}"
        shutil.copy2(sf_path, run_dir / sf_local_name)
        sf_station = AERMETStation(
            station_id=_surface_station_id(str(surface_station_id)),
            station_name=str(surface_station_id).strip(),
            latitude=float(surface_lat),  # type: ignore[arg-type]
            longitude=float(surface_lon),  # type: ignore[arg-type]
            time_zone=-sf_tadjust,  # overridden explicitly by surface_time_adjustment
            elevation=float(surface_elevation_m),  # type: ignore[arg-type]
            anemometer_height=float(surface_anemometer_height_m),  # type: ignore[arg-type]
        )

    onsite_obj: Optional[OnsiteData] = None
    if has_onsite and os_df is not None:
        onsite_local_name = "onsite_raw.dat"
        _, read_recs, fmt_recs, os_heights = write_onsite_fixed_format(
            os_df,
            run_dir / onsite_local_name,
            wind_height_m=float(onsite_wind_height_m),  # type: ignore[arg-type]
            temp_height_m=float(onsite_temp_height_m),  # type: ignore[arg-type]
            missing_code=ONSITE_MISSING_CODE,
        )
        # Explicit RANGE keywords so AERMET treats -999.0 as missing (EPA User's Guide)
        onsite_extra = [
            f"RANGE      TT -50 < 60 {int(ONSITE_MISSING_CODE)}.",
            f"RANGE      WS 0 < 50 {int(ONSITE_MISSING_CODE)}.",
            f"RANGE      WD 0 <= 360 {int(ONSITE_MISSING_CODE)}.",
        ]
        onsite_obj = OnsiteData(
            station_id=str(onsite_station_id).strip(),
            latitude=float(onsite_lat),  # type: ignore[arg-type]
            longitude=float(onsite_lon),  # type: ignore[arg-type]
            data_file=onsite_local_name,
            read_records=read_recs,
            format_records=fmt_recs,
            time_adjustment=0,  # On-site data in local time uses 0
            elevation=float(onsite_elevation_m),  # type: ignore[arg-type]
            threshold=float(onsite_threshold_ms),  # type: ignore[arg-type]
            heights=os_heights if len(os_heights) == 1 else None,
            qaout_file="stage1_os.qa",
            extra_keywords=onsite_extra,
        )

    stage1 = AERMETStage1(
        job_id="STAGE1",
        upper_air_station=ua_station,
        upper_air_data_file=ua_local_name,
        upper_air_format=ua_fmt,
        upper_air_time_adjustment=ua_tadjust,
        upper_air_extract_file="stage1_ua.ext",
        upper_air_qa_file="stage1_ua.qa",
        surface_station=sf_station,
        surface_data_file=sf_local_name,
        surface_format=sf_fmt,
        surface_time_adjustment=sf_tadjust,
        extract_file="stage1_sf.ext",
        qa_file="stage1_sf.qa",
        onsite=onsite_obj,
        start_date=str(start_date).strip(),
        end_date=str(end_date).strip(),
        output_file="stage1.out",
        message_file="stage1.msg",
    )

    methods: List[Tuple[str, str]] = []
    if adj_ustar:
        methods.append(("STABLEBL", "ADJ_U*"))
        warnings.append("Optional method ADJ_U* enabled (METHOD STABLEBL ADJ_U*).")

    stage3_kwargs: Dict[str, Any] = {
        "job_id": "METPREP",
        "station": sf_station,
        "start_date": str(start_date).strip(),
        "end_date": str(end_date).strip(),
        "output_file": "stage3.out",
        "message_file": "stage3.msg",
        "surface_file": "aermod.sfc",
        "profile_file": "aermod.pfl",
        "methods": methods,
        "nws_height": float(surface_anemometer_height_m) if sf_station is not None else None,
    }
    if sf_station is None and has_onsite:
        stage3_kwargs["latitude"] = float(onsite_lat)  # type: ignore[arg-type]
        stage3_kwargs["longitude"] = float(onsite_lon)  # type: ignore[arg-type]
        stage3_kwargs["time_zone"] = 0

    if surf_char_cfg["mode"] == "AERSURF":
        aersurf_src: Path = surf_char_cfg["aersurf_file"]
        aersurf_local = f"aersurf{aersurf_src.suffix or '.out'}"
        shutil.copy2(aersurf_src, run_dir / aersurf_local)
        stage3_kwargs["aersurf_file"] = aersurf_local
    else:
        stage3_kwargs["frequency"] = surf_char_cfg["frequency"]
        stage3_kwargs["num_sectors"] = surf_char_cfg["num_sectors"]
        stage3_kwargs["sectors"] = surf_char_cfg["sectors"]
        stage3_kwargs["site_char"] = surf_char_cfg["site_char"]

    stage3 = AERMETStage3(**stage3_kwargs)

    # 6. Execute Stage 1 + Stage 2 (METPREP) with live cancellation (NO Stage 2 MERGE!)
    run_results: List[AERMETRunResult] = []
    was_cancelled = False
    for n, cfg in ((1, stage1), (3, stage3.with_inputs_from(stage1))):
        deck_path = run_dir / f"stage{n}.inp"
        deck_text = cfg.to_aermet_input()
        deck_path.write_text(deck_text, encoding="utf-8")
        job = _job_files(deck_text)
        report_path = run_dir / job.report if job.report else None
        message_path = run_dir / job.messages if job.messages else None
        stdout_path = run_dir / f"stage{n}.subproc.stdout"
        stderr_path = run_dir / f"stage{n}.subproc.stderr"

        outcome = run_cancellable_process(
            [str(aermet_exe), deck_path.name],
            cwd=run_dir,
            stdout_path=stdout_path,
            stderr_path=stderr_path,
            group="aermet",
            timeout=float(timeout_seconds),
            cancel_event=cancel_event,
        )
        if outcome.cancelled:
            was_cancelled = True
            run_results.append(AERMETRunResult(
                success=False, stage=n, input_file=str(deck_path),
                return_code=outcome.return_code, runtime_seconds=outcome.runtime_seconds,
                error_message=f"AERMET stage {n} cancelled by user.",
            ))
            break
        if outcome.launch_error:
            run_results.append(AERMETRunResult(
                success=False, stage=n, input_file=str(deck_path),
                return_code=None, runtime_seconds=outcome.runtime_seconds,
                error_message=outcome.launch_error,
            ))
            break
        if outcome.timed_out:
            run_results.append(AERMETRunResult(
                success=False, stage=n, input_file=str(deck_path),
                return_code=None, runtime_seconds=outcome.runtime_seconds,
                error_message=f"AERMET stage {n} timed out after {timeout_seconds}s.",
            ))
            break

        out_txt = _read_text(stdout_path)
        err_txt = _read_text(stderr_path)
        msgs = parse_aermet_messages(out_txt)
        if message_path is not None and message_path.is_file():
            msgs += read_aermet_messages(message_path)
        counts: Dict[str, int] = {}
        if report_path is not None and report_path.is_file():
            counts = _summary_counts(_read_text(report_path))
        finished = (
            _FINISHED_SUCCESSFULLY.search(out_txt) is not None
            and _FINISHED_UNSUCCESSFULLY.search(out_txt) is None
        )
        stage_res = AERMETRunResult(
            success=False,
            stage=n,
            input_file=str(deck_path),
            return_code=outcome.return_code,
            runtime_seconds=outcome.runtime_seconds,
            stdout=out_txt,
            stderr=err_txt,
            messages=msgs,
            message_counts=counts,
            finished_successfully=finished,
            report_file=str(report_path) if report_path and report_path.is_file() else None,
            message_file=str(message_path) if message_path and message_path.is_file() else None,
        )
        stage_res.success = outcome.return_code == 0 and finished and stage_res.error_count == 0
        if not stage_res.success:
            stage_res.error_message = AERMETRunner._failure_reason(stage_res, out_txt, err_txt)
        run_results.append(stage_res)
        if not stage_res.success:
            break

    serialized = [_serialize_aermet_result(r) for r in run_results]
    all_messages = [m for sr in serialized for m in sr["messages"]]
    combined_counts: Dict[str, int] = {"E": 0, "W": 0, "I": 0, "Q": 0}
    for sr in serialized:
        for k, v in sr["message_counts"].items():
            combined_counts[k] = combined_counts.get(k, 0) + int(v)

    def _finalize_aermet(payload: Dict[str, Any]) -> Dict[str, Any]:
        from .run_record import write_run_record
        rec_inputs: Dict[str, Optional[Union[str, Path]]] = {
            "upper_air": ua_path,
            "stage1_inp": run_dir / "stage1.inp" if (run_dir / "stage1.inp").is_file() else None,
            "stage3_inp": run_dir / "stage3.inp" if (run_dir / "stage3.inp").is_file() else None,
        }
        if sf_path is not None:
            rec_inputs["surface"] = sf_path
        if onsite_excel_path:
            rec_inputs["onsite_excel"] = onsite_excel_path
        if surf_char_cfg.get("mode") == "AERSURF":
            rec_inputs["aersurf_file"] = surf_char_cfg.get("aersurf_file")
        sfc_p = run_dir / "aermod.sfc"
        out_p = run_dir / "stage3.out" if (run_dir / "stage3.out").is_file() else (run_dir / "stage1.out")
        rec_path = write_run_record(
            run_dir,
            run_type="AERMET",
            ok=bool(payload.get("ok")),
            bin_dir=bin_dir,
            crs=None,
            options={
                "start_date": str(start_date),
                "end_date": str(end_date),
                "upper_air_format": ua_fmt,
                "surface_format": sf_fmt if has_surface else None,
                "gmt_to_lst_adj": ua_tadjust,
                "surface_time_adjustment": sf_tadjust,
                "onsite_hour_convention": onsite_hour_convention if has_onsite else None,
                "adj_ustar": bool(adj_ustar),
                "surface_char_mode": surf_char_cfg.get("mode"),
            },
            input_files=rec_inputs,
            surface_char_source=surf_char_cfg.get("source_of_values", ""),
            warnings=payload.get("warnings", []),
            errors=payload.get("errors", []),
            aermet_sfc_file=sfc_p if sfc_p.is_file() else None,
            aermet_out_file=out_p if out_p.is_file() else None,
            probe_aermod=False,
            extra={
                "message_counts": payload.get("message_counts"),
                "missing_pct": payload.get("missing_pct"),
                "calm_pct": payload.get("calm_pct"),
            },
        )
        payload["run_record_path"] = str(rec_path)
        return payload

    failed = [r for r in run_results if not r.success]
    if failed or len(run_results) < 2:
        run_errors = [
            f"AERMET stage {r.stage} failed: {r.error_message or 'Unknown error'}"
            for r in failed
        ]
        if not run_errors:
            run_errors.append("AERMET pipeline did not complete both Stage 1 and METPREP.")
        return _finalize_aermet({
            "ok": False,
            "cancelled": was_cancelled,
            "route": "AERMET",
            "run_dir": str(run_dir),
            "stage1_inp": str(run_dir / "stage1.inp"),
            "stage3_inp": str(run_dir / "stage3.inp") if (run_dir / "stage3.inp").is_file() else None,
            "stages": serialized,
            "messages": all_messages,
            "message_counts": combined_counts,
            "onsite_qa_report": os_report.summary_text() if os_report else None,
            "gmt_to_lst_adj": ua_tadjust,
            "adj_ustar": bool(adj_ustar),
            "surface_char_source": surf_char_cfg.get("source_of_values", ""),
            "warnings": warnings,
            "errors": run_errors,
        })

    sfc_out = run_dir / "aermod.sfc"
    pfl_out = run_dir / "aermod.pfl"
    inspected = inspect_existing_met_files(sfc_out, pfl_out, source_type="AERMET")
    warnings.extend(inspected.get("warnings", []))

    return _finalize_aermet({
        "ok": inspected["ok"],
        "route": "AERMET",
        "run_dir": str(run_dir),
        "sfc_path": str(sfc_out),
        "pfl_path": str(pfl_out),
        "stage1_inp": str(run_dir / "stage1.inp"),
        "stage3_inp": str(run_dir / "stage3.inp"),
        "stages": serialized,
        "messages": all_messages,
        "message_counts": combined_counts,
        "header": inspected.get("header"),
        "period": inspected.get("period"),
        "profile": inspected.get("profile"),
        "stats": inspected.get("stats"),
        "missing_pct": inspected.get("missing_pct"),
        "calm_pct": inspected.get("calm_pct"),
        "onsite_qa_report": os_report.summary_text() if os_report else None,
        "gmt_to_lst_adj": ua_tadjust,
        "adj_ustar": bool(adj_ustar),
        "surface_char_source": surf_char_cfg.get("source_of_values", ""),
        "warnings": warnings,
        "errors": inspected.get("errors", []),
    })
