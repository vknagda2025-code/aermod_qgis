"""Pure-Python AERMAP preparation, DEM inspection, and execution wrapper.

Uses QGIS's bundled GDAL (osgeo.gdal) or gdal_translate/gdalinfo CLIs to copy
and validate DEMs — NEVER adds rasterio and NEVER modifies the user's original
DEM file. Delegates AERMAP deck generation, execution, exit-code-0 verdict
checking, output parsing, and elevation assignment to pyaermod 2.3.0.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
from pyproj import CRS, Transformer

from pyaermod import AERMODProject
from pyaermod.aermap import AERMAPProject, AERMAP_DATUM_CODES
from pyaermod.terrain import AERMAPOutputParser, AERMAPRunner, TerrainProcessor, _read_aermap_verdict

from .process_control import run_cancellable_process

# Common undeclared void sentinel values found in SRTM / ASTER / GeoTIFF DEMs
_UNDECLARED_VOID_SENTINELS = (-32768.0, -32767.0, -9999.0, -999.0)
_MIN_PLAUSIBLE_ELEV_M = -500.0
_MAX_PLAUSIBLE_ELEV_M = 9000.0

# Supported datum aliases mapped onto AERMAP_DATUM_CODES keys
_DATUM_ALIASES: Dict[str, str] = {
    "WGS84": "WGS84",
    "WGS 84": "WGS84",
    "WGS_84": "WGS84",
    "WORLD GEODETIC SYSTEM 1984": "WGS84",
    "WGS72": "WGS72",
    "WGS 72": "WGS72",
    "NAD83": "NAD83",
    "NAD 83": "NAD83",
    "NORTH AMERICAN DATUM 1983": "NAD83",
    "NAD27": "NAD27",
    "NAD 27": "NAD27",
    "NORTH AMERICAN DATUM 1927": "NAD27",
}

_DEM_WARNINGS = [
    "SRTM / satellite DSM data measure the top of trees and buildings, not bare ground.",
    "The DEM may predate current excavation pits, overburden dumps, or stockpiles.",
    "Ensure the DEM covers all surrounding hills that could affect receptor hill heights "
    "(no DOMAINXY buffer is set, so AERMAP searches the full prepared DEM).",
]


def find_aermap_executable(bin_dir: Union[str, Path]) -> Optional[Path]:
    """Locate aermap.exe or aermap strictly inside the user-selected folder."""
    bin_directory = Path(bin_dir).resolve() if bin_dir else Path(".")
    for cand in (bin_directory / "aermap.exe", bin_directory / "aermap"):
        if cand.is_file():
            return cand
    return None


def extract_utm_zone_and_datum(crs_name: str) -> Tuple[int, str]:
    """Extract UTM zone and AERMAP datum code strictly from a project CRS.

    Never falls back to pyaermod's defaults (utm_zone=16, datum='NAD83').
    Stops with ValueError if the CRS is missing, geographic, non-UTM, or
    uses an unrecognized datum.
    """
    if not crs_name or not str(crs_name).strip():
        raise ValueError(
            "Project CRS is missing. AERMAP requires an explicit UTM CRS (e.g. EPSG:32644)."
        )
    try:
        crs = CRS.from_user_input(str(crs_name).strip())
    except Exception as exc:
        raise ValueError(f"Could not parse project CRS '{crs_name}': {exc}") from exc

    if not crs.is_projected:
        raise ValueError(
            f"Project CRS '{crs_name}' is not projected. AERMAP requires a UTM CRS (e.g. EPSG:32644)."
        )

    utm_zone_str = crs.utm_zone
    if not utm_zone_str:
        raise ValueError(
            f"Project CRS '{crs_name}' is not a UTM coordinate system. "
            f"Reproject your project and layers to the appropriate UTM zone (e.g. EPSG:32644)."
        )

    hemisphere = utm_zone_str[-1].upper()
    zone_num = int(utm_zone_str[:-1])
    if hemisphere == "S":
        raise ValueError(
            f"Southern Hemisphere UTM CRS '{crs_name}' (zone {utm_zone_str}) requires explicit "
            f"verification of AERMAP's southern-hemisphere zone sign convention."
        )
    if not 1 <= zone_num <= 60:
        raise ValueError(f"Invalid UTM zone '{utm_zone_str}' parsed from CRS '{crs_name}'.")

    # Resolve datum name from pyproj
    datum_obj = crs.datum
    candidates = []
    if datum_obj is not None:
        if datum_obj.name:
            candidates.append(datum_obj.name.upper())
        # Also inspect base geographic CRS name for common aliases like WGS 84
        if crs.geodetic_crs and crs.geodetic_crs.name:
            candidates.append(crs.geodetic_crs.name.upper())
    matched_datum: Optional[str] = None
    for cand in candidates:
        for alias, canonical in _DATUM_ALIASES.items():
            if alias in cand:
                matched_datum = canonical
                break
        if matched_datum:
            break

    if matched_datum is None or matched_datum not in AERMAP_DATUM_CODES:
        supported = ", ".join(sorted(AERMAP_DATUM_CODES.keys()))
        raise ValueError(
            f"CRS '{crs_name}' has datum '{datum_obj.name if datum_obj else 'UNKNOWN'}', "
            f"which is not directly mapped to an AERMAP datum code ({supported})."
        )

    return zone_num, matched_datum


def _has_osgeo_gdal() -> bool:
    try:
        from osgeo import gdal  # noqa: F401
        return True
    except ImportError:
        return False


def prepare_dem_with_gdal(src_dem: Union[str, Path], dst_dem: Union[str, Path]) -> Path:
    """Create an uncompressed, striped GeoTIFF copy for AERMAP using QGIS GDAL.

    Creation options: COMPRESS=NONE, TILED=NO.
    Never modifies ``src_dem`` and never imports ``rasterio``.
    """
    src_path = Path(src_dem).resolve()
    dst_path = Path(dst_dem).resolve()
    if not src_path.is_file():
        raise FileNotFoundError(f"DEM file not found: {src_path}")
    if src_path == dst_path:
        raise ValueError("Refusing to overwrite the original DEM file in place.")
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    # 1. Preferred: QGIS's bundled Python GDAL bindings (osgeo.gdal)
    try:
        from osgeo import gdal

        gdal.UseExceptions()
        ds = gdal.Translate(
            str(dst_path),
            str(src_path),
            format="GTiff",
            creationOptions=["COMPRESS=NONE", "TILED=NO"],
        )
        if ds is None:
            raise RuntimeError(f"gdal.Translate returned None for '{src_path}'.")
        ds = None  # Flush and close dataset
        return dst_path
    except ImportError:
        pass

    # 2. Fallback: gdal_translate executable (part of OSGeo4W / QGIS GDAL)
    gdal_translate_bin = shutil.which("gdal_translate")
    if not gdal_translate_bin:
        raise RuntimeError(
            "GDAL is not available (neither Python 'osgeo.gdal' nor 'gdal_translate' was found). "
            "Run inside QGIS/OSGeo4W so QGIS's bundled GDAL can prepare an uncompressed, striped GeoTIFF copy."
        )

    proc = subprocess.run(
        [
            gdal_translate_bin,
            "-of", "GTiff",
            "-co", "COMPRESS=NONE",
            "-co", "TILED=NO",
            str(src_path),
            str(dst_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0 or not dst_path.is_file():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"gdal_translate failed (exit {proc.returncode}): {detail}")
    return dst_path


def _project_bounds_from_aermod(project: AERMODProject) -> Tuple[float, float, float, float]:
    """Compute (min_x, min_y, max_x, max_y) covering all sources and receptors."""
    xs: List[float] = []
    ys: List[float] = []

    for src in project.sources.sources:
        if hasattr(src, "vertices") and src.vertices:
            for vx, vy in src.vertices:
                xs.append(float(vx))
                ys.append(float(vy))
        elif hasattr(src, "x_dimension") and hasattr(src, "y_dimension") and hasattr(src, "angle"):
            rad = math.radians(float(src.angle or 0.0))
            sin_a, cos_a = math.sin(rad), math.cos(rad)
            xd, yd = float(src.x_dimension), float(src.y_dimension)
            x1, y1 = float(src.x_coord), float(src.y_coord)
            x2, y2 = x1 + yd * sin_a, y1 + yd * cos_a
            x3, y3 = x2 + xd * cos_a, y2 - xd * sin_a
            x4, y4 = x3 - yd * sin_a, y3 - yd * cos_a
            xs.extend([x1, x2, x3, x4])
            ys.extend([y1, y2, y3, y4])
        else:
            if hasattr(src, "x_coord") and hasattr(src, "y_coord"):
                xs.append(float(src.x_coord))
                ys.append(float(src.y_coord))
            if hasattr(src, "x_start") and hasattr(src, "y_start"):
                xs.append(float(src.x_start))
                ys.append(float(src.y_start))
            if hasattr(src, "x_end") and hasattr(src, "y_end"):
                xs.append(float(src.x_end))
                ys.append(float(src.y_end))

    for cgrid in project.receptors.cartesian_grids:
        gxs, gys = cgrid.x_values(), cgrid.y_values()
        if gxs and gys:
            xs.extend([float(min(gxs)), float(max(gxs))])
            ys.extend([float(min(gys)), float(max(gys))])

    for pgrid in project.receptors.polar_grids:
        reach = max((abs(float(d)) for d in pgrid.ring_distances()), default=0.0)
        xs.extend([float(pgrid.x_origin) - reach, float(pgrid.x_origin) + reach])
        ys.extend([float(pgrid.y_origin) - reach, float(pgrid.y_origin) + reach])

    for rec in project.receptors.discrete_receptors:
        xs.append(float(rec.x_coord))
        ys.append(float(rec.y_coord))

    if not xs or not ys:
        raise ValueError("Project contains no source or receptor coordinates.")
    return min(xs), min(ys), max(xs), max(ys)


def _transform_bounds(
    bounds: Tuple[float, float, float, float],
    src_crs_input: Any,
    dst_crs: CRS,
) -> Tuple[float, float, float, float]:
    """Transform the 4 corners of a projected bounding box into ``dst_crs``."""
    src_crs = CRS.from_user_input(src_crs_input)
    transformer = Transformer.from_crs(src_crs, dst_crs, always_xy=True)
    min_x, min_y, max_x, max_y = bounds
    corners = [(min_x, min_y), (max_x, min_y), (max_x, max_y), (min_x, max_y)]
    txs, tys = zip(*(transformer.transform(x, y) for x, y in corners))
    return float(min(txs)), float(min(tys)), float(max(txs)), float(max(tys))


def _scan_dem_voids(arr: np.ndarray, nodata: Any) -> Tuple[int, int, str]:
    """Detect declared NoData/NaN voids AND undeclared DEM void sentinels / implausible elevations."""
    data = arr.astype(float)
    declared_mask = ~np.isfinite(data)
    if nodata is not None:
        declared_mask |= (data == float(nodata))
    declared_count = int(np.sum(declared_mask))

    undeclared_mask = np.zeros(data.shape, dtype=bool)
    remaining = ~declared_mask
    if np.any(remaining):
        for sentinel in _UNDECLARED_VOID_SENTINELS:
            if nodata is None or float(nodata) != sentinel:
                undeclared_mask |= remaining & (data == sentinel)
        undeclared_mask |= remaining & ((data < _MIN_PLAUSIBLE_ELEV_M) | (data > _MAX_PLAUSIBLE_ELEV_M))

    undeclared_count = int(np.sum(undeclared_mask))
    detail = ""
    if undeclared_count > 0:
        bad_vals = data[undeclared_mask]
        detail = f"min={float(np.min(bad_vals)):.1f} m, max={float(np.max(bad_vals)):.1f} m"
    return declared_count, undeclared_count, detail


def inspect_and_validate_dem(
    dem_path: Union[str, Path],
    project_bounds: Tuple[float, float, float, float],
    margin_m: float = 0.0,
    expected_datum: Optional[str] = None,
    project_crs: Optional[str] = None,
) -> Dict[str, Any]:
    """Inspect a GeoTIFF DEM with QGIS GDAL and verify coverage, voids, and units.

    Returns a dictionary containing extent, resolution, datum, vertical_unit,
    void_count, covers_project, warnings, and errors. Never uses rasterio.
    """
    path = Path(dem_path).resolve()
    errors: List[str] = []
    warnings: List[str] = list(_DEM_WARNINGS)
    info: Dict[str, Any] = {
        "path": str(path),
        "extent": None,
        "resolution": None,
        "datum": None,
        "vertical_unit": None,
        "crs_wkt": None,
        "nodata_value": None,
        "void_count": None,
        "covers_project": False,
        "warnings": warnings,
        "errors": errors,
    }

    if not path.is_file():
        errors.append(f"DEM file not found: {path}")
        return info

    min_x_req = project_bounds[0] - float(margin_m)
    min_y_req = project_bounds[1] - float(margin_m)
    max_x_req = project_bounds[2] + float(margin_m)
    max_y_req = project_bounds[3] + float(margin_m)

    if _has_osgeo_gdal():
        from osgeo import gdal

        gdal.UseExceptions()
        ds = gdal.Open(str(path), gdal.GA_ReadOnly)
        if ds is None:
            errors.append(f"GDAL could not open DEM file: {path}")
            return info
        try:
            gt = ds.GetGeoTransform()
            width, height = ds.RasterXSize, ds.RasterYSize
            x0, dx, _, y0, _, dy = gt
            x1 = x0 + width * dx
            y1 = y0 + height * dy
            dem_min_x, dem_max_x = min(x0, x1), max(x0, x1)
            dem_min_y, dem_max_y = min(y0, y1), max(y0, y1)
            info["extent"] = (dem_min_x, dem_min_y, dem_max_x, dem_max_y)
            info["resolution"] = (abs(dx), abs(dy))

            wkt = ds.GetProjection() or ""
            info["crs_wkt"] = wkt
            req_min_x, req_min_y, req_max_x, req_max_y = min_x_req, min_y_req, max_x_req, max_y_req
            dem_crs_obj: Optional[CRS] = None
            if wkt:
                try:
                    dem_crs_obj = CRS.from_wkt(wkt)
                    info["datum"] = dem_crs_obj.datum.name if dem_crs_obj.datum else None
                    if not dem_crs_obj.is_projected:
                        if project_crs:
                            req_min_x, req_min_y, req_max_x, req_max_y = _transform_bounds(
                                (min_x_req, min_y_req, max_x_req, max_y_req), project_crs, dem_crs_obj
                            )
                            warnings.append(
                                f"DEM CRS is geographic ({dem_crs_obj.name}). Transformed project bounds to lat/lon for coverage check."
                            )
                        else:
                            warnings.append(
                                f"DEM CRS is geographic ({dem_crs_obj.name}), and project_crs was not supplied for bounds reprojection."
                            )
                    elif expected_datum and info["datum"] and expected_datum.upper() not in info["datum"].upper():
                        warnings.append(
                            f"DEM datum '{info['datum']}' may differ from project datum '{expected_datum}'."
                        )
                except Exception as exc:
                    warnings.append(f"Could not parse DEM CRS metadata: {exc}")

            band = ds.GetRasterBand(1)
            vunit = (band.GetUnitType() or "").strip()
            info["vertical_unit"] = vunit or "unspecified"
            if vunit and vunit.lower() not in ("m", "meter", "meters", "metre", "metres"):
                errors.append(
                    f"DEM vertical unit is '{vunit}'. AERMAP requires elevations in metres."
                )
            elif not vunit:
                warnings.append(
                    "DEM file does not specify vertical units in metadata; verify elevations are in metres."
                )

            covers = (
                dem_min_x <= req_min_x
                and dem_max_x >= req_max_x
                and dem_min_y <= req_min_y
                and dem_max_y >= req_max_y
            )
            info["covers_project"] = covers
            if not covers:
                errors.append(
                    f"DEM extent ({dem_min_x:.4f}, {dem_min_y:.4f}) to ({dem_max_x:.4f}, {dem_max_y:.4f}) "
                    f"does not cover all sources and receptors with {margin_m:.0f} m margin "
                    f"(required: ({req_min_x:.4f}, {req_min_y:.4f}) to ({req_max_x:.4f}, {req_max_y:.4f}))."
                )
            else:
                nodata = band.GetNoDataValue()
                info["nodata_value"] = nodata
                col_start = max(0, int(math.floor((req_min_x - x0) / dx)))
                col_end = min(width, int(math.ceil((req_max_x - x0) / dx)))
                row_a = int(math.floor((req_max_y - y0) / dy))
                row_b = int(math.ceil((req_min_y - y0) / dy))
                row_start = max(0, min(row_a, row_b))
                row_end = min(height, max(row_a, row_b))
                if col_end > col_start and row_end > row_start:
                    arr = band.ReadAsArray(col_start, row_start, col_end - col_start, row_end - row_start)
                    if arr is not None:
                        decl_count, undecl_count, undecl_detail = _scan_dem_voids(arr, nodata)
                        total_voids = decl_count + undecl_count
                        info["void_count"] = total_voids
                        info["undeclared_void_count"] = undecl_count
                        if decl_count > 0:
                            errors.append(
                                f"DEM contains {decl_count} void/NoData cell(s) inside the source/receptor area."
                            )
                        if undecl_count > 0:
                            errors.append(
                                f"DEM contains {undecl_count} undeclared void/implausible elevation cell(s) "
                                f"({undecl_detail}; check for SRTM/ASTER -32768/-9999 voids without a NoData tag)."
                            )
        finally:
            ds = None
        return info

    # Fallback: gdalinfo -json CLI if osgeo.gdal is not importable
    gdalinfo_bin = shutil.which("gdalinfo")
    if not gdalinfo_bin:
        errors.append(
            "GDAL is not available (neither 'osgeo.gdal' nor 'gdalinfo' was found) to inspect the DEM."
        )
        return info

    proc = subprocess.run([gdalinfo_bin, "-json", str(path)], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        errors.append(f"gdalinfo failed on DEM '{path}': {(proc.stderr or proc.stdout).strip()}")
        return info
    meta = json.loads(proc.stdout)
    req_min_x, req_min_y, req_max_x, req_max_y = min_x_req, min_y_req, max_x_req, max_y_req
    cs_wkt = (meta.get("coordinateSystem") or {}).get("wkt") or ""
    if cs_wkt:
        try:
            dem_crs_obj = CRS.from_wkt(cs_wkt)
            info["datum"] = dem_crs_obj.datum.name if dem_crs_obj.datum else None
            if not dem_crs_obj.is_projected and project_crs:
                req_min_x, req_min_y, req_max_x, req_max_y = _transform_bounds(
                    (min_x_req, min_y_req, max_x_req, max_y_req), project_crs, dem_crs_obj
                )
                warnings.append(
                    f"DEM CRS is geographic ({dem_crs_obj.name}). Transformed project bounds to lat/lon for coverage check."
                )
        except Exception as exc:
            warnings.append(f"Could not parse DEM CRS metadata from gdalinfo: {exc}")
    corners = meta.get("cornerCoordinates", {})
    ul = corners.get("upperLeft")
    lr = corners.get("lowerRight")
    if ul and lr:
        dem_min_x, dem_max_x = min(ul[0], lr[0]), max(ul[0], lr[0])
        dem_min_y, dem_max_y = min(ul[1], lr[1]), max(ul[1], lr[1])
        info["extent"] = (dem_min_x, dem_min_y, dem_max_x, dem_max_y)
        covers = (
            dem_min_x <= req_min_x
            and dem_max_x >= req_max_x
            and dem_min_y <= req_min_y
            and dem_max_y >= req_max_y
        )
        info["covers_project"] = covers
        if not covers:
            errors.append(
                f"DEM extent ({dem_min_x:.4f}, {dem_min_y:.4f}) to ({dem_max_x:.4f}, {dem_max_y:.4f}) "
                f"does not cover required area ({req_min_x:.4f}, {req_min_y:.4f}) to ({req_max_x:.4f}, {req_max_y:.4f})."
            )
    gt = meta.get("geoTransform")
    if gt and len(gt) >= 6:
        info["resolution"] = (abs(gt[1]), abs(gt[5]))
    bands = meta.get("bands", [])
    if bands:
        vunit = str(bands[0].get("unit", "")).strip()
        info["vertical_unit"] = vunit or "unspecified"
        info["nodata_value"] = bands[0].get("noDataValue")
        if vunit and vunit.lower() not in ("m", "meter", "meters", "metre", "metres"):
            errors.append(f"DEM vertical unit is '{vunit}'. AERMAP requires elevations in metres.")
        elif not vunit:
            warnings.append("DEM file does not specify vertical units; verify elevations are in metres.")
    warnings.append("Void-cell pixel scan requires Python 'osgeo.gdal' inside QGIS.")
    return info


def _convex_hull_2d(pts: Sequence[Tuple[float, float]]) -> List[Tuple[float, float]]:
    """Compute the 2D convex hull (CCW) using Andrew's monotone chain."""
    unique = sorted({(float(p[0]), float(p[1])) for p in pts})
    if len(unique) <= 2:
        return unique

    def _cross(o: Tuple[float, float], a: Tuple[float, float], b: Tuple[float, float]) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: List[Tuple[float, float]] = []
    for p in unique:
        while len(lower) >= 2 and _cross(lower[-2], lower[-1], p) <= 0.0:
            lower.pop()
        lower.append(p)

    upper: List[Tuple[float, float]] = []
    for p in reversed(unique):
        while len(upper) >= 2 and _cross(upper[-2], upper[-1], p) <= 0.0:
            upper.pop()
        upper.append(p)

    return lower[:-1] + upper[:-1]


