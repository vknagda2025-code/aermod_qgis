"""Pure Python Meteorological Data Converter for AERMOD.

Converts onsite weather data from Excel (.xlsx) to AERMOD-ready surface (.sfc)
and profile (.pfl) meteorological files.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

from datetime import datetime
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd


# Column alias mapping for case-insensitive matching
COLUMN_ALIASES: Dict[str, List[str]] = {
    "datetime": ["datetime", "date_time", "timestamp", "date", "time", "datum", "dt"],
    "wd": ["wd", "wind_dir", "wind_direction", "direction", "dir", "wdir"],
    "ws": ["ws", "wind_speed", "wind_spd", "speed", "spd", "wspd"],
    "temp_c": ["temp_c", "temp", "temperature", "temperature_c", "t_c", "t", "tempc"],
    "rh": ["rh", "relative_humidity", "rel_humidity", "humidity", "rel_hum"],
    "cloud": ["cloud", "cloud_cover", "ccvr", "clouds", "cloudcover", "sky_cover", "cvr"],
}


def _resolve_column(df_columns: List[str], expected_key: str) -> Optional[str]:
    """Find matching column name in DataFrame using alias list (case-insensitive)."""
    norm_cols = {c.strip().lower(): c for c in df_columns}
    aliases = COLUMN_ALIASES.get(expected_key, [expected_key])
    for alias in aliases:
        if alias.lower() in norm_cols:
            return norm_cols[alias.lower()]
    return None


def excel_to_sfc_pfl(
    xlsx_path: Union[str, Path],
    out_dir: Union[str, Path],
    lat: float,
    lon: float,
    site_name: str = "SITE",
) -> Tuple[Path, Path]:
    """Convert an Excel meteorological file to AERMOD .sfc and .pfl files.

    Expected columns in Excel file (case-insensitive matching):
    - datetime: Date and time timestamps
    - wd: Wind direction in degrees (0-360)
    - ws: Wind speed in m/s
    - temp_c: Ambient temperature in degrees Celsius
    - rh: Relative humidity in percent (0-100)
    - cloud: Cloud cover in tenths (0-10) or percentage (0-100)

    Args:
        xlsx_path: Path to the input .xlsx file.
        out_dir: Output directory where .sfc and .pfl files will be created.
        lat: Site latitude in decimal degrees (-90.0 to 90.0).
        lon: Site longitude in decimal degrees (-180.0 to 180.0).
        site_name: Station/site name identifier (up to 8 alphanumeric chars).

    Returns:
        Tuple of (sfc_path, pfl_path) as pathlib.Path objects.

    Raises:
        FileNotFoundError: If xlsx_path does not exist.
        ValueError: If required columns cannot be found or data is empty.
    """
    xlsx_file = Path(xlsx_path).resolve()
    if not xlsx_file.is_file():
        raise FileNotFoundError(f"Meteorological Excel file not found: {xlsx_file}")

    out_directory = Path(out_dir).resolve()
    out_directory.mkdir(parents=True, exist_ok=True)

    # Sanitize site identifier
    clean_site = "".join(c for c in str(site_name) if c.isalnum() or c == "_")[:8].upper() or "SITE"

    # Read Excel via pandas + openpyxl engine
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
        raise ValueError(
            f"Missing required meteorological column(s): {missing_str}. "
            f"Available columns in Excel: [{avail}]. "
            f"Required parameters: datetime, wd (wind direction), ws (wind speed), "
            f"temp_c (temp Celsius), rh (relative humidity), cloud (cloud cover)."
        )

    # 1. Parse Datetime & Hour (AERMOD 1-24 convention)
    dt_col = matched_cols["datetime"]
    try:
        dt_series = pd.to_datetime(df[dt_col])
    except Exception as exc:
        raise ValueError(f"Could not parse '{dt_col}' as datetime: {exc}") from exc

    years = dt_series.dt.year.to_numpy()
    months = dt_series.dt.month.to_numpy()
    days = dt_series.dt.day.to_numpy()
    # Support day_of_year (pandas >= 2.2/3.0) with fallback to dayofyear
    if hasattr(dt_series.dt, "day_of_year"):
        jdays = dt_series.dt.day_of_year.to_numpy()
    else:
        jdays = dt_series.dt.dayofyear.to_numpy()
    raw_hours = dt_series.dt.hour.to_numpy()  # 0..23

    # Check if a dedicated 'hour' column with 1-24 already exists
    hour_col = _resolve_column(df.columns.tolist(), "hour")
    if hour_col and df[hour_col].min() >= 1 and df[hour_col].max() <= 24:
        hours = df[hour_col].astype(int).to_numpy()
    else:
        # Convert standard 0-23 hours to AERMOD 1-24 ending-hour convention
        # Hour 0 (00:00) represents the 1st hour ending (or 24 of previous, but
        # for a continuous local run, 0 -> 1, 23 -> 24 aligns the observations)
        hours = raw_hours + 1

    # 2. Temperature in Celsius and Kelvin
    t_c = pd.to_numeric(df[matched_cols["temp_c"]], errors="coerce").to_numpy(dtype=float)
    if np.isnan(t_c).any():
        # Fill missing temperatures with series mean or standard 20°C
        mean_t = np.nanmean(t_c) if not np.isnan(t_c).all() else 20.0
        t_c = np.nan_to_num(t_c, nan=mean_t)
    temp_k = t_c + 273.15

    # 3. Wind speed: clip calm wind speed to minimum 0.5 m/s
    ws = pd.to_numeric(df[matched_cols["ws"]], errors="coerce").to_numpy(dtype=float)
    if np.isnan(ws).any():
        mean_ws = np.nanmean(ws) if not np.isnan(ws).all() else 2.5
        ws = np.nan_to_num(ws, nan=mean_ws)
    ws = np.clip(ws, 0.5, 50.0)

    # 4. Wind direction: handle wd % 360, zero converted to 360
    wd = pd.to_numeric(df[matched_cols["wd"]], errors="coerce").to_numpy(dtype=float)
    if np.isnan(wd).any():
        wd = np.nan_to_num(wd, nan=270.0)
    wd = wd % 360.0
    wd = np.where(wd == 0.0, 360.0, wd)

    # 5. Cloud cover: safely default missing, handle 0-10 or 0-100%
    cloud_raw = pd.to_numeric(df[matched_cols["cloud"]], errors="coerce").to_numpy(dtype=float)
    cloud_raw = np.nan_to_num(cloud_raw, nan=0.0)
    if np.nanmax(cloud_raw) > 10.0:
        # Assumed percentage 0-100% -> convert to tenths 0-10
        ccvr = np.clip(np.round(cloud_raw / 10.0), 0, 10).astype(int)
    else:
        ccvr = np.clip(np.round(cloud_raw), 0, 10).astype(int)

    # 6. Relative humidity: safely default missing to 50%
    rh = pd.to_numeric(df[matched_cols["rh"]], errors="coerce").to_numpy(dtype=float)
    rh = np.nan_to_num(rh, nan=50.0)
    rh = np.clip(rh, 0.0, 100.0)

    # =========================================================================
    # Boundary Layer Parameters (Screening / Testing Defaults)
    #
    # NOTE: The formulas below generate valid physical screening approximations
    # for sensible heat flux, friction velocity, mixing heights, and Monin-Obukhov
    # length. In regulatory mode, AERMET with upper-air soundings should be used.
    # Hook for future AERMET ONSITE format export is provided below.
    # =========================================================================
    n_rows = len(df)
    z0 = 0.1000  # Surface roughness length (m) - mixed rural/suburban
    albedo = 0.20
    bowen = 1.00
    zref_wind = 10.0  # Anemometer measurement height (m)
    zref_temp = 2.0   # Temperature sensor height (m)
    von_karman = 0.40
    g = 9.81
    rho_cp = 1205.0   # Density * specific heat capacity of air (J / m^3 / K)

    # Neutral log-profile estimate for friction velocity u*
    ln_z_ratio = math.log(zref_wind / z0)  # ln(10 / 0.1) ~ 4.605
    ustar = np.clip((von_karman * ws) / ln_z_ratio, 0.10, 3.0)

    # Daytime vs Nighttime classification: daytime between 07:00 and 18:00
    is_day = (hours >= 7) & (hours <= 18)

    # Sensible heat flux H (W/m^2)
    # Daytime: Solar driven, modulated by cloud cover (75 to 150 W/m^2)
    # Nighttime: Radiative cooling loss (-15 W/m^2)
    h_flux = np.where(is_day, 150.0 * (1.0 - 0.05 * ccvr), -15.0)

    # Monin-Obukhov length L (m): L = - (rho * cp * T * u*^3) / (k * g * H)
    l_m = np.zeros(n_rows, dtype=float)
    denom = von_karman * g * h_flux
    valid_denom = np.abs(denom) > 1e-4
    l_m[valid_denom] = - (rho_cp * temp_k[valid_denom] * (ustar[valid_denom] ** 3)) / denom[valid_denom]
    # Bound daytime (unstable, negative) and nighttime (stable, positive)
    l_m = np.where(is_day, np.clip(l_m, -500.0, -10.0), np.clip(l_m, 10.0, 500.0))

    # Convective mixing height Zic (m) & Convective velocity scale w* (m/s)
    # Nighttime values: AERMOD flag -999. for Zic, -9.000 for w*, -9.000 for VPTG
    zic = np.where(is_day, 1000.0, -999.0)
    safe_zic = np.where(is_day, 1000.0, 0.0)
    safe_flux = np.where(is_day, np.maximum(h_flux, 0.0), 0.0)
    wstar_calc = np.maximum(0.1, (g * safe_flux * safe_zic / (rho_cp * temp_k)) ** (1.0 / 3.0))
    wstar = np.where(is_day, wstar_calc, -9.000)
    vptg = np.where(is_day, 0.020, -9.000)

    # Mechanical mixing height Zim (m): Venkatram screening formula Zim ~ 2400 * u*^1.5
    zim = np.clip(2400.0 * (ustar ** 1.5), 200.0, 1500.0)

    # Output file paths
    sfc_path = out_directory / f"{site_name.lower()}.sfc"
    pfl_path = out_directory / f"{site_name.lower()}.pfl"

    # =========================================================================
    # Write .sfc file (AERMET surface meteorology)
    # =========================================================================
    lat_card = "N" if lat >= 0 else "S"
    lon_card = "E" if lon >= 0 else "W"
    sfc_header = (
        f"  {abs(lat):6.3f}{lat_card}  {abs(lon):6.3f}{lon_card}  "
        f"UA_ID:  {clean_site}  SF_ID:  {clean_site}  OS_ID:  {clean_site}  "
        f"VERSION:  23132\n"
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

    # =========================================================================
    # Write .pfl file (AERMET profile meteorology)
    # =========================================================================
    pfl_lines = []
    for i in range(n_rows):
        yr_2d = int(years[i] % 100)
        mo = int(months[i])
        dy = int(days[i])
        hr = int(hours[i])
        wd_val = float(wd[i])
        ws_val = float(ws[i])
        tc_val = float(t_c[i])

        # Profile format: Year Month Day Hour Height TopFlag WindDir WindSpeed TempC SigmaTheta SigmaW
        pfl_line = (
            f"{yr_2d:02d} {mo:02d} {dy:02d} {hr:02d}  "
            f"{zref_wind:5.1f} 1 {wd_val:6.1f} {ws_val:6.2f} {tc_val:6.2f} -99.0 -99.0\n"
        )
        pfl_lines.append(pfl_line)

    pfl_path.write_text("".join(pfl_lines), encoding="ascii")

    return sfc_path, pfl_path


def export_aermet_onsite_format(df: pd.DataFrame, out_path: Union[str, Path]) -> Path:
    """Hook for future AERMET ONSITE meteorological format export.

    Formats the dataset to AERMET ONSITE pathway specifications
    for multi-level met towers or full Stage 1-3 AERMET processing.

    Args:
        df: Input DataFrame with meteorological parameters.
        out_path: Target path for the onsite ASCII file.

    Returns:
        Path to the exported onsite file.
    """
    out_file = Path(out_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)
    # Placeholder hook for future full AERMET Stage 1-3 ingestion
    df.to_csv(out_file, sep=" ", index=False)
    return out_file
