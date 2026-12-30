"""Thin pure-Python wrapper over pyaermod for AERMOD execution and output export.

Delegates all binary execution, progress/cancellation, exit-code-0 fatal
detection, message parsing, surface period detection, and plotfile reading
to pyaermod 2.3.0. Custom logic retained here is limited to:
- Fixed-schema source normalization and total g/s -> g/(s*m^2) conversion
  for LINE, AREAPOLY, and OPENPIT sources
- Splitting bent roads into segments with unique <= 12-char IDs
- Duplicate source ID and CRS checks
- Matplotlib cs.allsegs contour polygon GeoJSON export

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

import copy
from datetime import datetime
import json
import math
from pathlib import Path
import re
import shutil
import threading
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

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
    DiscreteReceptor,
    GasDepositionParams,
    LineSource,
    MeteorologyPathway,
    OpenPitSource,
    OutputPathway,
    ParticleDepositionParams,
    PointSource,
    ReceptorPathway,
    SourceGroupDefinition,
    SourcePathway,
    Validator,
    VolumeSource,
)
from pyaermod.aermet import read_surface_period
from pyaermod.aermod_outputs import read_plotfile
from pyaermod.runner import (
    AERMODRun,
    AERMODRunner,
    AERMODRunResult,
    parse_aermod_messages,
    stop_active_runs,
)

from .schema import (
    get_effective_emission_rate,
    get_pollutant_field_name,
    has_any_pollutant_specific_rate,
    is_blank_or_null,
    validate_attributes,
)
from .terrain_prep import (
    apply_base_elev_choices,
    check_non_rectangular_openpits,
    collect_user_base_elevs,
    extract_utm_zone_and_datum,
    find_aermap_executable,
    fit_rotated_openpit,
    normalize_openpit_angle,
    openpit_corners_from_params,
    run_aermap_for_project,
)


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


def _sample_polyline_points(pts: Sequence[Tuple[float, float]], spacing: float) -> List[Tuple[float, float]]:
    """Place evenly spaced volume source centers along a polyline at midpoint intervals."""
    if len(pts) < 2 or spacing <= 0:
        return []
    seg_lengths = [math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
    total_len = sum(seg_lengths)
    if total_len <= 0:
        return []
    n_vols = max(1, int(math.ceil(total_len / spacing)))
    step = total_len / n_vols
    centers: List[Tuple[float, float]] = []
    seg_idx = 0
    seg_start_dist = 0.0
    for k in range(n_vols):
        target_d = (k + 0.5) * step
        while seg_idx < len(seg_lengths) - 1 and seg_start_dist + seg_lengths[seg_idx] < target_d:
            seg_start_dist += seg_lengths[seg_idx]
            seg_idx += 1
        slen = seg_lengths[seg_idx]
        t = 0.0 if slen <= 0 else max(0.0, min(1.0, (target_d - seg_start_dist) / slen))
        x = pts[seg_idx][0] + t * (pts[seg_idx + 1][0] - pts[seg_idx][0])
        y = pts[seg_idx][1] + t * (pts[seg_idx + 1][1] - pts[seg_idx][1])
        centers.append((x, y))
    return centers


def _normalize_discrete_receptors(
    sources_data: Any,
    discrete_receptors: Optional[Sequence[Any]] = None,
) -> Tuple[List[DiscreteReceptor], List[str]]:
    """Parse and validate optional discrete receptor points (DISCCART).

    Accepts ``DiscreteReceptor`` instances or dicts with ``x``, ``y``, and optional
    ``z_elev``, ``z_hill``, ``z_flag``, ``label`` / ``receptor_id``. Never invents (0, 0).
    """
    raw_items: List[Any] = []
    if discrete_receptors is not None:
        raw_items.extend(discrete_receptors)
    elif isinstance(sources_data, dict):
        if sources_data.get("type") == "FeatureCollection":
            for feat in sources_data.get("features", []):
                props = feat.get("properties", {}) or {}
                stype = str(props.get("source_type", props.get("feature_type", ""))).strip().upper()
                if stype == "RECEPTOR":
                    geom = feat.get("geometry", {}) or {}
                    coords = geom.get("coordinates", [])
                    if geom.get("type") == "Point" and len(coords) >= 2:
                        item = dict(props)
                        item["x"] = coords[0]
                        item["y"] = coords[1]
                        raw_items.append(item)
        else:
            recs = sources_data.get("RECEPTOR", [])
            if isinstance(recs, list):
                raw_items.extend(recs)

    parsed: List[DiscreteReceptor] = []
    errors: List[str] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, DiscreteReceptor):
            if not (math.isfinite(item.x_coord) and math.isfinite(item.y_coord)):
                errors.append(f"Discrete receptor #{idx + 1} has non-finite coordinates.")
                continue
            parsed.append(item)
            continue
        if not isinstance(item, dict):
            errors.append(f"Discrete receptor #{idx + 1} must be a dict or DiscreteReceptor.")
            continue
        rid = str(item.get("receptor_id", item.get("source_id", item.get("label", f"R{idx + 1}"))) or f"R{idx + 1}").strip()
        raw_x = item.get("x", item.get("easting"))
        raw_y = item.get("y", item.get("northing"))
        if is_blank_or_null(raw_x) or is_blank_or_null(raw_y):
            errors.append(f"Discrete receptor '{rid}': missing x/y coordinate.")
            continue
        try:
            rx = float(raw_x)
            ry = float(raw_y)
            if not (math.isfinite(rx) and math.isfinite(ry)):
                raise ValueError("non-finite coordinate")
        except (ValueError, TypeError):
            errors.append(f"Discrete receptor '{rid}': invalid numeric coordinate (x={raw_x!r}, y={raw_y!r}).")
            continue
        try:
            attrs = validate_attributes("RECEPTOR", item, prefix_id=rid)
            z_elev = float(attrs["z_elev"]) if attrs.get("z_elev") is not None else 0.0
            z_hill = float(attrs["z_hill"]) if attrs.get("z_hill") is not None else 0.0
            z_flag = float(attrs["z_flag"]) if attrs.get("z_flag") is not None else 0.0
            label = str(attrs.get("label") or attrs.get("receptor_id") or rid).strip()
        except ValueError as exc:
            errors.append(f"Discrete receptor '{rid}': {exc}")
            continue
        if not (math.isfinite(z_elev) and math.isfinite(z_hill) and math.isfinite(z_flag)):
            errors.append(f"Discrete receptor '{rid}': elevation/hill/flagpole heights must be finite numbers.")
            continue
        if z_flag < 0.0:
            errors.append(f"Discrete receptor '{rid}': flagpole height z_flag cannot be negative ({z_flag} m).")
            continue
        parsed.append(
            DiscreteReceptor(
                x_coord=rx,
                y_coord=ry,
                z_elev=z_elev,
                z_hill=z_hill,
                z_flag=z_flag,
                label=label,
            )
        )
    return parsed, errors


def _parse_float_list(raw: Any, field_label: str) -> List[float]:
    if raw is None:
        raise ValueError(f"Missing required deposition parameter '{field_label}'.")
    if isinstance(raw, str):
        parts = [p.strip() for p in re.split(r"[,;\s]+", raw.strip()) if p.strip()]
        if not parts:
            raise ValueError(f"Deposition parameter '{field_label}' is blank.")
        vals = [float(p) for p in parts]
    elif isinstance(raw, (list, tuple)):
        if not raw:
            raise ValueError(f"Deposition parameter '{field_label}' is empty.")
        vals = [float(v) for v in raw]
    else:
        raise ValueError(f"Deposition parameter '{field_label}' must be a list of numbers or comma-separated string.")
    for v in vals:
        if not math.isfinite(v):
            raise ValueError(f"Deposition parameter '{field_label}' contains non-finite value {v!r}.")
    return vals


def parse_deposition_config(
    deposition_config: Optional[Dict[str, Any]],
    pollutant: str = "PM10",
) -> Tuple[Dict[str, bool], Optional[ParticleDepositionParams], Optional[GasDepositionParams], List[str], List[str]]:
    """Validate optional deposition settings without inventing scientific defaults.

    Returns ``(flags, particle_params, gas_params, errors, warnings)``.
    """
    flags = {
        "calculate_deposition": False,
        "calculate_dry_deposition": False,
        "calculate_wet_deposition": False,
        "alpha": False,
    }
    errors: List[str] = []
    warnings: List[str] = []
    if not deposition_config:
        return flags, None, None, errors, warnings

    raw_outputs = deposition_config.get("deposition_outputs")
    if raw_outputs is not None:
        out_set = {str(o).strip().upper() for o in raw_outputs if str(o).strip()}
        unknown = out_set - {"DEPOS", "DDEP", "WDEP"}
        if unknown:
            errors.append(f"Unknown deposition output option(s): {sorted(unknown)}. Allowed: DEPOS, DDEP, WDEP.")
        flags["calculate_deposition"] = "DEPOS" in out_set
        flags["calculate_dry_deposition"] = "DDEP" in out_set
        flags["calculate_wet_deposition"] = "WDEP" in out_set
    else:
        flags["calculate_deposition"] = bool(deposition_config.get("calculate_deposition", False))
        flags["calculate_dry_deposition"] = bool(deposition_config.get("calculate_dry_deposition", False))
        flags["calculate_wet_deposition"] = bool(deposition_config.get("calculate_wet_deposition", False))

    mode = str(deposition_config.get("mode", "NONE") or "NONE").strip().upper()
    any_out = any((flags["calculate_deposition"], flags["calculate_dry_deposition"], flags["calculate_wet_deposition"]))

    if mode == "NONE":
        if any_out:
            errors.append(
                "Deposition output (DEPOS/DDEP/WDEP) is enabled, but deposition mode is 'NONE'. "
                "Select 'PARTICLE' or 'GAS' and enter all required deposition parameters."
            )
        return flags, None, None, errors, warnings

    if not any_out:
        errors.append(
            f"Deposition mode '{mode}' is selected, but no deposition output flag (DEPOS, DDEP, or WDEP) is checked."
        )
        return flags, None, None, errors, warnings

    if mode == "PARTICLE":
        try:
            diams = _parse_float_list(deposition_config.get("diameters"), "diameters (PARTDIAM)")
            fracs = _parse_float_list(deposition_config.get("mass_fractions"), "mass_fractions (MASSFRAX)")
            dens = _parse_float_list(deposition_config.get("densities"), "densities (PARTDENS)")
        except ValueError as exc:
            errors.append(str(exc))
            return flags, None, None, errors, warnings

        if not (len(diams) == len(fracs) == len(dens)):
            errors.append(
                f"Particle deposition arrays must have the same length "
                f"(got diameters={len(diams)}, mass_fractions={len(fracs)}, densities={len(dens)}; AERMOD E240)."
            )
            return flags, None, None, errors, warnings

        conv_raw = deposition_config.get("diameter_convention")
        conv = str(conv_raw).strip().lower() if conv_raw not in (None, "") else None
        if conv not in (None, "stokes", "aerodynamic"):
            errors.append(
                f"Invalid diameter_convention {conv_raw!r}; expected 'stokes', 'aerodynamic', or blank."
            )
            return flags, None, None, errors, warnings

        p_params = ParticleDepositionParams(
            diameters=diams,
            mass_fractions=fracs,
            densities=dens,
            diameter_convention=conv,
        )
        if conv == "aerodynamic" and any(r != 1.0 for r in dens):
            warnings.append(
                "Particle diameters are marked 'aerodynamic' with density != 1.0 g/cm³. "
                "AERMOD reads PARTDIAM as Stokes physical diameter (density != 1.0 settles too fast)."
            )
        fsum = sum(fracs)
        if fsum < 0.98 or fsum > 1.02:
            warnings.append(
                f"Particle MASSFRAX values sum to {fsum:.4f}, outside 1.0 ± 2% (AERMOD W330)."
            )
        return flags, p_params, None, errors, warnings

    if mode == "GAS":
        required = (
            ("diffusivity", "Da (cm²/s)"),
            ("diffusivity_water", "Dw (cm²/s)"),
            ("cuticular_resistance", "rcl (s/cm)"),
            ("henry_constant", "Henry (Pa·m³/mol)"),
        )
        parsed_gas: Dict[str, float] = {}
        for key, label in required:
            raw = deposition_config.get(key)
            if is_blank_or_null(raw):
                errors.append(f"Gas deposition (GASDEPOS) requires '{key}' ({label}).")
                continue
            try:
                val = float(raw)
                if not math.isfinite(val):
                    raise ValueError("non-finite")
                parsed_gas[key] = val
            except (ValueError, TypeError):
                errors.append(f"Gas deposition parameter '{key}' ({label}) must be a finite number (got {raw!r}).")
        if errors:
            return flags, None, None, errors, warnings

        pol_clean = clean_pollutant_id(pollutant)
        zero_ok = pol_clean in Validator.GASDEPOS_LOOKUP_POLLUTANTS
        for key, label in required:
            v = parsed_gas[key]
            if v < 0.0 or (v == 0.0 and not zero_ok):
                errors.append(
                    f"Gas deposition '{key}' ({label}) must be > 0 (got {v}; AERMOD E380)"
                    + ("" if zero_ok else "; 0 selects AERMOD built-in lookup only for HG0, HGII, TCDD, BAP, SO2, NO2.")
                )
        if errors:
            return flags, None, None, errors, warnings
        if any(parsed_gas[k] == 0.0 for k, _ in required):
            warnings.append(
                f"One or more GASDEPOS values are 0 for {pol_clean}; AERMOD will use built-in lookup values (W473)."
            )
        flags["alpha"] = True
        warnings.append(
            "Gas deposition (GASDEPOS) requires the non-DFAULT ALPHA option (AERMOD E198). "
            "DFAULT has been disabled and ALPHA enabled."
        )
        return flags, None, GasDepositionParams(**parsed_gas), errors, warnings

    errors.append(f"Unknown deposition mode {mode!r}; expected 'NONE', 'PARTICLE', or 'GAS'.")
    return flags, None, None, errors, warnings


def _build_road_sources(
    sid: str,
    pts: Sequence[Tuple[float, float]],
    attrs: Dict[str, Any],
    grp_field: Any,
    total_rate: Optional[float],
    calc_rate: float,
    register_groups: Callable[[str, Any], None],
    used_source_ids: Set[str],
    append_source: Callable[[Any, str, Dict[str, Any]], None],
    all_x: List[float],
    all_y: List[float],
) -> None:
    """Create either LINE segment(s) or spaced VOLUME source(s) for a road polyline."""
    road_mode = str(attrs.get("road_mode") or "LINE").strip().upper()
    if road_mode not in ("LINE", "VOLUME"):
        register_groups(sid, grp_field)
        used_source_ids.add(sid)
        dummy_x = pts[0][0] if pts else 0.0
        dummy_y = pts[0][1] if pts else 0.0
        src_obj = LineSource(
            source_id=sid, x_start=dummy_x, y_start=dummy_y, x_end=dummy_x, y_end=dummy_y,
            base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
            release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
            initial_lateral_dimension=1.0, initial_vertical_dimension=1.0, emission_rate=0.0,
        )
        src_obj._effective_rate = total_rate
        src_obj._geom_error = f"Invalid road_mode '{road_mode}'. Expected 'LINE' or 'VOLUME'."
        append_source(src_obj, sid, attrs)
        return

    if len(pts) < 2:
        register_groups(sid, grp_field)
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
        append_source(src_obj, sid, attrs)
        return

    for px, py in pts:
        all_x.append(px)
        all_y.append(py)

    base_elev = float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0
    rel_h = float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0
    init_sz = float(attrs.get("init_sz", 1.0)) if attrs.get("init_sz") is not None else 0.0
    init_sy = float(attrs.get("init_sy", 0.0)) if attrs.get("init_sy") is not None else 0.0

    if road_mode == "VOLUME":
        raw_spacing = attrs.get("vol_spacing")
        if raw_spacing is None or float(raw_spacing) <= 0.0:
            register_groups(sid, grp_field)
            used_source_ids.add(sid)
            src_obj = VolumeSource(
                source_id=sid,
                x_coord=pts[0][0],
                y_coord=pts[0][1],
                base_elevation=base_elev,
                release_height=rel_h,
                initial_lateral_dimension=init_sy if init_sy > 0 else 1.0,
                initial_vertical_dimension=init_sz if init_sz > 0 else 1.0,
                emission_rate=0.0,
            )
            src_obj._effective_rate = total_rate
            src_obj._geom_error = (
                "VOLUME road mode requires a positive 'vol_spacing' (m). "
                "Specify center-to-center volume spacing explicitly."
            )
            append_source(src_obj, sid, attrs)
            return

        centers = _sample_polyline_points(pts, float(raw_spacing))
        n_vols = len(centers)
        vol_rate = calc_rate / n_vols  # VolumeSource takes g/s directly; sum equals total_rate
        vol_eff_rate = (total_rate / n_vols) if total_rate is not None else None
        for idx_v, (cx, cy) in enumerate(centers, start=1):
            vol_id = _generate_segment_id(sid, idx_v, used_source_ids)
            register_groups(vol_id, grp_field)
            all_x.append(cx)
            all_y.append(cy)
            src_obj = VolumeSource(
                source_id=vol_id,
                x_coord=cx,
                y_coord=cy,
                base_elevation=base_elev,
                release_height=rel_h,
                initial_lateral_dimension=init_sy,
                initial_vertical_dimension=init_sz,
                emission_rate=vol_rate,
            )
            src_obj._effective_rate = vol_eff_rate
            src_obj._raw_init_sy = attrs.get("init_sy")
            src_obj._raw_init_sz = attrs.get("init_sz")
            append_source(src_obj, sid, attrs)
        return

    # Default LINE mode: divide emissions proportionally by segment length
    seg_lengths = [math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) for i in range(len(pts) - 1)]
    total_length = max(1.0, sum(seg_lengths))
    width = max(0.1, float(attrs.get("width_m", 10.0)))
    line_area = max(1.0, total_length * width)
    line_rate = calc_rate / line_area  # g/(s·m²)

    if len(pts) == 2:
        register_groups(sid, grp_field)
        used_source_ids.add(sid)
        src_obj = LineSource(
            source_id=sid,
            x_start=pts[0][0],
            y_start=pts[0][1],
            x_end=pts[1][0],
            y_end=pts[1][1],
            base_elevation=base_elev,
            release_height=rel_h,
            initial_lateral_dimension=width,
            initial_vertical_dimension=init_sz,
            emission_rate=line_rate,
        )
        src_obj._effective_rate = total_rate
        append_source(src_obj, sid, attrs)
    else:
        for i in range(len(pts) - 1):
            seg_id = _generate_segment_id(sid, i + 1, used_source_ids)
            register_groups(seg_id, grp_field)
            seg_len = seg_lengths[i]
            seg_eff_rate = total_rate * (seg_len / total_length) if total_rate is not None else None
            src_obj = LineSource(
                source_id=seg_id,
                x_start=pts[i][0],
                y_start=pts[i][1],
                x_end=pts[i + 1][0],
                y_end=pts[i + 1][1],
                base_elevation=base_elev,
                release_height=rel_h,
                initial_lateral_dimension=width,
                initial_vertical_dimension=init_sz,
                emission_rate=line_rate,
            )
            src_obj._effective_rate = seg_eff_rate
            append_source(src_obj, sid, attrs)


def _build_openpit_source(
    sid: str,
    attrs: Dict[str, Any],
    total_rate: Optional[float],
    calc_rate: float,
    poly_pts: Optional[Sequence[Tuple[float, float]]],
    center_xy: Optional[Tuple[float, float]],
    sw_xy: Optional[Tuple[float, float]],
    x_dim_in: Optional[float],
    y_dim_in: Optional[float],
    all_x: List[float],
    all_y: List[float],
) -> OpenPitSource:
    """Build an OpenPitSource, fitting a rotated rectangle from polygon vertices when provided."""
    explicit_angle = attrs.get("angle")
    angle_deg = 0.0
    if poly_pts and len(poly_pts) >= 3:
        fit = fit_rotated_openpit(poly_pts)
        x_sw = float(fit["x_sw"])
        y_sw = float(fit["y_sw"])
        x_dim = max(10.0, float(fit["x_dimension"]))
        y_dim = max(10.0, float(fit["y_dimension"]))
        angle_deg = float(fit["angle"])
    elif sw_xy is not None:
        x_sw, y_sw = float(sw_xy[0]), float(sw_xy[1])
        x_dim = max(10.0, float(x_dim_in if x_dim_in is not None else 100.0))
        y_dim = max(10.0, float(y_dim_in if y_dim_in is not None else 100.0))
        angle_deg = normalize_openpit_angle(float(explicit_angle)) if explicit_angle is not None else 0.0
    else:
        cx, cy = center_xy if center_xy is not None else (0.0, 0.0)
        x_dim = max(10.0, float(x_dim_in if x_dim_in is not None else 100.0))
        y_dim = max(10.0, float(y_dim_in if y_dim_in is not None else 100.0))
        angle_deg = normalize_openpit_angle(float(explicit_angle)) if explicit_angle is not None else 0.0
        rad = math.radians(angle_deg)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        # Convert center to SW corner in AERMOD's rotated frame
        x_sw = cx - (x_dim / 2.0) * cos_a - (y_dim / 2.0) * sin_a
        y_sw = cy + (x_dim / 2.0) * sin_a - (y_dim / 2.0) * cos_a

    corners = openpit_corners_from_params(x_sw, y_sw, x_dim, y_dim, angle_deg)
    for px, py in corners:
        all_x.append(px)
        all_y.append(py)

    pit_area = max(1.0, x_dim * y_dim)
    pit_rate = calc_rate / pit_area  # g/(s·m²)
    depth = max(0.1, float(attrs.get("pit_depth", 10.0)))
    vol = x_dim * y_dim * depth

    src_obj = OpenPitSource(
        source_id=sid,
        x_coord=x_sw,
        y_coord=y_sw,
        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
        emission_rate=pit_rate,
        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
        x_dimension=x_dim,
        y_dimension=y_dim,
        pit_volume=vol,
        angle=angle_deg,
    )
    src_obj._effective_rate = total_rate
    return src_obj


def _normalize_sources(
    sources_data: Any,
    pollutant: str = "PM10",
) -> Tuple[List[Any], Tuple[float, float, float, float], Dict[str, List[str]]]:
    """Convert input sources dictionary or GeoJSON FeatureCollection to pyaermod sources.

    Converts total mass emission rates (g/s) to area-normalized rates (g/(s·m²))
    for LINE, AREAPOLY, and OPENPIT sources. Fits rotated rectangles for OPENPIT
    polygons and supports ``road_mode='VOLUME'`` for LINE sources.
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

    def _append_source(src_obj: Any, parent_sid: str, attrs: Dict[str, Any]):
        src_obj._parent_source_id = str(parent_sid).strip()
        pol_field = get_pollutant_field_name(pollutant)
        pol_blank = (pol_field is not None) and is_blank_or_null(attrs.get(pol_field))
        any_specific = has_any_pollutant_specific_rate(attrs)
        gen_present = not is_blank_or_null(attrs.get("emis_rate"))
        src_obj._missing_pollutant_field = pol_field if (pol_blank and any_specific) else None
        src_obj._used_general_rate_fallback = bool(pol_blank and not any_specific and gen_present and pol_field is not None)
        pyaermod_sources.append(src_obj)

    # Case 1: Standard GeoJSON FeatureCollection
    if isinstance(sources_data, dict) and sources_data.get("type") == "FeatureCollection":
        features = sources_data.get("features", [])
        for idx, feat in enumerate(features):
            geom = feat.get("geometry", {})
            gtype = geom.get("type", "")
            coords = geom.get("coordinates", [])
            props = feat.get("properties", {})

            stype = str(props.get("source_type", "")).upper()
            if stype == "RECEPTOR":
                continue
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
                _append_source(src_obj, sid, attrs)

            elif stype == "LINE" and coords:
                raw_pts = [(float(p[0]), float(p[1])) for p in (coords if gtype == "LineString" else coords[0])]
                pts = _filter_duplicate_vertices(raw_pts)
                _build_road_sources(
                    sid=sid, pts=pts, attrs=attrs,
                    grp_field=attrs.get("src_group", props.get("src_group", "ALL")),
                    total_rate=total_rate, calc_rate=calc_rate,
                    register_groups=_register_groups, used_source_ids=used_source_ids,
                    append_source=_append_source, all_x=all_x, all_y=all_y,
                )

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
                area_rate = calc_rate / area_norm

                src_obj = AreaPolySource(
                    source_id=sid,
                    vertices=verts,
                    base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                    release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                    initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                    emission_rate=area_rate,
                )
                src_obj._effective_rate = total_rate
                _append_source(src_obj, sid, attrs)

            elif stype == "OPENPIT":
                _register_groups(sid, attrs.get("src_group", props.get("src_group", "ALL")))
                used_source_ids.add(sid)
                poly_pts = [(float(pt[0]), float(pt[1])) for pt in coords[0]] if (gtype == "Polygon" and coords) else None
                center_xy = (float(coords[0]), float(coords[1])) if (poly_pts is None and coords) else None
                src_obj = _build_openpit_source(
                    sid=sid, attrs=attrs, total_rate=total_rate, calc_rate=calc_rate,
                    poly_pts=poly_pts, center_xy=center_xy, sw_xy=None,
                    x_dim_in=props.get("x_dimension", props.get("x_dim")),
                    y_dim_in=props.get("y_dimension", props.get("y_dim")),
                    all_x=all_x, all_y=all_y,
                )
                _append_source(src_obj, sid, attrs)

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
                    _append_source(src_obj, sid, attrs)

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
                    _build_road_sources(
                        sid=sid, pts=pts, attrs=attrs,
                        grp_field=attrs.get("src_group", item.get("src_group", "ALL")),
                        total_rate=total_rate, calc_rate=calc_rate,
                        register_groups=_register_groups, used_source_ids=used_source_ids,
                        append_source=_append_source, all_x=all_x, all_y=all_y,
                    )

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
                    area_rate = calc_rate / area_norm

                    src_obj = AreaPolySource(
                        source_id=sid,
                        vertices=verts,
                        base_elevation=float(attrs["base_elev"]) if attrs.get("base_elev") is not None else 0.0,
                        release_height=float(attrs["release_h"]) if attrs.get("release_h") is not None else 0.0,
                        initial_vertical_dimension=float(attrs.get("init_sz", 1.0)),
                        emission_rate=area_rate,
                    )
                    src_obj._effective_rate = total_rate
                    _append_source(src_obj, sid, attrs)

                elif stype == "OPENPIT":
                    _register_groups(sid, attrs.get("src_group", item.get("src_group", "ALL")))
                    used_source_ids.add(sid)
                    poly_pts_raw = item.get("vertices") or item.get("polygon") or item.get("coordinates")
                    poly_pts = [(float(p[0]), float(p[1])) for p in poly_pts_raw] if poly_pts_raw else None
                    sw_xy = (float(item["x_sw"]), float(item["y_sw"])) if (poly_pts is None and "x_sw" in item and "y_sw" in item) else None
                    center_xy = (
                        float(item.get("x", item.get("easting", 0.0))),
                        float(item.get("y", item.get("northing", 0.0))),
                    ) if (poly_pts is None and sw_xy is None) else None
                    src_obj = _build_openpit_source(
                        sid=sid, attrs=attrs, total_rate=total_rate, calc_rate=calc_rate,
                        poly_pts=poly_pts, center_xy=center_xy, sw_xy=sw_xy,
                        x_dim_in=item.get("x_dimension", item.get("x_dim")),
                        y_dim_in=item.get("y_dimension", item.get("y_dim")),
                        all_x=all_x, all_y=all_y,
                    )
                    _append_source(src_obj, sid, attrs)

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
            if stype == "RECEPTOR":
                continue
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
    discrete_receptors: Optional[Sequence[Any]] = None,
    deposition_config: Optional[Dict[str, Any]] = None,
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
    - VOLUME road parameters (vol_spacing, init_sy, init_sz)
    - Discrete receptor coordinates and flagpole heights
    - Optional particle/gas deposition configuration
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

    # 3b. Discrete receptors check
    disc_recs, rec_errs = _normalize_discrete_receptors(sources_data, discrete_receptors=discrete_receptors)
    errors.extend(rec_errs)

    # 3c. Deposition configuration check
    dep_flags, p_dep, g_dep, dep_errs, dep_warns = parse_deposition_config(deposition_config, pollutant=pollutant)
    errors.extend(dep_errs)
    warnings.extend(dep_warns)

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
        miss_field = getattr(src, "_missing_pollutant_field", None)
        used_fallback = bool(getattr(src, "_used_general_rate_fallback", False))
        if eff_rate is None:
            if miss_field:
                parent_sid = getattr(src, "_parent_source_id", sid)
                errors.append(
                    f"Source '{parent_sid}' (segment '{sid}'): Pollutant-specific column '{miss_field}' is blank for '{pollutant}', "
                    f"while another pollutant-specific rate is populated. Refusing to substitute general 'emis_rate'. "
                    f"Enter '{miss_field}' explicitly (use 0 if zero)."
                )
            else:
                errors.append(f"Source '{sid}': Emission rate is missing/blank for pollutant '{pollutant}'. Please specify an emission rate.")
        elif eff_rate < 0:
            errors.append(f"Source '{sid}': Emission rate cannot be negative ({eff_rate} g/s) for pollutant '{pollutant}'.")
        elif used_fallback:
            pol_col = get_pollutant_field_name(pollutant) or "pollutant-specific rate"
            parent_sid = getattr(src, "_parent_source_id", sid)
            msg = (
                f"Source '{parent_sid}': '{pol_col}' is blank; using general 'emis_rate' ({eff_rate} g/s) for '{pollutant}'. "
                f"Fill '{pol_col}' explicitly for multi-pollutant runs."
            )
            if msg not in warnings:
                warnings.append(msg)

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

        elif isinstance(src, VolumeSource):
            if not geom_err:
                if src.initial_lateral_dimension <= 0:
                    errors.append(f"Volume Source '{sid}': Initial lateral dimension (init_sy) must be > 0 m (got {src.initial_lateral_dimension}).")
                if src.initial_vertical_dimension <= 0:
                    errors.append(f"Volume Source '{sid}': Initial vertical dimension (init_sz) must be > 0 m (got {src.initial_vertical_dimension}).")

        elif isinstance(src, OpenPitSource):
            if src.x_dimension <= 0 or src.y_dimension <= 0:
                errors.append(f"Open Pit Source '{sid}': Pit dimensions must be > 0 m.")
            if src.effective_depth <= 0:
                errors.append(f"Open Pit Source '{sid}': Pit depth must be > 0 m.")
            if abs(src.angle) > 180.0:
                errors.append(f"Open Pit Source '{sid}': Rotation angle ({src.angle} deg) must be between -180 and 180 degrees.")

    # Return immediately if fundamental pre-run errors detected
    if errors:
        return False, errors, warnings

    # 4. pyaermod built-in validator
    try:
        pol_id = clean_pollutant_id(pollutant)
        val_sources = []
        for s in pyaermod_sources:
            s_copy = copy.copy(s)
            if p_dep is not None:
                s_copy.particle_deposition = copy.deepcopy(p_dep)
            if g_dep is not None:
                s_copy.gas_deposition = copy.deepcopy(g_dep)
            val_sources.append(s_copy)
        cp = ControlPathway(
            "Validation Check",
            pollutant_id=pol_id,
            averaging_periods=[str(avg_time)],
            regulatory_default=False,
            calculate_deposition=dep_flags["calculate_deposition"],
            calculate_dry_deposition=dep_flags["calculate_dry_deposition"],
            calculate_wet_deposition=dep_flags["calculate_wet_deposition"],
            alpha=dep_flags["alpha"],
        )
        sp = SourcePathway(sources=val_sources)
        rp = ReceptorPathway(
            cartesian_grids=[CartesianGrid("VGRID", bbox[0], 2, 100, bbox[1], 2, 100)],
            discrete_receptors=disc_recs,
        )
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


