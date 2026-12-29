"""Pure Python AERMOD Pipeline Runner with Production-Grade Corrections.

Key Capabilities:
1. Strict Emission Units & Geometry Normalization:
   - Converts total emission rate (g/s) to area-normalized rate (g/(s·m²)) for
     LINE, AREAPOLY, and OPENPIT sources.
   - Uses actual roadway width for LINE initial lateral dimension.
   - Sets OPENPIT coordinates to the South-West (SW) corner as required by AERMOD.
   - Supports pollutant-specific emission rates (emis_pm10, emis_pm25, emis_so2, emis_nox)
     with graceful fallback to emis_rate.
2. Pre-Run Validation & Readable Error Checks:
   - Catches non-positive stack heights/diameters, negative emissions, invalid paths,
     geographic degree CRSs (EPSG:4326), and empty source inventories BEFORE calling aermod.exe.
   - Regex-based error parser extracts ONLY FATAL (E###) and WARNING (W###) messages,
     preventing warnings like W481 from triggering false fatal alerts.
3. Execution Integrity & DEM Handling:
   - Wipes old output files before running to prevent false success.
   - Checks binary exit codes (proc.returncode != 0).
   - If DEM is specified without AERMAP preprocessor execution, enforces FLAT terrain
     screening mode to avoid running ELEVATED with zero receptor heights.
4. Source Groups (SRCGROUP) & Per-Group Contours:
   - Tags sources by group (<= 8 chars, e.g. MINING, HAUL_RD, CHP, ALL).
   - Generates SRCGROUP and per-group PLOTFILE lines in aermod.inp.
   - Parses each group's .PLT into separate results_<GRP>.csv and contours_<GRP>.geojson.
5. Multi-Pollutant Runs (Multi-Chem):
   - Executes batch runs for PM10, PM2.5, SO2, NOx from the same geometry using
     each pollutant's specific emission rate in clean subdirectories.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

import matplotlib
matplotlib.use("Agg")  # Headless non-GUI backend
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

import pyaermod
from pyaermod import (
    AERMODProject,
    AreaPolySource,
    CartesianGrid,
    ControlPathway,
    LineSource,
    MeteorologyPathway,
    OpenPitSource,
    OutputPathway,
    PointSource,
    ReceptorPathway,
    SourceGroupDefinition,
    SourcePathway,
    Validator,
)

from .schema import get_effective_emission_rate, validate_attributes


def _extract_crs_name(sources_data: Any) -> str:
    """Extract CRS auth id from sources dictionary or GeoJSON."""
    if isinstance(sources_data, dict):
        crs = sources_data.get("crs")
        if isinstance(crs, dict):
            props = crs.get("properties", {})
            return str(props.get("name", "EPSG:32644"))
        elif isinstance(crs, str) and crs.strip():
            return crs.strip()
    return "EPSG:32644"


def _is_unsupported_crs(crs_name: str, bbox: Optional[Tuple[float, float, float, float]] = None) -> Tuple[bool, str]:
    """Check if a CRS is unsupported by AERMOD (geographic degrees or non-metric units like feet).

    Returns (is_unsupported, description_reason).
    """
    c_str = str(crs_name).strip().upper()

    # 1. Non-metric units (feet, survey feet)
    if any(k in c_str.lower() for k in ("foot", "feet", "ft", "us-ft")):
        return True, f"CRS '{crs_name}' uses non-metric units (feet). AERMOD requires Cartesian coordinates in meters (e.g. UTM)."

    # 2. Known State Plane / Feet EPSG codes (e.g. EPSG:2263 - NAD83 / New York Long Island ftUS)
    known_feet_codes = ("2263", "2225", "2226", "2227", "2228", "2229", "2230", "2260", "2261", "2262", "2918", "3435")
    if any(code in c_str for code in known_feet_codes):
        if "UTM" not in c_str:
            return True, f"CRS '{crs_name}' is a projected system in US Survey Feet. AERMOD requires coordinates in meters."

    # 3. Obvious angular / degree keywords
    if any(k in c_str.lower() for k in ("degree", "deg", "geographic", "latlon", "lat/lon", "latitude")):
        return True, f"CRS definition specifies angular degrees ({crs_name})"

    # 4. Known geographic coordinate systems (unless explicit projected UTM zone is mentioned)
    geo_codes = ("4326", "4269", "4267", "4759", "4979", "CRS84", "CRS:84", "OGC:CRS84")
    if any(code in c_str for code in geo_codes):
        if "UTM" not in c_str and "ZONE" not in c_str and "PROJ" not in c_str:
            return True, f"Known geographic coordinate system ({crs_name})"

    # 5. Use pyproj inspection if available
    try:
        import pyproj
        alias = crs_name.strip()
        if "CRS84" in alias.upper():
            alias = "OGC:CRS84"
        proj_crs = pyproj.CRS.from_user_input(alias)
        if proj_crs.is_geographic:
            return True, f"Geographic CRS '{crs_name}' uses angular degrees"
        for axis in proj_crs.axis_info:
            uname = axis.unit_name.lower()
            if any(k in uname for k in ("foot", "feet", "ft", "yard", "mile")):
                return True, f"CRS '{crs_name}' uses non-metric units ({axis.unit_name}). AERMOD requires Cartesian coordinates in meters (e.g. UTM)."
    except Exception:
        pass

    # 6. Bounding box heuristic: if all coordinates are within [-180, 180] and [-90, 90]
    # and not explicitly projected UTM
    if bbox is not None:
        min_x, min_y, max_x, max_y = bbox
        if (
            -180.0 <= min_x <= 180.0
            and -180.0 <= max_x <= 180.0
            and -90.0 <= min_y <= 90.0
            and -90.0 <= max_y <= 90.0
            and "UTM" not in c_str
            and "326" not in c_str
            and "327" not in c_str
        ):
            return True, f"Source coordinates lie within decimal degree bounds ({min_x:.4f}, {min_y:.4f})"

    return False, ""


def _is_geographic_crs(crs_name: str, bbox: Optional[Tuple[float, float, float, float]] = None) -> Tuple[bool, str]:
    """Compatibility alias for _is_unsupported_crs."""
    return _is_unsupported_crs(crs_name, bbox=bbox)


POLLUTANT_MAP: Dict[str, str] = {
    "PM10": "PM10",
    "PM2.5": "PM25",
    "PM25": "PM25",
    "SO2": "SO2",
    "NOX": "NO2",
    "NO2": "NO2",
    "CO": "CO",
    "O3": "O3",
    "LEAD": "OTHER",
}


def clean_pollutant_id(pollutant: str) -> str:
    """Normalize pollutant identifier to AERMOD standard (e.g. PM2.5 -> PM25, NOx -> NO2)."""
    p_up = str(pollutant).strip().upper()
    if p_up in POLLUTANT_MAP:
        return POLLUTANT_MAP[p_up]
    cleaned = p_up.replace(".", "")
    if cleaned in ("PM10", "PM25", "SO2", "NO2", "CO", "O3"):
        return cleaned
    return "OTHER"


_GROUP_TAG_CACHE: Dict[str, str] = {}


def sanitize_group_tag(tag: str) -> str:
    """Sanitize group tag to 8 characters for EPA AERMOD, preventing collisions between similar names.

    E.g. HAUL_ROAD_N -> HAUL_R_N, HAUL_ROAD_S -> HAUL_R_S (both 8 chars, distinct).
    """
    raw = re.sub(r"[^A-Z0-9_]", "", str(tag).strip().upper())
    if not raw:
        return "ALL"
    if len(raw) <= 8:
        return raw
    if raw in _GROUP_TAG_CACHE:
        return _GROUP_TAG_CACHE[raw]

    # Candidate 1: prefix6 + '_' + suffix1 (e.g. HAUL_ROAD_N -> HAUL_R_N)
    candidate = f"{raw[:6]}_{raw[-1]}"
    used = set(_GROUP_TAG_CACHE.values())
    if candidate not in used:
        _GROUP_TAG_CACHE[raw] = candidate
        return candidate

    # Candidate 2: numbered suffix
    for i in range(1, 100):
        c = f"{raw[:5]}_{i:02d}"
        if c not in used:
            _GROUP_TAG_CACHE[raw] = c
            return c
    return raw[:8]


def _extract_source_groups(group_raw: Any) -> List[str]:
    """Parse comma/semicolon-separated group tags, defaulting to ['ALL'].
    Enforces EPA AERMOD 8-character limit for group tags while preventing collisions.
    """
    if not group_raw or pd.isna(group_raw):
        return ["ALL"]
    raw_tags = [g.strip().upper() for g in re.split(r"[,;]+", str(group_raw)) if g.strip()]
    tags: List[str] = []
    for t in raw_tags:
        cleaned = sanitize_group_tag(t)
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
    if "ALL" not in tags:
        tags.append("ALL")
    return tags or ["ALL"]


def _polygon_area(verts: Sequence[Tuple[float, float]]) -> float:
    """Calculate the 2D planar area of a polygon using the Shoelace formula."""
    n = len(verts)
    if n < 3:
        return 0.0
    area = 0.0
    for i in range(n):
        j = (i + 1) % n
        area += verts[i][0] * verts[j][1]
        area -= verts[j][0] * verts[i][1]
    return abs(area) / 2.0


def _detect_sfc_start_year(sfc_path_or_name: str) -> int:
    """Inspect the first data line of a surface file to determine start year, fallback to current calendar year."""
    try:
        p = Path(sfc_path_or_name)
        if p.is_file():
            with open(p, "r", encoding="latin-1") as f:
                header = f.readline()
                data_line = f.readline()
                parts = data_line.split()
                if len(parts) >= 1 and parts[0].isdigit():
                    yr = int(parts[0])
                    return 2000 + yr if yr < 100 else yr
    except Exception:
        pass
    return datetime.now().year


def _filter_duplicate_vertices(pts: Sequence[Tuple[float, float]], min_dist: float = 0.01) -> List[Tuple[float, float]]:
    """Filter out consecutive duplicate or near-duplicate vertices (e.g. from mouse double-clicks)."""
    if not pts:
        return []
    res = [(float(pts[0][0]), float(pts[0][1]))]
    for p in pts[1:]:
        px, py = float(p[0]), float(p[1])
        if math.hypot(px - res[-1][0], py - res[-1][1]) >= min_dist:
            res.append((px, py))
    return res


def _generate_segment_id(base_sid: str, seg_idx: int, existing_ids: Set[str]) -> str:
    """Generate a unique AERMOD-compliant source ID (<= 12 chars) for a line segment.

    Guarantees uniqueness across all sources, avoids collisions for road names that share
    prefixes (e.g. HAUL_ROAD_NORTH vs HAUL_ROAD_SOUTH), and preserves distinguishing name tokens.
    """
    suffix = f"_{seg_idx}"
    max_base_len = 12 - len(suffix)
    clean_base = re.sub(r"[^A-Za-z0-9_]", "", str(base_sid).strip().upper())
    if not clean_base:
        clean_base = "LINE"

    # Candidate 1: clean_base + suffix if it directly fits in 12 chars
    if len(clean_base) <= max_base_len:
        cand1 = f"{clean_base}{suffix}"
        if cand1 not in existing_ids:
            existing_ids.add(cand1)
            return cand1

    # Candidate 2: prefix + last distinguishing character of base + suffix
    # e.g., HAUL_ROAD_A (11) with _1 (2) -> HAUL_ROADA_1 (12)
    last_char = clean_base[-1]
    prefix_len = max(1, max_base_len - 1)
    cand2 = f"{clean_base[:prefix_len]}{last_char}{suffix}"
    if cand2 not in existing_ids:
        existing_ids.add(cand2)
        return cand2

    # Candidate 3: simple truncation of base
    cand3 = f"{clean_base[:max_base_len]}{suffix}"
    if cand3 not in existing_ids:
        existing_ids.add(cand3)
        return cand3

    # Candidate 4: iterate alphabet disambiguator
    for char_code in range(ord('A'), ord('Z') + 1):
        letter = chr(char_code)
        cand4 = f"{clean_base[:max(1, max_base_len - 2)]}_{letter}{suffix}"
        if len(cand4) <= 12 and cand4 not in existing_ids:
            existing_ids.add(cand4)
            return cand4

    # Candidate 5: fallback with counter
    for num in range(1, 1000):
        n_suf = f"_{num}"
        cand5 = f"{clean_base[:max(1, 12 - len(n_suf))]}{n_suf}"
        if cand5 not in existing_ids:
            existing_ids.add(cand5)
            return cand5

    existing_ids.add(cand1)
    return cand1


def _normalize_sources(
    sources_data: Any,
    pollutant: str = "PM10",
) -> Tuple[List[Any], Tuple[float, float, float, float], Dict[str, List[str]]]:
    """Convert input sources dictionary or GeoJSON FeatureCollection to pyaermod sources.

    Converts total mass emission rates (g/s) to area-normalized rates (g/(s·m²))
    for LINE, AREAPOLY, and OPENPIT sources. Sets SW corner for OPENPIT.
    Never invents dummy sources if input is empty.

    Returns:
        Tuple of (list_of_pyaermod_sources, (min_x, min_y, max_x, max_y), group_mapping)
    """
    pyaermod_sources: List[Any] = []
    all_x: List[float] = []
    all_y: List[float] = []
    group_mapping: Dict[str, List[str]] = {}
    used_source_ids: Set[str] = set()

    def _register_groups(source_id: str, grp_field: Any):
        groups = _extract_source_groups(grp_field)
        for g in groups:
            group_mapping.setdefault(g, []).append(source_id)

    # Case 1: Standard GeoJSON FeatureCollection
    if isinstance(sources_data, dict) and sources_data.get("type") == "FeatureCollection":
        features = sources_data.get("features", [])
        for idx, feat in enumerate(features):
            geom = feat.get("geometry", {})
            gtype = geom.get("type", "")
            coords = geom.get("coordinates", [])
            props = feat.get("properties", {})

            stype = str(props.get("source_type", "")).upper()
            if not stype:
                if gtype == "Point":
                    stype = "POINT"
                elif gtype in ("LineString", "MultiLineString"):
                    stype = "LINE"
                elif gtype == "Polygon":
                    stype = "AREAPOLY"
                else:
                    stype = "POINT"

            attrs = validate_attributes(stype, props, prefix_id=f"{stype}_{idx+1}")
            sid = attrs["source_id"]
            total_rate = get_effective_emission_rate(attrs, pollutant)
            calc_rate = float(total_rate) if (total_rate is not None) else 0.0

            if stype == "POINT" and gtype == "Point" and len(coords) >= 2:
                _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                used_source_ids.add(sid)
                x, y = float(coords[0]), float(coords[1])
                all_x.append(x)
                all_y.append(y)
                src_obj = PointSource(
                    source_id=sid,
                    x_coord=x,
                    y_coord=y,
                    base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                    emission_rate=calc_rate,  # Point sources use g/s directly
                    stack_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                    stack_temp=float(attrs["temp_k"]) if attrs.get("temp_k") is not None else 0.0,
                    exit_velocity=float(attrs["exit_vel"]) if attrs.get("exit_vel") is not None else 0.0,
                    stack_diameter=float(attrs["diam_m"]) if attrs.get("diam_m") is not None else 0.0,
                )
                src_obj._effective_rate = total_rate
                src_obj._raw_release_h = attrs.get("release_h")
                src_obj._raw_temp_k = attrs.get("temp_k")
                src_obj._raw_exit_vel = attrs.get("exit_vel")
                src_obj._raw_diam_m = attrs.get("diam_m")
                pyaermod_sources.append(src_obj)

            elif stype == "LINE" and coords:
                raw_pts = [(float(p[0]), float(p[1])) for p in (coords if gtype == "LineString" else coords[0])]
                pts = _filter_duplicate_vertices(raw_pts)
                if len(pts) < 2:
                    _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                    dummy_x = pts[0][0] if pts else 0.0
                    dummy_y = pts[0][1] if pts else 0.0
                    src_obj = LineSource(
                        source_id=sid,
                        x_start=dummy_x,
                        y_start=dummy_y,
                        x_end=dummy_x,
                        y_end=dummy_y,
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        initial_lateral_dimension=0.0,
                        initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                        emission_rate=0.0,
                    )
                    src_obj._effective_rate = total_rate
                    src_obj._geom_error = "Line has fewer than 2 distinct vertices (zero length or all duplicate vertices)."
                    pyaermod_sources.append(src_obj)
                    continue

                for px, py in pts:
                    all_x.append(px)
                    all_y.append(py)

                # Multi-segment line calculation: divide emissions proportionally by segment length
                seg_lengths = [math.hypot(pts[i+1][0] - pts[i][0], pts[i+1][1] - pts[i][1]) for i in range(len(pts) - 1)]
                total_length = max(1.0, sum(seg_lengths))
                width = max(0.1, float(attrs.get("width_m", 10.0)))
                line_area = max(1.0, total_length * width)
                # Convert total g/s to area-normalized rate g/(s·m²)
                line_rate = calc_rate / line_area

                if len(pts) == 2:
                    _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                    used_source_ids.add(sid)
                    src_obj = LineSource(
                        source_id=sid,
                        x_start=pts[0][0],
                        y_start=pts[0][1],
                        x_end=pts[1][0],
                        y_end=pts[1][1],
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        initial_lateral_dimension=width,  # Road width (meters) for SRCPARAM field 3
                        initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),  # Initial sigma-z (meters)
                        emission_rate=line_rate,  # g/(s·m²)
                    )
                    src_obj._effective_rate = total_rate
                    pyaermod_sources.append(src_obj)
                else:
                    # Write one LINE source per segment with proportional emission rate
                    for i in range(len(pts) - 1):
                        seg_id = _generate_segment_id(sid, i + 1, used_source_ids)
                        _register_groups(seg_id, attrs.get("src_group", props.get("src_group", "ALL")))
                        seg_len = seg_lengths[i]
                        seg_eff_rate = total_rate * (seg_len / total_length) if total_rate is not None else None
                        src_obj = LineSource(
                            source_id=seg_id,
                            x_start=pts[i][0],
                            y_start=pts[i][1],
                            x_end=pts[i+1][0],
                            y_end=pts[i+1][1],
                            base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                            release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                            initial_lateral_dimension=width,
                            initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                            emission_rate=line_rate,
                        )
                        src_obj._effective_rate = seg_eff_rate
                        pyaermod_sources.append(src_obj)

            elif stype == "AREAPOLY" and gtype == "Polygon" and coords:
                _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                used_source_ids.add(sid)
                ring = coords[0]
                verts = [(float(pt[0]), float(pt[1])) for pt in ring]
                if len(verts) > 3 and verts[0] == verts[-1]:
                    verts = verts[:-1]
                for vx, vy in verts:
                    all_x.append(vx)
                    all_y.append(vy)

                poly_area = _polygon_area(verts)
                area_norm = max(1.0, poly_area)
                area_rate = calc_rate / area_norm  # g/(s·m²)

                src_obj = AreaPolySource(
                    source_id=sid,
                    vertices=verts,
                    base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                    release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                    initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                    emission_rate=area_rate,  # g/(s·m²)
                )
                src_obj._effective_rate = total_rate
                pyaermod_sources.append(src_obj)

            elif stype == "OPENPIT":
                _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                used_source_ids.add(sid)
                if gtype == "Polygon" and coords:
                    ring = coords[0]
                    xs = [float(pt[0]) for pt in ring]
                    ys = [float(pt[1]) for pt in ring]
                    x_sw = float(min(xs))
                    y_sw = float(min(ys))
                    x_dim = max(10.0, float(max(xs) - min(xs)))
                    y_dim = max(10.0, float(max(ys) - min(ys)))
                else:
                    x_val = float(coords[0]) if coords else 0.0
                    y_val = float(coords[1]) if coords else 0.0
                    x_dim = 100.0
                    y_dim = 100.0
                    x_sw = x_val - x_dim / 2.0
                    y_sw = y_val - y_dim / 2.0

                all_x.extend([x_sw, x_sw + x_dim])
                all_y.extend([y_sw, y_sw + y_dim])
                pit_area = max(1.0, x_dim * y_dim)
                pit_rate = calc_rate / pit_area  # g/(s·m²)
                depth = max(0.1, float(attrs.get("pit_depth", 10.0)))
                vol = x_dim * y_dim * depth

                src_obj = OpenPitSource(
                    source_id=sid,
                    x_coord=x_sw,
                    y_coord=y_sw,
                    base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                    emission_rate=pit_rate,  # g/(s·m²)
                    release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                    x_dimension=x_dim,
                    y_dimension=y_dim,
                    pit_volume=vol,
                    angle=0.0,
                )
                src_obj._effective_rate = total_rate
                pyaermod_sources.append(src_obj)

    # Case 2: Standard dictionary keyed by source types
    elif isinstance(sources_data, dict):
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
            items = sources_data.get(stype, [])
            if not isinstance(items, list):
                continue
            for idx, item in enumerate(items):
                attrs = validate_attributes(stype, item, prefix_id=f"{stype}_{idx+1}")
                sid = attrs["source_id"]
                total_rate = get_effective_emission_rate(attrs, pollutant)
                calc_rate = float(total_rate) if (total_rate is not None) else 0.0

                if stype == "POINT":
                    _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                    used_source_ids.add(sid)
                    x = float(item.get("x", item.get("easting", 0.0)))
                    y = float(item.get("y", item.get("northing", 0.0)))
                    all_x.append(x)
                    all_y.append(y)
                    src_obj = PointSource(
                        source_id=sid,
                        x_coord=x,
                        y_coord=y,
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        emission_rate=calc_rate,
                        stack_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        stack_temp=float(attrs["temp_k"]) if attrs.get("temp_k") is not None else 0.0,
                        exit_velocity=float(attrs["exit_vel"]) if attrs.get("exit_vel") is not None else 0.0,
                        stack_diameter=float(attrs["diam_m"]) if attrs.get("diam_m") is not None else 0.0,
                    )
                    src_obj._effective_rate = total_rate
                    src_obj._raw_release_h = attrs.get("release_h")
                    src_obj._raw_temp_k = attrs.get("temp_k")
                    src_obj._raw_exit_vel = attrs.get("exit_vel")
                    src_obj._raw_diam_m = attrs.get("diam_m")
                    pyaermod_sources.append(src_obj)

                elif stype == "LINE":
                    raw_pts = []
                    if "vertices" in item and item["vertices"]:
                        raw_pts = [(float(p[0]), float(p[1])) for p in item["vertices"]]
                    elif "coordinates" in item and item["coordinates"]:
                        raw_pts = [(float(p[0]), float(p[1])) for p in item["coordinates"]]
                    if len(raw_pts) < 2:
                        xs = float(item.get("x_start", item.get("x1", 0.0)))
                        ys = float(item.get("y_start", item.get("y1", 0.0)))
                        xe = float(item.get("x_end", item.get("x2", 100.0)))
                        ye = float(item.get("y_end", item.get("y2", 100.0)))
                        raw_pts = [(xs, ys), (xe, ye)]

                    pts = _filter_duplicate_vertices(raw_pts)
                    if len(pts) < 2:
                        _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                        dummy_x = pts[0][0] if pts else 0.0
                        dummy_y = pts[0][1] if pts else 0.0
                        src_obj = LineSource(
                            source_id=sid,
                            x_start=dummy_x,
                            y_start=dummy_y,
                            x_end=dummy_x,
                            y_end=dummy_y,
                            base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                            release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                            initial_lateral_dimension=0.0,
                            initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                            emission_rate=0.0,
                        )
                        src_obj._effective_rate = total_rate
                        src_obj._geom_error = "Line has fewer than 2 distinct vertices (zero length or all duplicate vertices)."
                        pyaermod_sources.append(src_obj)
                        continue

                    for px, py in pts:
                        all_x.append(px)
                        all_y.append(py)

                    seg_lengths = [math.hypot(pts[i+1][0] - pts[i][0], pts[i+1][1] - pts[i][1]) for i in range(len(pts) - 1)]
                    total_length = max(1.0, sum(seg_lengths))
                    width = max(0.1, float(attrs.get("width_m", 10.0)))
                    line_area = max(1.0, total_length * width)
                    line_rate = calc_rate / line_area  # g/(s·m²)

                    if len(pts) == 2:
                        _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                        used_source_ids.add(sid)
                        src_obj = LineSource(
                            source_id=sid,
                            x_start=pts[0][0],
                            y_start=pts[0][1],
                            x_end=pts[1][0],
                            y_end=pts[1][1],
                            base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                            release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                            initial_lateral_dimension=width,  # Road width (meters)
                            initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                            emission_rate=line_rate,  # g/(s·m²)
                        )
                        src_obj._effective_rate = total_rate
                        pyaermod_sources.append(src_obj)
                    else:
                        # Write one LINE source per segment with proportional emission rate
                        for i in range(len(pts) - 1):
                            seg_id = _generate_segment_id(sid, i + 1, used_source_ids)
                            _register_groups(seg_id, attrs.get("src_group", item.get("src_group", "ALL")))
                            seg_len = seg_lengths[i]
                            seg_eff = total_rate * (seg_len / total_length) if total_rate is not None else None
                            src_obj = LineSource(
                                source_id=seg_id,
                                x_start=pts[i][0],
                                y_start=pts[i][1],
                                x_end=pts[i+1][0],
                                y_end=pts[i+1][1],
                                base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                                release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                                initial_lateral_dimension=width,
                                initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                                emission_rate=line_rate,
                            )
                            src_obj._effective_rate = seg_eff
                            pyaermod_sources.append(src_obj)

                elif stype == "AREAPOLY":
                    _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                    used_source_ids.add(sid)
                    verts_raw = (
                        item.get("vertices")
                        or item.get("polygon")
                        or item.get("coordinates")
                        or [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
                    )
                    if isinstance(verts_raw, str):
                        from .source_excel import _parse_vertices
                        parsed_v = _parse_vertices(verts_raw)
                        verts = parsed_v if parsed_v else [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]
                    else:
                        verts = [(float(pt[0]), float(pt[1])) for pt in verts_raw]
                    if len(verts) > 3 and verts[0] == verts[-1]:
                        verts = verts[:-1]
                    for vx, vy in verts:
                        all_x.append(vx)
                        all_y.append(vy)

                    poly_area = _polygon_area(verts)
                    area_norm = max(1.0, poly_area)
                    area_rate = calc_rate / area_norm  # g/(s·m²)

                    src_obj = AreaPolySource(
                        source_id=sid,
                        vertices=verts,
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                        emission_rate=area_rate,  # g/(s·m²)
                    )
                    src_obj._effective_rate = total_rate
                    pyaermod_sources.append(src_obj)

                elif stype == "OPENPIT":
                    _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                    used_source_ids.add(sid)
                    poly_pts = item.get("polygon") or item.get("coordinates")
                    if poly_pts:
                        xs_pit = [float(p[0]) for p in poly_pts]
                        ys_pit = [float(p[1]) for p in poly_pts]
                        x_sw = min(xs_pit)
                        y_sw = min(ys_pit)
                        x_dim = max(10.0, max(xs_pit) - min(xs_pit))
                        y_dim = max(10.0, max(ys_pit) - min(ys_pit))
                    elif "x_sw" in item and "y_sw" in item:
                        x_sw = float(item["x_sw"])
                        y_sw = float(item["y_sw"])
                        x_dim = max(10.0, float(item.get("x_dimension", item.get("x_dim", 100.0))))
                        y_dim = max(10.0, float(item.get("y_dimension", item.get("y_dim", 100.0))))
                    else:
                        x_val = float(item.get("x", item.get("easting", 0.0)))
                        y_val = float(item.get("y", item.get("northing", 0.0)))
                        x_dim = max(10.0, float(item.get("x_dimension", item.get("x_dim", 100.0))))
                        y_dim = max(10.0, float(item.get("y_dimension", item.get("y_dim", 100.0))))
                        # Convert center coordinate to south-west corner as required by AERMOD
                        x_sw = x_val - x_dim / 2.0
                        y_sw = y_val - y_dim / 2.0

                    all_x.extend([x_sw, x_sw + x_dim])
                    all_y.extend([y_sw, y_sw + y_dim])

                    pit_area = max(1.0, x_dim * y_dim)
                    pit_rate = calc_rate / pit_area  # g/(s·m²)
                    depth = max(0.1, float(attrs.get("pit_depth", 10.0)))
                    vol = x_dim * y_dim * depth

                    src_obj = OpenPitSource(
                        source_id=sid,
                        x_coord=x_sw,
                        y_coord=y_sw,
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        emission_rate=pit_rate,  # g/(s·m²)
                        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        x_dimension=x_dim,
                        y_dimension=y_dim,
                        pit_volume=vol,
                        angle=0.0,
                    )
                    src_obj._effective_rate = total_rate
                    pyaermod_sources.append(src_obj)

    if not pyaermod_sources:
        return [], (0.0, 0.0, 100.0, 100.0), {}

    bbox = (min(all_x), min(all_y), max(all_x), max(all_y))
    return pyaermod_sources, bbox, group_mapping


def _find_duplicate_source_ids(sources_data: Any) -> List[str]:
    """Detect duplicate source IDs across raw input sources (case-insensitive), before line splitting."""
    seen: Set[str] = set()
    duplicates: List[str] = []
    dup_set: Set[str] = set()

    def _check_id(raw_sid: str) -> None:
        key = str(raw_sid).strip().upper()
        if not key:
            return
        if key in seen:
            if key not in dup_set:
                dup_set.add(key)
                duplicates.append(raw_sid)
        else:
            seen.add(key)

    if isinstance(sources_data, dict) and sources_data.get("type") == "FeatureCollection":
        for idx, feat in enumerate(sources_data.get("features", [])):
            geom = feat.get("geometry", {})
            gtype = geom.get("type", "")
            props = feat.get("properties", {})
            stype = str(props.get("source_type", "")).upper()
            if not stype:
                if gtype == "Point":
                    stype = "POINT"
                elif gtype in ("LineString", "MultiLineString"):
                    stype = "LINE"
                elif gtype == "Polygon":
                    stype = "AREAPOLY"
                else:
                    stype = "POINT"
            attrs = validate_attributes(stype, props, prefix_id=f"{stype}_{idx+1}")
            _check_id(attrs["source_id"])
    elif isinstance(sources_data, dict):
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
            items = sources_data.get(stype, [])
            if not isinstance(items, list):
                continue
            for idx, item in enumerate(items):
                attrs = validate_attributes(stype, item, prefix_id=f"{stype}_{idx+1}")
                _check_id(attrs["source_id"])

    return duplicates


def validate_aermod_pre_run(
    sources_data: Any,
    sfc_path: Optional[Union[str, Path]] = None,
    pfl_path: Optional[Union[str, Path]] = None,
    pollutant: str = "PM10",
    avg_time: Union[int, str] = 24,
) -> Tuple[bool, List[str], List[str]]:
    """Perform pre-run validation checks on model inputs before invoking aermod.exe.

    Checks:
    - Geographic degree CRS (EPSG:4326) blocked
    - Empty source inventory blocked
    - Duplicate source IDs blocked (before splitting bent roads)
    - Source ID length <= 12 chars and valid characters
    - Non-positive or missing stack release heights (release_h <= 0)
    - Missing or invalid stack temperature, velocity, or diameter
    - Negative emission rates
    - Invalid or empty surface (.sfc) or profile (.pfl) file paths
    - pyaermod Project Validator rules
    """
    errors: List[str] = []
    warnings: List[str] = []

    # 1. CRS validation: block geographic degrees
    crs_name = _extract_crs_name(sources_data)
    is_geo, reason = _is_geographic_crs(crs_name)
    if is_geo:
        errors.append(
            f"Invalid Coordinate Reference System (CRS '{crs_name}'): "
            f"AERMOD requires a projected Cartesian metric coordinate system (e.g. UTM). "
            f"Geographic degree coordinates are not supported ({reason})."
        )

    # 2. File checks
    if sfc_path is not None:
        sfc_file = Path(sfc_path).resolve()
        if not sfc_file.is_file():
            errors.append(f"Surface met file (.sfc) not found: {sfc_path}")
        elif sfc_file.stat().st_size == 0:
            errors.append(f"Surface met file (.sfc) is empty (0 bytes): {sfc_path}")

    if pfl_path is not None:
        pfl_file = Path(pfl_path).resolve()
        if not pfl_file.is_file():
            errors.append(f"Profile met file (.pfl) not found: {pfl_path}")
        elif pfl_file.stat().st_size == 0:
            errors.append(f"Profile met file (.pfl) is empty (0 bytes): {pfl_path}")

    # 3. Duplicate source ID check (before splitting bent roads into segments)
    dup_ids = _find_duplicate_source_ids(sources_data)
    for dup_sid in dup_ids:
        errors.append(
            f"Duplicate source ID '{dup_sid}': Every source must have a unique source_id "
            f"(case-insensitive) before running AERMOD."
        )

    # 4. Source inventory checks
    pyaermod_sources, bbox, _ = _normalize_sources(sources_data, pollutant=pollutant)
    if not pyaermod_sources:
        errors.append("No emission sources provided. At least one POINT, LINE, AREAPOLY, or OPENPIT source is required.")
        return False, errors, warnings

    if not is_geo:
        is_geo_coords, reason_coords = _is_geographic_crs(crs_name, bbox=bbox)
        if is_geo_coords:
            errors.append(
                f"Invalid Coordinate Reference System (CRS '{crs_name}'): "
                f"Source coordinates lie within angular decimal degree ranges ({reason_coords}). "
                f"AERMOD requires a projected Cartesian metric coordinate system (e.g. UTM meters)."
            )

    for src in pyaermod_sources:
        sid = src.source_id
        if len(sid) > 12:
            errors.append(f"Source '{sid}': Source ID exceeds AERMOD 12-character limit ({len(sid)} chars). Please shorten to <= 12 characters.")
        if not re.match(r"^[A-Za-z0-9_-]+$", sid):
            errors.append(f"Source '{sid}': Source ID contains invalid characters. Only letters, numbers, hyphens, and underscores are allowed.")

        eff_rate = getattr(src, "_effective_rate", None)
        if eff_rate is None:
            errors.append(f"Source '{sid}': Emission rate is missing/blank for pollutant '{pollutant}'. Please specify an emission rate.")
        elif eff_rate < 0:
            errors.append(f"Source '{sid}': Emission rate cannot be negative ({eff_rate} g/s) for pollutant '{pollutant}'.")

        geom_err = getattr(src, "_geom_error", None)
        if geom_err:
            errors.append(f"Source '{sid}': {geom_err}")

        if isinstance(src, PointSource):
            raw_h = getattr(src, "_raw_release_h", None)
            raw_d = getattr(src, "_raw_diam_m", None)
            raw_t = getattr(src, "_raw_temp_k", None)
            raw_v = getattr(src, "_raw_exit_vel", None)

            h = raw_h if raw_h is not None else src.stack_height
            d = raw_d if raw_d is not None else src.stack_diameter
            t = raw_t if raw_t is not None else src.stack_temp
            v = raw_v if raw_v is not None else src.exit_velocity

            if raw_h is None or h <= 0:
                errors.append(f"Point Source '{sid}': Stack release height is required and must be > 0 m (got {h}).")
            if raw_d is None or d <= 0:
                errors.append(f"Point Source '{sid}': Stack inside diameter is required and must be > 0 m (got {d}).")
            elif d < 0.01:
                warnings.append(f"Point Source '{sid}': Stack diameter ({d} m) is unusually small (< 0.01 m).")
            if raw_t is None or t <= 0:
                errors.append(f"Point Source '{sid}': Stack temperature is required and must be > 0 K (got {t}).")
            elif t < 200.0:
                warnings.append(f"Point Source '{sid}': Stack temperature ({t} K) is below ambient range (< 200 K). Check if Celsius was entered instead of Kelvin.")
            if raw_v is None or v < 0:
                errors.append(f"Point Source '{sid}': Stack exit velocity is required and must be >= 0 m/s (got {v}).")

        elif isinstance(src, LineSource):
            w = getattr(src, "initial_lateral_dimension", 1.0)
            if w <= 0 and not geom_err:
                errors.append(f"Line Source '{sid}': Width must be > 0 m (got {w} m).")

        elif isinstance(src, OpenPitSource):
            if src.x_dimension <= 0 or src.y_dimension <= 0:
                errors.append(f"Open Pit Source '{sid}': Pit dimensions must be > 0 m.")
            if src.effective_depth <= 0:
                errors.append(f"Open Pit Source '{sid}': Pit depth must be > 0 m.")

    # Return immediately if fundamental pre-run errors detected
    if errors:
        return False, errors, warnings

    # 4. pyaermod built-in validator
    try:
        pol_id = clean_pollutant_id(pollutant)
        cp = ControlPathway("Validation Check", pollutant_id=pol_id, averaging_periods=[str(avg_time)], regulatory_default=False)
        sp = SourcePathway(sources=pyaermod_sources)
        rp = ReceptorPathway(cartesian_grids=[CartesianGrid("VGRID", bbox[0], 2, 100, bbox[1], 2, 100)])
        mp = MeteorologyPathway("dummy.sfc", "dummy.pfl")
        op = OutputPathway()
        proj = AERMODProject(control=cp, sources=sp, receptors=rp, meteorology=mp, output=op)

        val_result = Validator.validate(proj)
        if not val_result.is_valid:
            for err in val_result.errors:
                msg = str(err).strip()
                if msg and msg not in errors:
                    errors.append(msg)
        for w in val_result.warnings:
            msg = str(w).strip()
            if msg and msg not in warnings:
                warnings.append(msg)
    except Exception as exc:
        warnings.append(f"Pre-run model check encountered: {exc}")

    is_valid = len(errors) == 0
    return is_valid, errors, warnings


def generate_aermod_inp(
    sources_data: Any,
    sfc_filename: str,
    pfl_filename: str,
    pollutant: str = "PM10",
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
    terrain_type: str = "FLAT",
    regulatory_default: bool = False,
    title: str = "AERMOD Dispersion Run",
    start_year: Optional[int] = None,
) -> str:
    """Generate a validated 5-pathway AERMOD input (.inp) string with Source Groups."""
    pyaermod_sources, bbox, group_mapping = _normalize_sources(sources_data, pollutant=pollutant)
    min_x, min_y, max_x, max_y = bbox

    # 1. Control Pathway
    pollutant_clean = clean_pollutant_id(pollutant)
    avg_str = str(avg_time).upper()
    averaging_periods = [avg_str]

    cp = ControlPathway(
        title_one=title,
        pollutant_id=pollutant_clean,
        averaging_periods=averaging_periods,
        terrain_type=terrain_type,
        regulatory_default=regulatory_default,
    )

    # 2. Source Pathway (with SRCGROUP definitions)
    group_defs: List[SourceGroupDefinition] = []
    for grp_name, member_ids in sorted(group_mapping.items()):
        if grp_name != "ALL" and member_ids:
            unique_ids = list(dict.fromkeys(member_ids))
            clean_grp = re.sub(r"[^A-Z0-9_]", "", str(grp_name).strip().upper())[:8]
            group_defs.append(SourceGroupDefinition(clean_grp, unique_ids))

    sp = SourcePathway(sources=pyaermod_sources, group_definitions=group_defs)

    # 3. Receptor Pathway
    x_init = min_x - grid_radius
    y_init = min_y - grid_radius
    x_span = (max_x + grid_radius) - x_init
    y_span = (max_y + grid_radius) - y_init

    x_num = max(2, int(round(x_span / max(1.0, grid_spacing))) + 1)
    y_num = max(2, int(round(y_span / max(1.0, grid_spacing))) + 1)

    grid = CartesianGrid(
        grid_name="GRID1",
        x_init=x_init,
        x_num=x_num,
        x_delta=grid_spacing,
        y_init=y_init,
        y_num=y_num,
        y_delta=grid_spacing,
    )
    rp = ReceptorPathway(cartesian_grids=[grid])

    # 4. Meteorology Pathway
    if start_year is None:
        start_year = _detect_sfc_start_year(sfc_filename)

    mp = MeteorologyPathway(
        surface_file=sfc_filename,
        profile_file=pfl_filename,
        surface_station_id=99999,
        upper_air_station_id=99999,
        data_start_year=start_year,
    )

    # 5. Output Pathway (Per-Group Plotfiles)
    plot_file_groups: List[Tuple[str, str, str]] = []
    for grp_name in sorted(group_mapping.keys()):
        if grp_name != "ALL":
            clean_grp = re.sub(r"[^A-Z0-9_]", "", str(grp_name).strip().upper())[:8]
            plot_file_groups.append((avg_str, clean_grp, f"aermod_{clean_grp}.plt"))

    op = OutputPathway(
        plot_file="aermod_ALL.plt",
        plot_file_averaging=avg_str,
        plot_file_rank="FIRST",
        plot_file_groups=plot_file_groups,
    )

    project = AERMODProject(control=cp, sources=sp, receptors=rp, meteorology=mp, output=op)
    return project.to_aermod_input()


def extract_readable_aermod_errors(
    out_dir: Union[str, Path],
) -> Tuple[bool, List[str], List[str]]:
    """Scan aermod.err and aermod.out to extract ONLY fatal and warning messages.

    Uses strict regex patterns (E### vs W###) to avoid false fatal positives on warning strings.
    """
    directory = Path(out_dir).resolve()
    fatal_lines: List[str] = []
    warning_lines: List[str] = []

    # 1. Check aermod.err first (most direct error listing)
    err_file = directory / "aermod.err"
    if err_file.is_file():
        try:
            with open(err_file, "r", encoding="latin-1", errors="replace") as f:
                for line in f:
                    s = line.strip()
                    if not s or s.startswith("***"):
                        continue
                    # Match AERMOD error pattern: pathway prefix + E### or ERROR:
                    # Require pathway prefix (CO|SO|RE|ME|OU|TG|CA|MX|EV|AP) so source IDs like E101 are not matched
                    is_fatal = bool(
                        re.search(r"\b(?:CO|SO|RE|ME|OU|TG|CA|MX|EV|AP)\s+E\d{3}\b", s)
                        or "FATAL ERROR" in s.upper()
                        or s.startswith("ERROR:")
                        or s.startswith("*   ERROR:")
                    )
                    is_warning = bool(
                        re.search(r"\b(?:CO|SO|RE|ME|OU|TG|CA|MX|EV|AP)\s+W\d{3}\b", s)
                        or "WARNING" in s.upper()
                    )
                    if is_fatal:
                        if s not in fatal_lines:
                            fatal_lines.append(s)
                    elif is_warning:
                        if s not in warning_lines:
                            warning_lines.append(s)
        except Exception:
            pass

    # 2. Check aermod.out summary blocks and verify successful completion
    out_file = directory / "aermod.out"
    if out_file.is_file():
        try:
            with open(out_file, "r", encoding="latin-1", errors="replace") as f:
                content = f.read()

            # Verify if AERMOD finished successfully
            completed_successfully = "AERMOD FINISHES SUCCESSFULLY" in content.upper()

            # Find Fatal Error section
            fatal_match = re.search(
                r"\*\*\* FATAL ERROR MESSAGES \*\*\*(.*?)(?=\*\*\*|\Z)", content, re.DOTALL | re.IGNORECASE
            )
            if fatal_match:
                for line in fatal_match.group(1).splitlines():
                    cleaned = line.strip()
                    if cleaned and not cleaned.startswith("***") and cleaned not in fatal_lines:
                        fatal_lines.append(cleaned)

            # Find Warning section
            warn_match = re.search(
                r"\*\*\* WARNING MESSAGES \*\*\*(.*?)(?=\*\*\*|\Z)", content, re.DOTALL | re.IGNORECASE
            )
            if warn_match:
                for line in warn_match.group(1).splitlines():
                    cleaned = line.strip()
                    if cleaned and not cleaned.startswith("***") and cleaned not in warning_lines:
                        warning_lines.append(cleaned)

            for line in content.splitlines():
                s = line.strip()
                if not s or s.startswith("***") or s.startswith("---"):
                    continue
                if (
                    re.search(r"\b(?:CO|SO|RE|ME|OU|TG|CA|MX|EV|AP)\s+E\d{3}\b", s)
                    or s.startswith("*   ERROR:")
                    or s.startswith("ERROR:")
                ):
                    if s not in fatal_lines:
                        fatal_lines.append(s)
                elif re.search(r"\b(?:CO|SO|RE|ME|OU|TG|CA|MX|EV|AP)\s+W\d{3}\b", s):
                    if s not in warning_lines and s not in fatal_lines:
                        warning_lines.append(s)

            # If AERMOD did not finish successfully and no specific error line was matched,
            # record a fatal error pointing to incomplete execution
            if not completed_successfully and len(fatal_lines) == 0:
                fatal_lines.append(
                    "AERMOD did not finish successfully: completion message 'AERMOD Finishes Successfully' not found in aermod.out."
                )
        except Exception:
            pass
    else:
        fatal_lines.append(
            "AERMOD output file 'aermod.out' was not generated. The simulation aborted or failed to execute."
        )

    has_fatal = len(fatal_lines) > 0
    return has_fatal, fatal_lines, warning_lines


def parse_plotfile_to_csv_and_geojson(
    plt_path: Union[str, Path],
    csv_out_path: Union[str, Path],
    geojson_out_path: Union[str, Path],
    crs_name: str = "EPSG:32644",
    group_name: str = "ALL",
) -> Tuple[Path, Path]:
    """Parse an AERMOD .PLT file into results.csv and contours.geojson for a source group."""
    plt_file = Path(plt_path).resolve()
    csv_file = Path(csv_out_path).resolve()
    geojson_file = Path(geojson_out_path).resolve()

    if not plt_file.is_file():
        raise FileNotFoundError(f"Plot file not found: {plt_file}")

    rows: List[Dict[str, Any]] = []
    with open(plt_file, "r", encoding="latin-1", errors="replace") as f:
        for line in f:
            stripped = line.strip()
            if not stripped or stripped.startswith("*"):
                continue
            parts = stripped.split()
            if len(parts) >= 3:
                try:
                    x = float(parts[0])
                    y = float(parts[1])
                    conc = float(parts[2])
                    rank = parts[8] if len(parts) > 8 else "1ST"
                    date_val = parts[10] if len(parts) > 10 else ""
                    rows.append({
                        "x": x,
                        "y": y,
                        "max_conc": conc,
                        "rank": rank,
                        "date": date_val,
                        "group": group_name,
                    })
                except (ValueError, IndexError):
                    continue

    if not rows:
        raise ValueError(f"No valid receptor concentration records found in '{plt_file}'")

    df = pd.DataFrame(rows)

    # 1. Write results.csv
    csv_file.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(csv_file, index=False, columns=["x", "y", "max_conc", "rank", "date"])

    # 2. Build 2D meshgrid for contour generation
    xs = np.sort(df["x"].unique())
    ys = np.sort(df["y"].unique())

    if len(xs) >= 2 and len(ys) >= 2:
        grid_df = df.pivot_table(index="y", columns="x", values="max_conc", aggfunc="max")
        grid_df = grid_df.reindex(index=ys, columns=xs)
        Z = np.nan_to_num(grid_df.to_numpy(), nan=0.0)
        X, Y = np.meshgrid(xs, ys)
    else:
        X, Y = np.meshgrid([0.0, 100.0], [0.0, 100.0])
        Z = np.zeros_like(X)

    min_z = float(np.min(Z))
    max_z = float(np.max(Z))

    fig, ax = plt.subplots(figsize=(6, 6))
    if max_z > min_z:
        levels = np.linspace(min_z, max_z, 8)
        cs = ax.contourf(X, Y, Z, levels=levels)
    else:
        cs = ax.contourf(X, Y, Z, levels=[min_z - 1.0, min_z, min_z + 1.0])

    features: List[Dict[str, Any]] = []

    # Matplotlib 3.8+ compatible extraction via cs.allsegs
    if hasattr(cs, "allsegs"):
        for i, segs in enumerate(cs.allsegs):
            low = float(cs.levels[i]) if i < len(cs.levels) else 0.0
            high = float(cs.levels[i + 1]) if i + 1 < len(cs.levels) else low + 1.0
            for seg in segs:
                if len(seg) < 3:
                    continue
                ring = seg.tolist()
                if ring[0] != ring[-1]:
                    ring.append(ring[0])
                if len(ring) < 4:
                    continue

                feat = {
                    "type": "Feature",
                    "properties": {
                        "group": group_name,
                        "level_min": round(low, 4),
                        "level_max": round(high, 4),
                        "level_label": f"{low:.2f} - {high:.2f}",
                        "value": round((low + high) / 2.0, 4),
                    },
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [ring],
                    },
                }
                features.append(feat)

    plt.close(fig)

    geojson_dict = {
        "type": "FeatureCollection",
        "crs": {
            "type": "name",
            "properties": {"name": crs_name},
        },
        "features": features,
    }

    geojson_file.parent.mkdir(parents=True, exist_ok=True)
    with open(geojson_file, "w", encoding="utf-8") as f:
        json.dump(geojson_dict, f, indent=2)

    return csv_file, geojson_file


def run_aermod_pipeline(
    sources_geojson_dict: Any,
    sfc_path: Union[str, Path],
    pfl_path: Union[str, Path],
    dem_path: Optional[Union[str, Path]],
    output_dir: Union[str, Path],
    bin_dir: Union[str, Path],
    pollutant: Union[str, List[str]] = "PM10",
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
    timeout_seconds: Optional[int] = 3600,
    cancel_event: Optional[Any] = None,
    process_holder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute AERMOD simulation with Pre-Run Validation, Clean Execution & Per-Group Contours."""
    # Delegate multi-pollutant runs
    if isinstance(pollutant, (list, tuple)):
        if len(pollutant) > 1:
            return run_multi_pollutant_pipeline(
                sources_geojson_dict=sources_geojson_dict,
                sfc_path=sfc_path,
                pfl_path=pfl_path,
                dem_path=dem_path,
                output_dir=output_dir,
                bin_dir=bin_dir,
                pollutants=list(pollutant),
                avg_time=avg_time,
                grid_spacing=grid_spacing,
                grid_radius=grid_radius,
                timeout_seconds=timeout_seconds,
                cancel_event=cancel_event,
                process_holder=process_holder,
            )
        elif len(pollutant) == 1:
            pollutant = pollutant[0]
        else:
            pollutant = "PM10"

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    warnings: List[str] = []
    errors: List[str] = []

    # =========================================================================
    # 1. Pre-Run Validation (Before calling aermod.exe or deleting any files)
    # =========================================================================
    is_valid, pre_errors, pre_warnings = validate_aermod_pre_run(
        sources_data=sources_geojson_dict,
        sfc_path=sfc_path,
        pfl_path=pfl_path,
        pollutant=str(pollutant),
        avg_time=avg_time,
    )
    warnings.extend(pre_warnings)
    if not is_valid:
        errors.extend(pre_errors)
        return {
            "ok": False,
            "pre_run_validation_failed": True,
            "out_file": str(out_dir / "aermod.out"),
            "csv_path": str(out_dir / "results.csv"),
            "contours_path": str(out_dir / "contours.geojson"),
            "group_results": {},
            "inp_path": str(out_dir / "aermod.inp"),
            "warnings": warnings,
            "errors": errors,
        }

    # Clean only exact plugin-generated output files (NEVER delete user files like baseline CSVs/GeoJSONs)
    exact_targets = [
        out_dir / "aermod.inp",
        out_dir / "aermod.out",
        out_dir / "aermod.err",
        out_dir / "aermod.plt",
        out_dir / "aermod_ALL.plt",
        out_dir / "results.csv",
        out_dir / "contours.geojson",
    ]
    _, _, group_mapping_clean = _normalize_sources(sources_geojson_dict, pollutant=str(pollutant))
    for grp in group_mapping_clean.keys():
        clean_grp = re.sub(r"[^A-Z0-9_]", "", str(grp).strip().upper())[:8]
        if clean_grp and clean_grp != "ALL":
            exact_targets.extend([
                out_dir / f"aermod_{clean_grp}.plt",
                out_dir / f"results_{clean_grp}.csv",
                out_dir / f"contours_{clean_grp}.geojson",
            ])
    for target_f in exact_targets:
        if target_f.is_file():
            try:
                target_f.unlink()
            except Exception:
                pass

    sfc_file = Path(sfc_path).resolve()
    pfl_file = Path(pfl_path).resolve()

    dest_sfc = out_dir / sfc_file.name
    dest_pfl = out_dir / pfl_file.name
    if sfc_file != dest_sfc:
        shutil.copy2(sfc_file, dest_sfc)
    if pfl_file != dest_pfl:
        shutil.copy2(pfl_file, dest_pfl)

    # DEM & Terrain handling:
    # If a DEM is given but AERMAP preprocessor has not been executed,
    # run cleanly in FLAT terrain mode to prevent AERMOD running with 0-height ELEVATED.
    terrain_type = "FLAT"
    regulatory_default = False
    bin_directory = Path(bin_dir).resolve() if bin_dir else Path(".")

    aermap_bin = None
    for cand in [bin_directory / "aermap.exe", bin_directory / "aermap"]:
        if cand.is_file():
            aermap_bin = cand
            break

    if dem_path:
        dem_file = Path(dem_path).resolve()
        if not dem_file.is_file():
            warnings.append(f"DEM file '{dem_path}' does not exist; executing in FLAT terrain mode.")
        elif aermap_bin is None:
            warnings.append(f"DEM specified but aermap.exe not found in '{bin_directory}'; executing in FLAT terrain mode.")
        else:
            warnings.append(
                f"DEM '{dem_file.name}' provided with aermap.exe. AERMAP terrain preprocessing is not yet integrated into the automated runner; "
                f"executing model in FLAT terrain screening mode (receptors at 0 m elevation)."
            )
            terrain_type = "FLAT"
            regulatory_default = False
    else:
        warnings.append("No DEM provided; executing in FLAT terrain screening mode.")

    # Detect start year using full resolved path of dest_sfc
    detected_year = _detect_sfc_start_year(str(dest_sfc))

    # Generate aermod.inp
    inp_path = out_dir / "aermod.inp"
    try:
        inp_content = generate_aermod_inp(
            sources_data=sources_geojson_dict,
            sfc_filename=dest_sfc.name,
            pfl_filename=dest_pfl.name,
            pollutant=str(pollutant),
            avg_time=avg_time,
            grid_spacing=grid_spacing,
            grid_radius=grid_radius,
            terrain_type=terrain_type,
            regulatory_default=regulatory_default,
            start_year=detected_year,
        )
        inp_path.write_text(inp_content, encoding="utf-8")
    except Exception as exc:
        errors.append(f"Failed to generate aermod.inp: {exc}")
        return {
            "ok": False,
            "out_file": str(out_dir / "aermod.out"),
            "csv_path": str(out_dir / "results.csv"),
            "contours_path": str(out_dir / "contours.geojson"),
            "group_results": {},
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Locate aermod.exe
    aermod_bin = None
    for cand in [bin_directory / "aermod.exe", bin_directory / "aermod"]:
        if cand.is_file():
            aermod_bin = cand
            break
    if not aermod_bin:
        sys_which = shutil.which("aermod.exe") or shutil.which("aermod")
        if sys_which:
            aermod_bin = Path(sys_which)

    out_file = out_dir / "aermod.out"
    csv_file = out_dir / "results.csv"
    geojson_file = out_dir / "contours.geojson"

    if aermod_bin is None:
        errors.append(
            f"Official US EPA 'aermod.exe' executable not found in '{bin_directory}'. "
            f"Please download the EPA binary and place it in the bin/ directory."
        )
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "group_results": {},
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Execute aermod.exe and verify exit code with cancel support.
    # Redirect stdout/stderr to DEVNULL because an unread PIPE fills up
    # (as small as ~4 KB on Windows / ~64 KB on Linux) and stalls long runs.
    proc = None
    start_time = time.time()
    try:
        proc = subprocess.Popen(
            [str(aermod_bin)],
            cwd=str(out_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if process_holder is not None:
            if isinstance(process_holder, list):
                if process_holder:
                    process_holder[0] = proc
                else:
                    process_holder.append(proc)
            elif hasattr(process_holder, "process"):
                process_holder.process = proc

        # Polling loop checking cancel_event and timeout
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                errors.append("AERMOD execution was cancelled by user.")
                return {
                    "ok": False,
                    "cancelled": True,
                    "out_file": str(out_file),
                    "csv_path": str(csv_file),
                    "contours_path": str(geojson_file),
                    "group_results": {},
                    "inp_path": str(inp_path),
                    "warnings": warnings,
                    "errors": errors,
                }
            if timeout_seconds and (time.time() - start_time) > timeout_seconds:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                errors.append(f"AERMOD execution timed out after {timeout_seconds} seconds.")
                return {
                    "ok": False,
                    "out_file": str(out_file),
                    "csv_path": str(csv_file),
                    "contours_path": str(geojson_file),
                    "group_results": {},
                    "inp_path": str(inp_path),
                    "warnings": warnings,
                    "errors": errors,
                }
            time.sleep(0.05)

        proc.wait()
        if proc.returncode != 0:
            errors.append(f"AERMOD binary exited with non-zero exit code: {proc.returncode}")
    except Exception as exc:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        errors.append(f"Subprocess invocation of aermod failed: {exc}")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "group_results": {},
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }
    finally:
        if process_holder is not None:
            if isinstance(process_holder, list) and process_holder:
                process_holder[0] = None
            elif hasattr(process_holder, "process"):
                process_holder.process = None

    # Extract ONLY FATAL and WARNING lines from aermod.out / aermod.err
    has_fatal, fatal_msgs, model_warnings = extract_readable_aermod_errors(out_dir)
    warnings.extend(model_warnings)
    if has_fatal or (proc is not None and proc.returncode != 0):
        errors.extend(fatal_msgs)
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "group_results": {},
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Parse .PLT outputs (including per-group plotfiles)
    _, _, group_mapping = _normalize_sources(sources_geojson_dict, pollutant=str(pollutant))
    crs_name = _extract_crs_name(sources_geojson_dict)
    group_results: Dict[str, Dict[str, str]] = {}

    # 1. Parse ALL group plotfile
    plt_all = out_dir / "aermod_ALL.plt"
    if not plt_all.is_file():
        plt_fallback = out_dir / "aermod.plt"
        if plt_fallback.is_file():
            plt_all = plt_fallback

    if not plt_all.is_file():
        errors.append("aermod.exe finished but did not generate expected 'aermod_ALL.plt' output file.")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "group_results": {},
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    parse_plotfile_to_csv_and_geojson(
        plt_path=plt_all,
        csv_out_path=csv_file,
        geojson_out_path=geojson_file,
        crs_name=crs_name,
        group_name="ALL",
    )
    group_results["ALL"] = {
        "csv_path": str(csv_file),
        "contours_path": str(geojson_file),
    }

    # 2. Parse Per-Group Plotfiles
    for grp in group_mapping.keys():
        if grp == "ALL":
            continue
        clean_grp = re.sub(r"[^A-Z0-9_]", "", str(grp).strip().upper())[:8]
        plt_grp = out_dir / f"aermod_{clean_grp}.plt"
        if plt_grp.is_file():
            grp_csv = out_dir / f"results_{clean_grp}.csv"
            grp_geojson = out_dir / f"contours_{clean_grp}.geojson"
            try:
                parse_plotfile_to_csv_and_geojson(
                    plt_path=plt_grp,
                    csv_out_path=grp_csv,
                    geojson_out_path=grp_geojson,
                    crs_name=crs_name,
                    group_name=clean_grp,
                )
                group_results[clean_grp] = {
                    "csv_path": str(grp_csv),
                    "contours_path": str(grp_geojson),
                }
            except Exception as exc:
                warnings.append(f"Could not parse plotfile for group '{clean_grp}': {exc}")

    return {
        "ok": True,
        "out_file": str(out_file),
        "csv_path": str(csv_file),
        "contours_path": str(geojson_file),
        "group_results": group_results,
        "inp_path": str(inp_path),
        "warnings": warnings,
        "errors": errors,
    }


def run_multi_pollutant_pipeline(
    sources_geojson_dict: Any,
    sfc_path: Union[str, Path],
    pfl_path: Union[str, Path],
    dem_path: Optional[Union[str, Path]],
    output_dir: Union[str, Path],
    bin_dir: Union[str, Path],
    pollutants: Sequence[str] = ("PM10", "PM2.5", "SO2", "NOx"),
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
    timeout_seconds: Optional[int] = 3600,
    cancel_event: Optional[Any] = None,
    process_holder: Optional[Any] = None,
) -> Dict[str, Any]:
    """Execute multi-pollutant (Multi-Chem) simulation runs in batch.

    Executes a separate run in output_dir / <POLLUTANT> for each pollutant,
    evaluating each chemical's specific emission rates (emis_pm10, emis_pm25, etc.).

    Returns:
        Consolidated batch dictionary:
        {
            "ok": bool,
            "pollutants": List[str],
            "runs": Dict[str, Dict[str, Any]],
            "warnings": List[str],
            "errors": List[str],
        }
    """
    base_out = Path(output_dir).resolve()
    base_out.mkdir(parents=True, exist_ok=True)

    runs: Dict[str, Dict[str, Any]] = {}
    all_warnings: List[str] = []
    all_errors: List[str] = []

    clean_pollutants = [p.strip().upper() for p in pollutants if p.strip()]
    if not clean_pollutants:
        clean_pollutants = ["PM10"]

    for pol in clean_pollutants:
        if cancel_event is not None and cancel_event.is_set():
            all_errors.append("Multi-pollutant execution was cancelled by user.")
            break

        pol_out_dir = base_out / pol
        pol_out_dir.mkdir(parents=True, exist_ok=True)

        res = run_aermod_pipeline(
            sources_geojson_dict=sources_geojson_dict,
            sfc_path=sfc_path,
            pfl_path=pfl_path,
            dem_path=dem_path,
            output_dir=pol_out_dir,
            bin_dir=bin_dir,
            pollutant=pol,
            avg_time=avg_time,
            grid_spacing=grid_spacing,
            grid_radius=grid_radius,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            process_holder=process_holder,
        )
        runs[pol] = res
        for w in res.get("warnings", []):
            all_warnings.append(f"[{pol}] {w}")
        for e in res.get("errors", []):
            all_errors.append(f"[{pol}] {e}")
        if res.get("cancelled", False):
            break

    overall_ok = len(runs) > 0 and all(r.get("ok", False) for r in runs.values())

    return {
        "ok": overall_ok,
        "pollutants": clean_pollutants,
        "runs": runs,
        "warnings": all_warnings,
        "errors": all_errors,
    }