def _poly_area_2d(pts: Sequence[Tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    total = 0.0
    for i in range(n):
        j = (i + 1) % n
        total += pts[i][0] * pts[j][1] - pts[j][0] * pts[i][1]
    return abs(total) / 2.0


def normalize_openpit_angle(angle_deg: float) -> float:
    """Normalize an AERMOD OPENPIT rotation angle into (-180, 180] degrees."""
    a = ((float(angle_deg) + 180.0) % 360.0) - 180.0
    if abs(a) < 1e-6:
        return 0.0
    if a == -180.0:
        return 180.0
    return a


def openpit_corners_from_params(
    x_sw: float, y_sw: float, x_dim: float, y_dim: float, angle_deg: float = 0.0
) -> List[Tuple[float, float]]:
    """Return the 4 OPENPIT corners matching EPA AERMOD soset.f OPARM (lines 3604-3623)."""
    rad = math.radians(float(angle_deg))
    sin_a, cos_a = math.sin(rad), math.cos(rad)
    x1, y1 = float(x_sw), float(y_sw)
    x2, y2 = x1 + y_dim * sin_a, y1 + y_dim * cos_a
    x3, y3 = x2 + x_dim * cos_a, y2 - x_dim * sin_a
    x4, y4 = x3 - y_dim * sin_a, y3 - y_dim * cos_a
    return [(x1, y1), (x2, y2), (x3, y3), (x4, y4)]


def fit_rotated_openpit(
    vertices: Sequence[Tuple[float, float]],
    angle_tolerance_deg: float = 0.05,
    corner_tolerance_m: float = 0.5,
    area_tolerance_frac: float = 0.01,
) -> Dict[str, Any]:
    """Fit the minimum-area rotated rectangle matching AERMOD's OPENPIT geometry.

    Uses AERMOD's exact rotation frame (verified against ``pyaermod.Validator._openpit_vertices``):
    - ``angle`` is clockwise from North in degrees (normalized to ``(-45, 45]`` so
      axis-aligned rectangles always yield ``0.0`` and all angles stay within ``[-180, 180]``).
    - ``u_x = (cos(angle), -sin(angle))`` along ``x_dimension``
    - ``u_y = (sin(angle),  cos(angle))`` along ``y_dimension``
    - ``(x_sw, y_sw)`` is the corner at ``(min_ux, min_uy)``.
    """
    pts = [(float(p[0]), float(p[1])) for p in vertices]
    if len(pts) > 1 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) < 1e-6:
        pts = pts[:-1]
    if len(pts) < 3:
        raise ValueError("At least 3 polygon vertices are required to fit an OPENPIT rectangle.")

    hull = _convex_hull_2d(pts)
    if len(hull) < 3:
        raise ValueError("OPENPIT polygon vertices are collinear or degenerate.")

    # Candidate orientations: always include axis-aligned 0 deg plus every hull edge
    candidate_angles: List[float] = [0.0]
    n_h = len(hull)
    for i in range(n_h):
        dx = hull[(i + 1) % n_h][0] - hull[i][0]
        dy = hull[(i + 1) % n_h][1] - hull[i][1]
        if math.hypot(dx, dy) < 1e-9:
            continue
        raw_deg = math.degrees(math.atan2(-dy, dx))
        # Fold into (-45, 45] because rotating by +/-90 deg simply swaps X/Y sides
        while raw_deg <= -45.0:
            raw_deg += 90.0
        while raw_deg > 45.0:
            raw_deg -= 90.0
        if abs(raw_deg) < angle_tolerance_deg:
            raw_deg = 0.0
        candidate_angles.append(raw_deg)

    best: Optional[Dict[str, Any]] = None
    for ang in candidate_angles:
        rad = math.radians(ang)
        cos_a, sin_a = math.cos(rad), math.sin(rad)
        uxs = [p[0] * cos_a - p[1] * sin_a for p in hull]
        uys = [p[0] * sin_a + p[1] * cos_a for p in hull]
        min_ux, max_ux = min(uxs), max(uxs)
        min_uy, max_uy = min(uys), max(uys)
        x_dim = max_ux - min_ux
        y_dim = max_uy - min_uy
        area = x_dim * y_dim
        if best is None or area < best["modeled_area"] - 1e-6 or (
            abs(area - best["modeled_area"]) <= 1e-6 and abs(ang) < abs(best["angle"])
        ):
            x_sw = min_ux * cos_a + min_uy * sin_a
            y_sw = -min_ux * sin_a + min_uy * cos_a
            cx = ((min_ux + max_ux) / 2.0) * cos_a + ((min_uy + max_uy) / 2.0) * sin_a
            cy = -((min_ux + max_ux) / 2.0) * sin_a + ((min_uy + max_uy) / 2.0) * cos_a
            best = {
                "x_sw": x_sw,
                "y_sw": y_sw,
                "x_dimension": x_dim,
                "y_dimension": y_dim,
                "angle": round(normalize_openpit_angle(ang), 4),
                "center_x": cx,
                "center_y": cy,
                "modeled_area": area,
            }

    assert best is not None
    corners = openpit_corners_from_params(
        best["x_sw"], best["y_sw"], best["x_dimension"], best["y_dimension"], best["angle"]
    )
    orig_area = _poly_area_2d(pts)
    area_diff = abs(best["modeled_area"] - orig_area)
    area_diff_pct = (100.0 * area_diff / orig_area) if orig_area > 0 else 0.0

    # Check if original polygon matches the 4 fitted corners within tolerance
    max_corner_err = float("inf")
    if len(pts) == 4:
        max_corner_err = max(
            min(math.hypot(px - cx, py - cy) for cx, cy in corners)
            for px, py in pts
        )
    is_rect = (
        len(pts) == 4
        and max_corner_err <= corner_tolerance_m
        and area_diff <= area_tolerance_frac * max(orig_area, 1.0)
    )
    best.update({
        "corners": corners,
        "original_area": orig_area,
        "area_diff_pct": round(area_diff_pct, 3),
        "max_corner_error_m": None if math.isinf(max_corner_err) else round(max_corner_err, 4),
        "is_rectangular": is_rect,
        "is_rotated": abs(best["angle"]) > angle_tolerance_deg,
    })
    return best


def check_non_rectangular_openpits(sources_data: Any) -> List[Dict[str, Any]]:
    """Return OPENPIT sources whose drawn polygon deviates from a rectangle (axis-aligned or rotated).

    AERMOD's OPENPIT keyword models a rectangle (optionally rotated via ``angle``).
    Exact rotated rectangles are NOT flagged because AERMOD represents them exactly;
    only genuinely non-rectangular polygons (trapezoids, L-shapes, irregular pits) are returned
    with their fitted minimum-area rotated rectangle for user confirmation.
    """
    non_rect: List[Dict[str, Any]] = []

    def _inspect_pit(sid: str, verts: Sequence[Tuple[float, float]]) -> None:
        pts = [(float(p[0]), float(p[1])) for p in verts]
        if len(pts) > 1 and pts[0] == pts[-1]:
            pts = pts[:-1]
        if len(pts) < 3:
            return
        try:
            fit = fit_rotated_openpit(pts)
        except ValueError:
            return
        if not fit["is_rectangular"]:
            non_rect.append({
                "source_id": sid,
                "original_vertices": pts,
                "modeled_x_sw": fit["x_sw"],
                "modeled_y_sw": fit["y_sw"],
                "modeled_x_dimension": fit["x_dimension"],
                "modeled_y_dimension": fit["y_dimension"],
                "modeled_angle": fit["angle"],
                "original_area": fit["original_area"],
                "modeled_area": fit["modeled_area"],
                "area_diff_pct": fit["area_diff_pct"],
                "is_rotated": fit["is_rotated"],
            })

    if isinstance(sources_data, dict) and sources_data.get("type") == "FeatureCollection":
        for idx, feat in enumerate(sources_data.get("features", [])):
            props = feat.get("properties", {})
            if str(props.get("source_type", "")).upper() != "OPENPIT":
                continue
            geom = feat.get("geometry", {})
            if geom.get("type") == "Polygon" and geom.get("coordinates"):
                _inspect_pit(str(props.get("source_id", f"OPENPIT_{idx+1}")), geom["coordinates"][0])
    elif isinstance(sources_data, dict):
        for idx, item in enumerate(sources_data.get("OPENPIT", [])):
            verts = item.get("vertices") or item.get("polygon") or item.get("coordinates")
            if verts:
                _inspect_pit(str(item.get("source_id", f"OPENPIT_{idx+1}")), verts)
    return non_rect


def collect_user_base_elevs(sources_data: Any) -> Dict[str, float]:
    """Collect explicit non-None user-entered base_elev values keyed by source_id."""
    result: Dict[str, float] = {}
    if isinstance(sources_data, dict) and sources_data.get("type") == "FeatureCollection":
        for feat in sources_data.get("features", []):
            props = feat.get("properties", {})
            sid = str(props.get("source_id", "")).strip()
            val = props.get("base_elev")
            if sid and val is not None and str(val).strip() != "":
                try:
                    result[sid] = float(val)
                except (ValueError, TypeError):
                    pass
    elif isinstance(sources_data, dict):
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
            for item in sources_data.get(stype, []):
                sid = str(item.get("source_id", "")).strip()
                val = item.get("base_elev")
                if sid and val is not None and str(val).strip() != "":
                    try:
                        result[sid] = float(val)
                    except (ValueError, TypeError):
                        pass
    return result


def detect_base_elev_conflicts(
    project: AERMODProject,
    user_base_elevs: Dict[str, float],
    tolerance_m: float = 0.5,
) -> List[Dict[str, Any]]:
    """Compare AERMAP-extracted source base elevations against user-typed values.

    Matches bent-road segments (e.g. ``RD_1``, ``RD_2``) back to their parent road
    via ``src._parent_source_id`` so typed road elevations are never silently dropped.
    """
    conflicts: List[Dict[str, Any]] = []
    for src in project.sources.sources:
        sid = src.source_id.strip()
        parent_sid = str(getattr(src, "_parent_source_id", "") or sid).strip()
        lookup_key = sid if sid in user_base_elevs else (parent_sid if parent_sid in user_base_elevs else None)
        if lookup_key is None:
            continue
        user_val = float(user_base_elevs[lookup_key])
        aermap_val = float(getattr(src, "base_elevation", 0.0))
        if abs(user_val - aermap_val) > tolerance_m:
            conflicts.append({
                "source_id": sid,
                "parent_source_id": parent_sid,
                "user_base_elev": user_val,
                "aermap_base_elev": aermap_val,
                "diff_m": round(aermap_val - user_val, 2),
            })
    return conflicts


def apply_base_elev_choices(
    project: AERMODProject,
    conflicts: List[Dict[str, Any]],
    choices: Union[str, Dict[str, str]],
) -> None:
    """Apply 'user' or 'aermap' base elevation choice for each conflicting source/segment."""
    conflict_map = {c["source_id"]: c for c in conflicts}
    for src in project.sources.sources:
        sid = src.source_id.strip()
        if sid not in conflict_map:
            continue
        entry = conflict_map[sid]
        parent_sid = entry.get("parent_source_id", sid)
        if isinstance(choices, str):
            choice = choices
        else:
            choice = choices.get(sid, choices.get(parent_sid, "aermap"))
        if str(choice).strip().lower() == "user":
            src.base_elevation = float(entry["user_base_elev"])
        else:
            src.base_elevation = float(entry["aermap_base_elev"])


def run_aermap_for_project(
    project: AERMODProject,
    dem_path: Union[str, Path],
    aermap_exe: Union[str, Path],
    run_dir: Union[str, Path],
    crs_name: str,
    user_base_elevs: Optional[Dict[str, float]] = None,
    margin_m: float = 0.0,
    nad_grids_dir: Optional[str] = None,
    timeout: int = 3600,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Prepare DEM copy, validate it, run AERMAP with relative paths, and update ``project``.

    Uses ``AERMAPProject.from_aermod_project(..., buffer=None)`` and ``AERMAPRunner``
    directly with relative DEM filenames inside ``run_dir`` (respecting AERMAP's
    200-character field limit and searching the full DEM for hill heights).
    """
    work_dir = Path(run_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    warnings: List[str] = []
    errors: List[str] = []

    # 1. Extract UTM zone and datum strictly from project CRS
    utm_zone, datum = extract_utm_zone_and_datum(crs_name)

    # 2. Copy DEM with QGIS GDAL into run subfolder (uncompressed, striped)
    prepared_dem = work_dir / "dem_aermap.tif"
    prepare_dem_with_gdal(dem_path, prepared_dem)

    # 3. Validate DEM coverage, voids, and vertical units
    project_bounds = _project_bounds_from_aermod(project)
    dem_info = inspect_and_validate_dem(
        prepared_dem, project_bounds, margin_m=margin_m, expected_datum=datum, project_crs=crs_name,
    )
    warnings.extend(dem_info.get("warnings", []))
    if dem_info.get("errors"):
        errors.extend(dem_info["errors"])
        return {
            "ok": False,
            "dem_prepared": str(prepared_dem),
            "dem_info": dem_info,
            "utm_zone": utm_zone,
            "datum": datum,
            "base_elev_conflicts": [],
            "warnings": warnings,
            "errors": errors,
        }

    # 4. Build AERMAPProject from the SAME AERMODProject, relative DEM path, no buffer
    aermap_proj = AERMAPProject.from_aermod_project(
        project,
        dem_files=[prepared_dem.name],
        utm_zone=utm_zone,
        datum=datum,
        buffer=None,
        nad_grids_dir=nad_grids_dir,
    )
    aermap_inp = work_dir / "aermap.inp"
    aermap_proj.write(str(aermap_inp))

    # 5. Execute AERMAP with live cancellation (pipe-safe) & pyaermod verdict parser
    out_file = work_dir / f"{aermap_inp.stem}.out"
    out_file.unlink(missing_ok=True)
    stdout_path = work_dir / f"{aermap_inp.name}.subproc.stdout"
    stderr_path = work_dir / f"{aermap_inp.name}.subproc.stderr"
    outcome = run_cancellable_process(
        [str(Path(aermap_exe).resolve()), aermap_inp.name],
        cwd=work_dir,
        stdout_path=stdout_path,
        stderr_path=stderr_path,
        group="aermap",
        timeout=float(timeout),
        cancel_event=cancel_event,
    )

    if outcome.cancelled:
        errors.append("AERMAP execution was cancelled by user.")
        return {
            "ok": False,
            "cancelled": True,
            "aermap_inp": str(aermap_inp),
            "aermap_out": str(out_file),
            "dem_prepared": str(prepared_dem),
            "dem_info": dem_info,
            "utm_zone": utm_zone,
            "datum": datum,
            "base_elev_conflicts": [],
            "aermap_result": {
                "success": False,
                "cancelled": True,
                "return_code": outcome.return_code,
                "finished_successfully": False,
                "fatal_count": 0,
                "warning_count": 0,
                "runtime_seconds": outcome.runtime_seconds,
                "error_message": "Cancelled by user",
            },
            "warnings": warnings,
            "errors": errors,
        }

    verdict = None
    read_error = None
    if outcome.launch_error:
        read_error = outcome.launch_error
    elif outcome.timed_out:
        read_error = f"Execution timed out after {timeout} seconds"
    elif out_file.exists():
        try:
            verdict = _read_aermap_verdict(out_file)
        except OSError as exc:
            read_error = f"could not read {out_file}: {exc}"

    success = (
        not outcome.launch_error
        and not outcome.timed_out
        and outcome.return_code == 0
        and verdict is not None
        and verdict.finished_successfully
        and not verdict.fatal_count
        and not verdict.fatal_errors
    )
    err_msg = None
    if not success:
        err_msg = read_error if (outcome.launch_error or outcome.timed_out) else AERMAPRunner._failure_reason(
            outcome.return_code, out_file, verdict, read_error
        )

    aermap_summary = {
        "success": success,
        "cancelled": False,
        "return_code": outcome.return_code,
        "finished_successfully": bool(verdict and verdict.finished_successfully),
        "fatal_count": int(verdict.fatal_count or 0) if verdict else 0,
        "warning_count": int(verdict.warning_count or 0) if verdict else 0,
        "runtime_seconds": outcome.runtime_seconds,
        "error_message": err_msg,
    }

    if not success:
        if verdict and verdict.fatal_errors:
            errors.extend(verdict.fatal_errors)
        elif err_msg:
            errors.append(err_msg)
        else:
            errors.append(f"AERMAP failed (exit={outcome.return_code}, fatal={aermap_summary['fatal_count']}).")
        return {
            "ok": False,
            "cancelled": False,
            "aermap_inp": str(aermap_inp),
            "aermap_out": str(out_file),
            "dem_prepared": str(prepared_dem),
            "dem_info": dem_info,
            "utm_zone": utm_zone,
            "datum": datum,
            "base_elev_conflicts": [],
            "aermap_result": aermap_summary,
            "warnings": warnings,
            "errors": errors,
        }

    # 6. Parse AERMAP outputs and update the SAME AERMODProject in place
    parser = AERMAPOutputParser()
    tp = TerrainProcessor()
    rec_out = work_dir / aermap_proj.receptor_output
    src_out = work_dir / aermap_proj.source_output

    if not rec_out.is_file():
        errors.append(f"AERMAP finished without writing receptor output '{rec_out.name}'.")
        return {
            "ok": False,
            "aermap_inp": str(aermap_inp),
            "aermap_out": str(work_dir / "aermap.out"),
            "dem_prepared": str(prepared_dem),
            "dem_info": dem_info,
            "utm_zone": utm_zone,
            "datum": datum,
            "base_elev_conflicts": [],
            "aermap_result": aermap_summary,
            "warnings": warnings,
            "errors": errors,
        }

    rec_df = parser.parse_receptor_output(rec_out)
    tp._update_receptor_elevations(project, rec_df)
    tp._update_grid_receptor_elevations(project, rec_df)
    tp._update_polar_grid_elevations(project, rec_df)

    if src_out.is_file():
        src_df = parser.parse_source_output(src_out)
        tp._update_source_elevations(project, src_df)

    # 7. Detect conflicts between user-typed base_elev and AERMAP elevations
    conflicts = detect_base_elev_conflicts(project, user_base_elevs or {})

    return {
        "ok": True,
        "aermap_inp": str(aermap_inp),
        "aermap_out": str(work_dir / "aermap.out"),
        "receptor_output": str(rec_out),
        "source_output": str(src_out) if src_out.is_file() else None,
        "dem_prepared": str(prepared_dem),
        "dem_info": dem_info,
        "utm_zone": utm_zone,
        "datum": datum,
        "base_elev_conflicts": conflicts,
        "aermap_result": aermap_summary,
        "warnings": warnings,
        "errors": errors,
    }