def stop_all_runs() -> None:
    """Stop every active background AERMOD run managed by pyaermod."""
    stop_active_runs()


def find_aermod_executable(bin_dir: Union[str, Path]) -> Optional[Path]:
    """Locate aermod.exe or aermod inside the user-selected folder only."""
    bin_directory = Path(bin_dir).resolve() if bin_dir else Path(".")
    for cand in (bin_directory / "aermod.exe", bin_directory / "aermod"):
        if cand.is_file():
            return cand
    return None


def _make_run_subdir(base_dir: Path) -> Path:
    """Create a fresh empty subfolder for a single run (never deletes user files)."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = base_dir / f"run_{stamp}_{uuid.uuid4().hex[:6]}"
    run_dir.mkdir(parents=True, exist_ok=False)
    return run_dir


def _format_aermod_messages(messages: Sequence[Any]) -> List[str]:
    """Format pyaermod AERMODMessage objects as readable single-line strings."""
    formatted: List[str] = []
    for msg in messages:
        pathway = f"{msg.pathway} " if getattr(msg, "pathway", "") else ""
        formatted.append(f"{pathway}{msg}")
    return formatted


def _surface_station_ids(sfc_period: Any) -> Tuple[int, int]:
    """Extract numeric surface/upper-air station IDs from SurfaceFilePeriod."""
    sf_raw = str(getattr(sfc_period, "surface_station", "") or "").strip()
    ua_raw = str(getattr(sfc_period, "upper_air_station", "") or "").strip()
    sf_id = int(sf_raw) if sf_raw.isdigit() else 99999
    ua_id = int(ua_raw) if ua_raw.isdigit() else 99999
    return sf_id, ua_id


def build_aermod_project(
    sources_data: Any,
    sfc_filename: str,
    pfl_filename: str,
    pollutant: str = "PM10",
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
    terrain_type: str = "ELEVATED",
    regulatory_default: bool = True,
    title: str = "AERMOD Dispersion Run",
    start_year: Optional[int] = None,
    sfc_path_for_period: Optional[Union[str, Path]] = None,
    surface_station_id: Optional[int] = None,
    upper_air_station_id: Optional[int] = None,
    discrete_receptors: Optional[Sequence[Any]] = None,
    deposition_config: Optional[Dict[str, Any]] = None,
) -> AERMODProject:
    """Build a 5-pathway AERMODProject shared by AERMAP and AERMOD.

    Defaults to EPA regulatory default options (DFAULT) and ELEVATED terrain.
    When ``start_year`` is omitted, reads the starting year directly from the
    surface file via ``pyaermod.aermet.read_surface_period`` (never guesses).
    Supports optional discrete receptors (``DISCCART``), rotated ``OPENPIT``
    polygons, ``VOLUME`` road mode, and particle/gas deposition.
    """
    pyaermod_sources, bbox, group_mapping = _normalize_sources(sources_data, pollutant=pollutant)
    min_x, min_y, max_x, max_y = bbox

    disc_recs, rec_errs = _normalize_discrete_receptors(sources_data, discrete_receptors=discrete_receptors)
    if rec_errs:
        raise ValueError("; ".join(rec_errs))

    dep_flags, p_dep, g_dep, dep_errs, _ = parse_deposition_config(deposition_config, pollutant=pollutant)
    if dep_errs:
        raise ValueError("; ".join(dep_errs))

    # Attach deposition parameters to each source if configured
    if p_dep is not None or g_dep is not None:
        for src_obj in pyaermod_sources:
            if p_dep is not None:
                src_obj.particle_deposition = copy.deepcopy(p_dep)
            if g_dep is not None:
                src_obj.gas_deposition = copy.deepcopy(g_dep)

    # 1. Control Pathway
    pollutant_clean = clean_pollutant_id(pollutant)
    avg_str = str(avg_time).upper()
    terrain_clean = str(terrain_type).strip().upper()
    if terrain_clean not in ("ELEVATED", "FLAT", "FLATSRCS"):
        raise ValueError(f"Unsupported terrain_type {terrain_type!r}; choose 'ELEVATED' or 'FLAT'.")

    # AERMOD drops FLAT under DFAULT (W206) and requires non-DFAULT ALPHA for GASDEPOS (E198).
    effective_dfault = bool(regulatory_default) and terrain_clean == "ELEVATED" and not dep_flags["alpha"]

    cp = ControlPathway(
        title_one=title,
        pollutant_id=pollutant_clean,
        averaging_periods=[avg_str],
        terrain_type=terrain_clean,
        regulatory_default=effective_dfault,
        calculate_deposition=dep_flags["calculate_deposition"],
        calculate_dry_deposition=dep_flags["calculate_dry_deposition"],
        calculate_wet_deposition=dep_flags["calculate_wet_deposition"],
        alpha=dep_flags["alpha"],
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
    rp = ReceptorPathway(cartesian_grids=[grid], discrete_receptors=disc_recs)

    # 4. Meteorology Pathway (period & station IDs via pyaermod.aermet.read_surface_period)
    sf_id = surface_station_id
    ua_id = upper_air_station_id
    period_source = sfc_path_for_period if sfc_path_for_period is not None else sfc_filename
    if start_year is None or sf_id is None or ua_id is None:
        period_path = Path(period_source)
        if period_path.is_file():
            sfc_period = read_surface_period(period_path)
            if start_year is None:
                start_year = sfc_period.first_year
            det_sf, det_ua = _surface_station_ids(sfc_period)
            if sf_id is None:
                sf_id = det_sf
            if ua_id is None:
                ua_id = det_ua
        elif start_year is None:
            raise FileNotFoundError(
                f"Cannot determine meteorology start year: surface file not found at '{period_source}'. "
                f"Provide a valid AERMET .sfc file or pass start_year explicitly."
            )

    if sf_id is None:
        sf_id = 99999
    if ua_id is None:
        ua_id = 99999

    mp = MeteorologyPathway(
        surface_file=sfc_filename,
        profile_file=pfl_filename,
        surface_station_id=int(sf_id),
        upper_air_station_id=int(ua_id),
        data_start_year=int(start_year),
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

    return AERMODProject(control=cp, sources=sp, receptors=rp, meteorology=mp, output=op)


def generate_aermod_inp(
    sources_data: Any,
    sfc_filename: str,
    pfl_filename: str,
    pollutant: str = "PM10",
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
    terrain_type: str = "ELEVATED",
    regulatory_default: bool = True,
    title: str = "AERMOD Dispersion Run",
    start_year: Optional[int] = None,
    sfc_path_for_period: Optional[Union[str, Path]] = None,
    discrete_receptors: Optional[Sequence[Any]] = None,
    deposition_config: Optional[Dict[str, Any]] = None,
) -> str:
    """Generate a validated 5-pathway AERMOD input (.inp) string with Source Groups."""
    project = build_aermod_project(
        sources_data=sources_data,
        sfc_filename=sfc_filename,
        pfl_filename=pfl_filename,
        pollutant=pollutant,
        avg_time=avg_time,
        grid_spacing=grid_spacing,
        grid_radius=grid_radius,
        terrain_type=terrain_type,
        regulatory_default=regulatory_default,
        title=title,
        start_year=start_year,
        sfc_path_for_period=sfc_path_for_period,
        discrete_receptors=discrete_receptors,
        deposition_config=deposition_config,
    )
    return project.to_aermod_input()


def parse_plotfile_to_csv_and_geojson(
    plt_path: Union[str, Path],
    csv_out_path: Union[str, Path],
    geojson_out_path: Union[str, Path],
    crs_name: str = "EPSG:32644",
    group_name: str = "ALL",
) -> Tuple[Path, Path]:
    """Parse an AERMOD .PLT file via pyaermod.aermod_outputs.read_plotfile into CSV and contour GeoJSON."""
    plt_file = Path(plt_path).resolve()
    csv_file = Path(csv_out_path).resolve()
    geojson_file = Path(geojson_out_path).resolve()

    if not plt_file.is_file():
        raise FileNotFoundError(f"Plot file not found: {plt_file}")

    aux_res = read_plotfile(plt_file)
    if aux_res.n_records == 0:
        raise ValueError(f"No valid receptor concentration records found in '{plt_file}'")

    raw_df = aux_res.to_dataframe()
    conc_col = aux_res.concentration_column
    if conc_col is None or "X" not in raw_df.columns or "Y" not in raw_df.columns:
        raise ValueError(
            f"Plot file '{plt_file}' is missing expected X/Y/concentration columns "
            f"(found: {aux_res.column_names})"
        )

    rank_label = f"{aux_res.header.rank}" if aux_res.header.rank is not None else "1ST"
    df = pd.DataFrame({
        "x": pd.to_numeric(raw_df["X"], errors="coerce"),
        "y": pd.to_numeric(raw_df["Y"], errors="coerce"),
        "max_conc": pd.to_numeric(raw_df[conc_col], errors="coerce"),
        "rank": raw_df["RANK"].astype(str) if "RANK" in raw_df.columns else rank_label,
        "date": raw_df["DATE"].astype(str) if "DATE" in raw_df.columns else "",
        "group": raw_df["GRP"].astype(str) if "GRP" in raw_df.columns else group_name,
    }).dropna(subset=["x", "y", "max_conc"])

    if df.empty:
        raise ValueError(f"No numeric receptor concentration records found in '{plt_file}'")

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


def _base_result(
    run_dir: Path,
    warnings: List[str],
    errors: List[str],
    terrain_type: str,
    regulatory_default: bool,
    non_default_options: List[str],
    **extra: Any,
) -> Dict[str, Any]:
    """Construct a consistent pipeline result dictionary."""
    payload: Dict[str, Any] = {
        "ok": False,
        "run_dir": str(run_dir),
        "out_file": str(run_dir / "aermod.out"),
        "csv_path": str(run_dir / "results.csv"),
        "contours_path": str(run_dir / "contours.geojson"),
        "group_results": {},
        "inp_path": str(run_dir / "aermod.inp"),
        "terrain_type": terrain_type,
        "regulatory_default": regulatory_default,
        "non_default_options": non_default_options,
        "warnings": warnings,
        "errors": errors,
    }
    payload.update(extra)
    return payload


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
    terrain_type: str = "ELEVATED",
    regulatory_default: bool = True,
    timeout_seconds: int = 3600,
    cancel_event: Optional[threading.Event] = None,
    on_run_started: Optional[Callable[[AERMODRun], None]] = None,
    on_progress: Optional[Callable[[Any], None]] = None,
    base_elev_choices: Optional[Union[str, Dict[str, str]]] = None,
    dem_margin_m: float = 0.0,
    nad_grids_dir: Optional[str] = None,
    confirm_openpit_rectangles: bool = True,
    discrete_receptors: Optional[Sequence[Any]] = None,
    deposition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute AERMAP (when ELEVATED) and AERMOD via pyaermod in a fresh empty subfolder.

    Rules enforced:
    - Never falls back silently to FLAT terrain when a DEM is given or ELEVATED
      terrain is requested.
    - Extracts UTM zone and datum strictly from project CRS (stops if not UTM).
    - Builds AERMODProject once and passes that same object to AERMAP.
    - Never deletes existing user files; each run uses a brand-new subfolder.
    - Reads start year and station IDs from .sfc via read_surface_period.
    - Judges success solely from AERMAPRunResult / AERMODRunResult.success.
    - Reads .PLT outputs via pyaermod.aermod_outputs.read_plotfile.
    """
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
                terrain_type=terrain_type,
                regulatory_default=regulatory_default,
                timeout_seconds=timeout_seconds,
                cancel_event=cancel_event,
                on_run_started=on_run_started,
                on_progress=on_progress,
                base_elev_choices=base_elev_choices,
                dem_margin_m=dem_margin_m,
                nad_grids_dir=nad_grids_dir,
                confirm_openpit_rectangles=confirm_openpit_rectangles,
                discrete_receptors=discrete_receptors,
                deposition_config=deposition_config,
            )
        elif len(pollutant) == 1:
            pollutant = pollutant[0]
        else:
            pollutant = "PM10"

    base_out = Path(output_dir).resolve()
    base_out.mkdir(parents=True, exist_ok=True)
    terrain_clean = str(terrain_type).strip().upper()
    non_default_options: List[str] = []
    warnings: List[str] = []
    effective_dfault = bool(regulatory_default)
    dep_flags_preview, _, _, _, _ = parse_deposition_config(deposition_config, pollutant=str(pollutant))
    if terrain_clean in ("FLAT", "FLATSRCS"):
        non_default_options.append(f"Terrain: {terrain_clean} (explicitly selected by user)")
        if effective_dfault:
            effective_dfault = False
            warnings.append(
                f"DFAULT disabled automatically for {terrain_clean} terrain: "
                "AERMOD ignores FLAT under DFAULT (warning W206) and runs in elevated terrain."
            )
            non_default_options.append("DFAULT disabled (required for FLAT terrain)")
    if dep_flags_preview["alpha"]:
        non_default_options.append("ALPHA enabled (required for GASDEPOS)")
        if effective_dfault:
            effective_dfault = False
            non_default_options.append("DFAULT disabled (required for ALPHA / GASDEPOS)")
    if not effective_dfault and not any("DFAULT disabled" in opt for opt in non_default_options):
        non_default_options.append("DFAULT disabled (non-default options)")
    regulatory_default = effective_dfault
    errors: List[str] = []

    if str(pollutant).strip().upper() == "NOX":
        warnings.append(
            "NOx is configured to run with POLLUTID NO2 assuming 100% conversion "
            "(Tier 1 screening; no EPA NO2 conversion method such as ARM2/OLM/PVMRM is selected)."
        )

    # 1. Pre-Run Validation (before creating subfolder or touching files)
    is_valid, pre_errors, pre_warnings = validate_aermod_pre_run(
        sources_data=sources_geojson_dict,
        sfc_path=sfc_path,
        pfl_path=pfl_path,
        pollutant=str(pollutant),
        avg_time=avg_time,
        discrete_receptors=discrete_receptors,
        deposition_config=deposition_config,
    )
    warnings.extend(pre_warnings)
    if not is_valid:
        errors.extend(pre_errors)
        return _base_result(
            base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            pre_run_validation_failed=True,
        )

    # Check non-rectangular OPENPIT polygons
    non_rect_pits = check_non_rectangular_openpits(sources_geojson_dict)
    if non_rect_pits:
        for pit in non_rect_pits:
            warnings.append(
                f"OPENPIT '{pit['source_id']}' is not rectangular (area diff {pit['area_diff_pct']:.2f}%); "
                f"AERMOD will model rotated rectangle SW=({pit['modeled_x_sw']:.1f}, {pit['modeled_y_sw']:.1f}), "
                f"size={pit['modeled_x_dimension']:.1f} x {pit['modeled_y_dimension']:.1f} m, "
                f"angle={pit['modeled_angle']:.2f} deg."
            )
        if not confirm_openpit_rectangles:
            errors.append(
                "One or more OPENPIT polygons are not rectangles. Please confirm the modeled rectangle(s)."
            )
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
                needs_openpit_confirmation=True,
                openpit_confirmations=non_rect_pits,
            )

    # 2. Strict terrain & AERMAP checks (no silent fallback to FLAT)
    aermap_bin: Optional[Path] = None
    crs_name = _extract_crs_name(sources_geojson_dict)
    if terrain_clean == "FLAT":
        if dem_path:
            errors.append(
                "A DEM was supplied while terrain_type='FLAT'. Switch to terrain_type='ELEVATED' "
                "or remove the DEM path to avoid ambiguity."
            )
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            )
        warnings.append("Terrain mode: FLAT (explicitly selected by user; receptor elevations are 0 m).")
    elif terrain_clean == "ELEVATED":
        if not dem_path:
            errors.append(
                "Terrain mode 'ELEVATED' requires a DEM GeoTIFF for AERMAP. "
                "Select a DEM or explicitly choose 'FLAT' terrain."
            )
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            )
        dem_file = Path(dem_path).resolve()
        if not dem_file.is_file():
            errors.append(f"DEM file not found: {dem_path}")
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            )
        # Validate UTM CRS before creating run subfolder
        try:
            extract_utm_zone_and_datum(crs_name)
        except ValueError as exc:
            errors.append(str(exc))
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            )
        aermap_bin = find_aermap_executable(bin_dir)
        if aermap_bin is None:
            errors.append(
                f"US EPA 'aermap.exe' (or 'aermap') not found in selected folder '{Path(bin_dir).resolve()}'. "
                f"Refusing to fall back silently to FLAT terrain."
            )
            return _base_result(
                base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            )
    else:
        errors.append(f"Unsupported terrain_type '{terrain_clean}'; choose 'ELEVATED' or 'FLAT'.")
        return _base_result(
            base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
        )

    # 3. Locate aermod executable strictly in user-selected bin_dir
    aermod_bin = find_aermod_executable(bin_dir)
    if aermod_bin is None:
        errors.append(
            f"US EPA 'aermod.exe' (or 'aermod') not found in selected folder '{Path(bin_dir).resolve()}'. "
            f"Download the current release from EPA SCRAM and place it there."
        )
        return _base_result(
            base_out, warnings, errors, terrain_clean, regulatory_default, non_default_options,
        )

    # 4. Create fresh empty run subfolder (never deletes user files)
    run_dir = _make_run_subdir(base_out)

    # Copy met files into run subfolder so aermod.inp uses short relative names
    sfc_file = Path(sfc_path).resolve()
    pfl_file = Path(pfl_path).resolve()
    dest_sfc = run_dir / sfc_file.name
    dest_pfl = run_dir / pfl_file.name
    shutil.copy2(sfc_file, dest_sfc)
    shutil.copy2(pfl_file, dest_pfl)

    # Helper to persist run_record.json and surface AERMET/AERMOD version mismatch warnings
    def _finalize(payload: Dict[str, Any]) -> Dict[str, Any]:
        from .run_record import (
            check_aermet_aermod_version_mismatch,
            inspect_epa_binaries,
            write_run_record,
        )
        out_p = payload.get("out_file") or (run_dir / "aermod.out")
        aermap_out_p = run_dir / "aermap.out"
        should_probe = (not Path(out_p).is_file()) and (not bool(payload.get("cancelled")))
        bins = inspect_epa_binaries(
            bin_dir,
            probe_aermod=should_probe,
            aermod_out_file=out_p if Path(out_p).is_file() else None,
            aermet_sfc_file=dest_sfc if dest_sfc.is_file() else None,
            aermap_out_file=aermap_out_p if aermap_out_p.is_file() else None,
        )
        mismatch = check_aermet_aermod_version_mismatch(
            bins["aermet"]["version"], bins["aermod"]["version"]
        )
        if mismatch and mismatch not in payload["warnings"]:
            payload["warnings"].append(mismatch)
        rec_inputs: Dict[str, Optional[Union[str, Path]]] = {
            "sfc": sfc_file,
            "pfl": pfl_file,
            "aermod_inp": inp_path if inp_path.is_file() else None,
        }
        if dem_path:
            rec_inputs["dem"] = dem_path
        if (run_dir / "aermap.inp").is_file():
            rec_inputs["aermap_inp"] = run_dir / "aermap.inp"
        rec_path = write_run_record(
            run_dir,
            run_type="AERMOD",
            ok=bool(payload.get("ok")),
            bin_dir=bin_dir,
            crs=crs_name,
            options={
                "pollutant": str(pollutant),
                "avg_time": str(avg_time),
                "terrain_type": terrain_clean,
                "regulatory_default": bool(regulatory_default),
                "non_default_options": list(non_default_options),
                "grid_spacing": float(grid_spacing),
                "grid_radius": float(grid_radius),
                "base_elev_choices": base_elev_choices,
                "dem_margin_m": float(dem_margin_m),
                "deposition_config": deposition_config,
                "discrete_receptor_count": len(_normalize_discrete_receptors(sources_geojson_dict, discrete_receptors)[0]),
            },
            input_files=rec_inputs,
            surface_char_source=None,
            warnings=payload.get("warnings", []),
            errors=payload.get("errors", []),
            aermod_out_file=out_p if Path(out_p).is_file() else None,
            aermet_sfc_file=dest_sfc if dest_sfc.is_file() else None,
            aermap_out_file=aermap_out_p if aermap_out_p.is_file() else None,
            probe_aermod=should_probe,
            precomputed_binaries=bins,
            extra={
                "aermod_result": payload.get("aermod_result"),
                "aermap_result": payload.get("aermap_result"),
                "dem_info": payload.get("dem_info"),
                "group_results": payload.get("group_results"),
            },
        )
        payload["run_record_path"] = str(rec_path)
        payload["epa_binaries"] = bins
        return payload

    # 5. Build AERMODProject ONCE (shared by AERMAP and AERMOD)
    inp_path = run_dir / "aermod.inp"
    try:
        project = build_aermod_project(
            sources_data=sources_geojson_dict,
            sfc_filename=dest_sfc.name,
            pfl_filename=dest_pfl.name,
            pollutant=str(pollutant),
            avg_time=avg_time,
            grid_spacing=grid_spacing,
            grid_radius=grid_radius,
            terrain_type=terrain_clean,
            regulatory_default=regulatory_default,
            sfc_path_for_period=dest_sfc,
            discrete_receptors=discrete_receptors,
            deposition_config=deposition_config,
        )
    except Exception as exc:
        errors.append(f"Failed to build AERMODProject: {exc}")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
        ))

    # 5b. Run AERMAP when ELEVATED, updating the SAME AERMODProject in place
    aermap_summary: Optional[Dict[str, Any]] = None
    dem_info: Optional[Dict[str, Any]] = None
    if terrain_clean == "ELEVATED":
        assert aermap_bin is not None and dem_path is not None
        user_elevs = collect_user_base_elevs(sources_geojson_dict)
        try:
            aermap_res = run_aermap_for_project(
                project=project,
                dem_path=dem_path,
                aermap_exe=aermap_bin,
                run_dir=run_dir,
                crs_name=crs_name,
                user_base_elevs=user_elevs,
                margin_m=dem_margin_m,
                nad_grids_dir=nad_grids_dir,
                timeout=int(timeout_seconds),
                cancel_event=cancel_event,
            )
        except Exception as exc:
            errors.append(f"AERMAP preprocessing failed: {exc}")
            return _finalize(_base_result(
                run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            ))

        warnings.extend(aermap_res.get("warnings", []))
        dem_info = aermap_res.get("dem_info")
        aermap_summary = aermap_res.get("aermap_result")
        if not aermap_res.get("ok"):
            errors.extend(aermap_res.get("errors", []))
            return _finalize(_base_result(
                run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
                cancelled=bool(aermap_res.get("cancelled", False)),
                dem_info=dem_info,
                aermap_result=aermap_summary,
                aermap_inp=aermap_res.get("aermap_inp"),
            ))

        conflicts = aermap_res.get("base_elev_conflicts", [])
        if conflicts:
            if base_elev_choices is None:
                errors.append(
                    "One or more source base_elev values differ from AERMAP elevations. "
                    "Choose whether to use AERMAP elevations or keep user-typed values."
                )
                return _finalize(_base_result(
                    run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
                    needs_base_elev_choice=True,
                    base_elev_conflicts=conflicts,
                    dem_info=dem_info,
                    aermap_result=aermap_summary,
                    aermap_inp=aermap_res.get("aermap_inp"),
                ))
            apply_base_elev_choices(project, conflicts, base_elev_choices)

    try:
        inp_path.write_text(project.to_aermod_input(), encoding="utf-8")
    except Exception as exc:
        errors.append(f"Failed to write aermod.inp: {exc}")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            dem_info=dem_info,
            aermap_result=aermap_summary,
        ))

    # 6. Check pre-cancel before launching binary
    if cancel_event is not None and cancel_event.is_set():
        errors.append("AERMOD execution was cancelled before starting.")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            cancelled=True,
        ))

    # 7. Run via pyaermod.runner.AERMODRunner.start() (pipe-safe, handles exit-code-0 fatals)
    runner = AERMODRunner(executable_path=aermod_bin)
    run_handle = runner.start(
        inp_path,
        working_dir=run_dir,
        timeout=int(timeout_seconds),
        on_progress=on_progress,
    )
    if on_run_started is not None:
        on_run_started(run_handle)

    if cancel_event is not None and cancel_event.is_set():
        run_handle.cancel()

    run_result: AERMODRunResult = run_handle.wait()

    warnings.extend(_format_aermod_messages(run_result.warning_messages))
    aermod_summary = {
        "success": run_result.success,
        "return_code": run_result.return_code,
        "finished_successfully": run_result.finished_successfully,
        "cancelled": run_result.cancelled,
        "fatal_count": run_result.fatal_count,
        "warning_count": run_result.warning_count,
        "informational_count": run_result.informational_count,
        "runtime_seconds": run_result.runtime_seconds,
        "error_message": run_result.error_message,
    }

    if run_result.cancelled:
        errors.append("AERMOD execution was cancelled by user.")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            cancelled=True,
            aermod_result=aermod_summary,
        ))

    if not run_result.success:
        if run_result.fatal_messages:
            errors.extend(_format_aermod_messages(run_result.fatal_messages))
        elif run_result.error_message:
            errors.append(run_result.error_message)
        else:
            errors.append(
                f"AERMOD failed (exit code={run_result.return_code}, "
                f"finished_successfully={run_result.finished_successfully}, "
                f"fatal_count={run_result.fatal_count})."
            )
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            aermod_result=aermod_summary,
        ))

    # 8. Parse .PLT outputs via pyaermod.aermod_outputs.read_plotfile
    _, _, group_mapping = _normalize_sources(sources_geojson_dict, pollutant=str(pollutant))
    crs_name = _extract_crs_name(sources_geojson_dict)
    group_results: Dict[str, Dict[str, str]] = {}

    csv_file = run_dir / "results.csv"
    geojson_file = run_dir / "contours.geojson"
    plt_all = run_dir / "aermod_ALL.plt"
    if not plt_all.is_file():
        plt_fallback = run_dir / "aermod.plt"
        if plt_fallback.is_file():
            plt_all = plt_fallback

    if not plt_all.is_file():
        errors.append("AERMOD finished without generating expected 'aermod_ALL.plt' output file.")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            aermod_result=aermod_summary,
        ))

    try:
        parse_plotfile_to_csv_and_geojson(
            plt_path=plt_all,
            csv_out_path=csv_file,
            geojson_out_path=geojson_file,
            crs_name=crs_name,
            group_name="ALL",
        )
    except Exception as exc:
        errors.append(f"Failed to parse plotfile '{plt_all.name}': {exc}")
        return _finalize(_base_result(
            run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
            aermod_result=aermod_summary,
        ))
    group_results["ALL"] = {
        "csv_path": str(csv_file),
        "contours_path": str(geojson_file),
    }

    for grp in group_mapping.keys():
        if grp == "ALL":
            continue
        clean_grp = re.sub(r"[^A-Z0-9_]", "", str(grp).strip().upper())[:8]
        plt_grp = run_dir / f"aermod_{clean_grp}.plt"
        if plt_grp.is_file():
            grp_csv = run_dir / f"results_{clean_grp}.csv"
            grp_geojson = run_dir / f"contours_{clean_grp}.geojson"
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

    return _finalize(_base_result(
        run_dir, warnings, errors, terrain_clean, regulatory_default, non_default_options,
        ok=True,
        out_file=run_result.output_file or str(run_dir / "aermod.out"),
        group_results=group_results,
        aermod_result=aermod_summary,
        dem_info=dem_info,
        aermap_result=aermap_summary,
    ))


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
    terrain_type: str = "ELEVATED",
    regulatory_default: bool = True,
    timeout_seconds: int = 3600,
    cancel_event: Optional[threading.Event] = None,
    on_run_started: Optional[Callable[[AERMODRun], None]] = None,
    on_progress: Optional[Callable[[Any], None]] = None,
    base_elev_choices: Optional[Union[str, Dict[str, str]]] = None,
    dem_margin_m: float = 0.0,
    nad_grids_dir: Optional[str] = None,
    confirm_openpit_rectangles: bool = True,
    discrete_receptors: Optional[Sequence[Any]] = None,
    deposition_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute multi-pollutant runs in batch, each in its own fresh subfolder."""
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
            terrain_type=terrain_type,
            regulatory_default=regulatory_default,
            timeout_seconds=timeout_seconds,
            cancel_event=cancel_event,
            on_run_started=on_run_started,
            on_progress=on_progress,
            base_elev_choices=base_elev_choices,
            dem_margin_m=dem_margin_m,
            nad_grids_dir=nad_grids_dir,
            confirm_openpit_rectangles=confirm_openpit_rectangles,
            discrete_receptors=discrete_receptors,
            deposition_config=deposition_config,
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
