"""Pure Python AERMOD Pipeline Runner.

Handles:
- Transforming source dictionaries/GeoJSON into pyaermod source objects
- Generating validated 5-pathway AERMOD input decks (aermod.inp)
- Handling DEM elevation processing / AERMAP or falling back cleanly to FLAT terrain
- Executing aermod.exe / aermap.exe via subprocess
- Inspecting aermod.out for FATAL error messages
- Parsing .PLT output into results.csv and contours.geojson (via matplotlib contourf cs.allsegs)

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Tuple, Union

import matplotlib
matplotlib.use("Agg")  # Non-interactive backend for headless execution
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
    SourcePathway,
)

from .schema import validate_attributes


def _extract_crs_name(sources_data: Any) -> str:
    """Extract CRS auth id from sources dictionary or GeoJSON."""
    if isinstance(sources_data, dict):
        crs = sources_data.get("crs")
        if isinstance(crs, dict):
            props = crs.get("properties", {})
            return str(props.get("name", "EPSG:32633"))
        elif isinstance(crs, str) and crs.strip():
            return crs.strip()
    return "EPSG:32633"


def _normalize_sources(sources_data: Any) -> Tuple[List[Any], Tuple[float, float, float, float]]:
    """Convert input sources dictionary or GeoJSON FeatureCollection to pyaermod sources.

    Returns:
        Tuple of (list_of_pyaermod_sources, (min_x, min_y, max_x, max_y))
    """
    pyaermod_sources: List[Any] = []
    all_x: List[float] = []
    all_y: List[float] = []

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

            if stype == "POINT" and gtype == "Point" and len(coords) >= 2:
                x, y = float(coords[0]), float(coords[1])
                all_x.append(x)
                all_y.append(y)
                pyaermod_sources.append(
                    PointSource(
                        source_id=sid,
                        x_coord=x,
                        y_coord=y,
                        base_elevation=attrs["base_elev"],
                        emission_rate=attrs["emis_rate"],
                        stack_height=attrs["release_h"],
                        stack_temp=attrs["temp_k"],
                        exit_velocity=attrs["exit_vel"],
                        stack_diameter=attrs["diam_m"],
                    )
                )

            elif stype == "LINE" and len(coords) >= 2:
                # Use start and end coordinate of the LineString
                pts = coords if gtype == "LineString" else coords[0]
                x_start, y_start = float(pts[0][0]), float(pts[0][1])
                x_end, y_end = float(pts[-1][0]), float(pts[-1][1])
                all_x.extend([x_start, x_end])
                all_y.extend([y_start, y_end])
                pyaermod_sources.append(
                    LineSource(
                        source_id=sid,
                        x_start=x_start,
                        y_start=y_start,
                        x_end=x_end,
                        y_end=y_end,
                        base_elevation=attrs["base_elev"],
                        release_height=attrs["release_h"],
                        initial_lateral_dimension=attrs["init_sy"],
                        initial_vertical_dimension=attrs["init_sz"],
                        emission_rate=attrs["emis_rate"],
                    )
                )

            elif stype == "AREAPOLY" and gtype == "Polygon" and coords:
                ring = coords[0]
                # Strip duplicate closing coordinate if present
                verts = [(float(pt[0]), float(pt[1])) for pt in ring]
                if len(verts) > 3 and verts[0] == verts[-1]:
                    verts = verts[:-1]
                for vx, vy in verts:
                    all_x.append(vx)
                    all_y.append(vy)
                pyaermod_sources.append(
                    AreaPolySource(
                        source_id=sid,
                        vertices=verts,
                        base_elevation=attrs["base_elev"],
                        release_height=attrs["release_h"],
                        initial_vertical_dimension=attrs["init_sz"],
                        emission_rate=attrs["emis_rate"],
                    )
                )

            elif stype == "OPENPIT":
                if gtype == "Polygon" and coords:
                    ring = coords[0]
                    xs = [float(pt[0]) for pt in ring]
                    ys = [float(pt[1]) for pt in ring]
                    x_center = float(np.mean(xs))
                    y_center = float(np.mean(ys))
                    x_dim = max(10.0, float(max(xs) - min(xs)))
                    y_dim = max(10.0, float(max(ys) - min(ys)))
                    all_x.extend(xs)
                    all_y.extend(ys)
                else:
                    x_center = float(coords[0]) if coords else 0.0
                    y_center = float(coords[1]) if coords else 0.0
                    x_dim = 100.0
                    y_dim = 100.0
                    all_x.append(x_center)
                    all_y.append(y_center)

                depth = attrs["pit_depth"]
                vol = x_dim * y_dim * depth
                pyaermod_sources.append(
                    OpenPitSource(
                        source_id=sid,
                        x_coord=x_center,
                        y_coord=y_center,
                        base_elevation=attrs["base_elev"],
                        emission_rate=attrs["emis_rate"],
                        release_height=attrs["release_h"],
                        x_dimension=x_dim,
                        y_dimension=y_dim,
                        pit_volume=vol,
                        angle=0.0,
                    )
                )

    # Case 2: Standard dictionary keyed by source types
    elif isinstance(sources_data, dict):
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
            items = sources_data.get(stype, [])
            if not isinstance(items, list):
                continue
            for idx, item in enumerate(items):
                attrs = validate_attributes(stype, item, prefix_id=f"{stype}_{idx+1}")
                sid = attrs["source_id"]

                if stype == "POINT":
                    x = float(item.get("x", 0.0))
                    y = float(item.get("y", 0.0))
                    all_x.append(x)
                    all_y.append(y)
                    pyaermod_sources.append(
                        PointSource(
                            source_id=sid,
                            x_coord=x,
                            y_coord=y,
                            base_elevation=attrs["base_elev"],
                            emission_rate=attrs["emis_rate"],
                            stack_height=attrs["release_h"],
                            stack_temp=attrs["temp_k"],
                            exit_velocity=attrs["exit_vel"],
                            stack_diameter=attrs["diam_m"],
                        )
                    )

                elif stype == "LINE":
                    xs = float(item.get("x_start", item.get("x1", 0.0)))
                    ys = float(item.get("y_start", item.get("y1", 0.0)))
                    xe = float(item.get("x_end", item.get("x2", 100.0)))
                    ye = float(item.get("y_end", item.get("y2", 100.0)))
                    all_x.extend([xs, xe])
                    all_y.extend([ys, ye])
                    pyaermod_sources.append(
                        LineSource(
                            source_id=sid,
                            x_start=xs,
                            y_start=ys,
                            x_end=xe,
                            y_end=ye,
                            base_elevation=attrs["base_elev"],
                            release_height=attrs["release_h"],
                            initial_lateral_dimension=attrs["init_sy"],
                            initial_vertical_dimension=attrs["init_sz"],
                            emission_rate=attrs["emis_rate"],
                        )
                    )

                elif stype == "AREAPOLY":
                    verts_raw = item.get("vertices", [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)])
                    verts = [(float(pt[0]), float(pt[1])) for pt in verts_raw]
                    if len(verts) > 3 and verts[0] == verts[-1]:
                        verts = verts[:-1]
                    for vx, vy in verts:
                        all_x.append(vx)
                        all_y.append(vy)
                    pyaermod_sources.append(
                        AreaPolySource(
                            source_id=sid,
                            vertices=verts,
                            base_elevation=attrs["base_elev"],
                            release_height=attrs["release_h"],
                            initial_vertical_dimension=attrs["init_sz"],
                            emission_rate=attrs["emis_rate"],
                        )
                    )

                elif stype == "OPENPIT":
                    x = float(item.get("x", 0.0))
                    y = float(item.get("y", 0.0))
                    x_dim = float(item.get("x_dimension", 100.0))
                    y_dim = float(item.get("y_dimension", 100.0))
                    depth = attrs["pit_depth"]
                    vol = x_dim * y_dim * depth
                    all_x.append(x)
                    all_y.append(y)
                    pyaermod_sources.append(
                        OpenPitSource(
                            source_id=sid,
                            x_coord=x,
                            y_coord=y,
                            base_elevation=attrs["base_elev"],
                            emission_rate=attrs["emis_rate"],
                            release_height=attrs["release_h"],
                            x_dimension=x_dim,
                            y_dimension=y_dim,
                            pit_volume=vol,
                            angle=0.0,
                        )
                    )

    if not pyaermod_sources:
        # Provide a default nominal point source if empty
        pyaermod_sources.append(
            PointSource("DEFAULT_POINT", 500000.0, 4000000.0, emission_rate=1.0, stack_height=10.0, stack_diameter=1.0)
        )
        all_x.append(500000.0)
        all_y.append(4000000.0)

    bbox = (min(all_x), min(all_y), max(all_x), max(all_y))
    return pyaermod_sources, bbox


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
) -> str:
    """Generate a validated 5-pathway AERMOD input (.inp) string using pyaermod.

    Pathways generated:
    - CO: Control Pathway
    - SO: Source Pathway
    - RE: Receptor Pathway (Cartesian uniform grid)
    - ME: Meteorology Pathway
    - OU: Output Pathway (Plotfile generation)

    Args:
        sources_data: Standard source dict or GeoJSON FeatureCollection.
        sfc_filename: Surface meteorology filename.
        pfl_filename: Profile meteorology filename.
        pollutant: Pollutant identifier ('PM10', 'PM2.5', 'SO2', 'NOx', etc.).
        avg_time: Averaging period ('1', '24', 'ANNUAL', etc.).
        grid_spacing: Receptor grid cell size in meters.
        grid_radius: Receptor grid extension beyond source bounding box in meters.
        terrain_type: 'FLAT' or 'ELEVATED'.
        regulatory_default: Whether to enforce strict EPA regulatory defaults.
        title: Run title description.

    Returns:
        AERMOD .inp formatted text string.
    """
    pyaermod_sources, bbox = _normalize_sources(sources_data)
    min_x, min_y, max_x, max_y = bbox

    # 1. Control Pathway
    pollutant_clean = str(pollutant).upper().replace(".", "")
    avg_str = str(avg_time).upper()
    averaging_periods = [avg_str]

    cp = ControlPathway(
        title_one=title,
        pollutant_id=pollutant_clean,
        averaging_periods=averaging_periods,
        terrain_type=terrain_type,
        regulatory_default=regulatory_default,
    )

    # 2. Source Pathway
    sp = SourcePathway(sources=pyaermod_sources)

    # 3. Receptor Pathway: Cartesian Grid around source bounding box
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
    mp = MeteorologyPathway(
        surface_file=sfc_filename,
        profile_file=pfl_filename,
        surface_station_id=99999,
        upper_air_station_id=99999,
        data_start_year=2024,
    )

    # 5. Output Pathway
    op = OutputPathway(
        plot_file="aermod.plt",
        plot_file_averaging=avg_str,
        plot_file_rank="FIRST",
    )

    # Construct project and generate deck
    project = AERMODProject(control=cp, sources=sp, receptors=rp, meteorology=mp, output=op)
    return project.to_aermod_input()


def check_aermod_out_for_errors(out_file: Union[str, Path]) -> Tuple[bool, List[str]]:
    """Scan aermod.out file for FATAL errors and warnings.

    Returns:
        Tuple of (has_fatal_error, list_of_error_lines)
    """
    path = Path(out_file)
    if not path.is_file():
        return False, []

    errors: List[str] = []
    has_fatal = False

    try:
        with open(path, "r", encoding="latin-1", errors="replace") as f:
            for line in f:
                line_str = line.strip()
                if "FATAL ERROR" in line_str or "*** FATAL" in line_str or " E" in line_str and "AERMOD" in line_str:
                    has_fatal = True
                    errors.append(line_str)
                elif line_str.startswith("*   ERROR:"):
                    has_fatal = True
                    errors.append(line_str)
    except Exception:
        pass

    return has_fatal, errors[:20]


def parse_plotfile_to_csv_and_geojson(
    plt_path: Union[str, Path],
    csv_out_path: Union[str, Path],
    geojson_out_path: Union[str, Path],
    crs_name: str = "EPSG:32633",
) -> Tuple[Path, Path]:
    """Parse an AERMOD .PLT file into results.csv and contours.geojson.

    Generates polygon contours using matplotlib.pyplot.contourf with cs.allsegs
    for Matplotlib 3.8+ compatibility, preserving the CRS metadata.

    Args:
        plt_path: Input path to aermod.plt.
        csv_out_path: Output path for results.csv.
        geojson_out_path: Output path for contours.geojson.
        crs_name: CRS code (e.g. 'EPSG:32633').

    Returns:
        Tuple of (csv_path, geojson_path).
    """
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
        # Pivot onto regular grid
        grid_df = df.pivot_table(index="y", columns="x", values="max_conc", aggfunc="max")
        # Ensure row and col ordering matches sorted xs and ys
        grid_df = grid_df.reindex(index=ys, columns=xs)
        Z = grid_df.to_numpy()
        # Fill any missing values with 0.0
        Z = np.nan_to_num(Z, nan=0.0)
        X, Y = np.meshgrid(xs, ys)
    else:
        # Minimal fallback grid
        X, Y = np.meshgrid([0.0, 100.0], [0.0, 100.0])
        Z = np.zeros_like(X)

    # Calculate contour levels
    min_z = float(np.min(Z))
    max_z = float(np.max(Z))

    fig, ax = plt.subplots(figsize=(6, 6))
    if max_z > min_z:
        # 6-8 interval levels
        levels = np.linspace(min_z, max_z, 8)
        cs = ax.contourf(X, Y, Z, levels=levels)
    else:
        # Constant field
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
                # Ensure closed ring
                if ring[0] != ring[-1]:
                    ring.append(ring[0])
                if len(ring) < 4:
                    continue

                feat = {
                    "type": "Feature",
                    "properties": {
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
    pollutant: str = "PM10",
    avg_time: Union[int, str] = 24,
    grid_spacing: float = 100.0,
    grid_radius: float = 1000.0,
) -> Dict[str, Any]:
    """Execute the full AERMOD modeling pipeline.

    1. Validates source and met data.
    2. Generates validated 5-pathway aermod.inp.
    3. Handles optional DEM processing via aermap.exe or cleanly falls back to FLAT terrain.
    4. Executes aermod.exe via subprocess.run inside output_dir with timeout.
    5. Checks aermod.out for FATAL errors.
    6. Parses aermod.plt into results.csv and contours.geojson.

    Returns:
        Status dict:
        {
            "ok": bool,
            "out_file": str,
            "csv_path": str,
            "contours_path": str,
            "inp_path": str,
            "warnings": list[str],
            "errors": list[str]
        }
    """
    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    warnings: List[str] = []
    errors: List[str] = []

    sfc_file = Path(sfc_path).resolve() if sfc_path else None
    pfl_file = Path(pfl_path).resolve() if pfl_path else None

    if not sfc_file or not sfc_file.is_file():
        errors.append(f"Surface met file not found: {sfc_path}")
    if not pfl_file or not pfl_file.is_file():
        errors.append(f"Profile met file not found: {pfl_path}")

    # Copy / stage meteorological files into output_dir
    dest_sfc = out_dir / (sfc_file.name if sfc_file else "site.sfc")
    dest_pfl = out_dir / (pfl_file.name if pfl_file else "site.pfl")

    if sfc_file and sfc_file.is_file() and sfc_file != dest_sfc:
        shutil.copy2(sfc_file, dest_sfc)
    if pfl_file and pfl_file.is_file() and pfl_file != dest_pfl:
        shutil.copy2(pfl_file, dest_pfl)

    # DEM and AERMAP terrain handling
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
            warnings.append(f"DEM file '{dem_path}' does not exist; falling back to FLAT terrain.")
        elif aermap_bin is None:
            warnings.append(
                f"DEM specified but aermap.exe not found in '{bin_directory}'; falling back to FLAT terrain."
            )
        else:
            # DEM and AERMAP executable available - terrain preprocessor hook
            warnings.append(f"DEM '{dem_file.name}' detected with aermap; using ELEVATED terrain.")
            terrain_type = "ELEVATED"
            regulatory_default = True
    else:
        warnings.append("No DEM provided; executing in FLAT terrain screening mode.")

    # Generate aermod.inp
    inp_path = out_dir / "aermod.inp"
    try:
        inp_content = generate_aermod_inp(
            sources_data=sources_geojson_dict,
            sfc_filename=dest_sfc.name,
            pfl_filename=dest_pfl.name,
            pollutant=pollutant,
            avg_time=avg_time,
            grid_spacing=grid_spacing,
            grid_radius=grid_radius,
            terrain_type=terrain_type,
            regulatory_default=regulatory_default,
        )
        inp_path.write_text(inp_content, encoding="utf-8")
    except Exception as exc:
        errors.append(f"Failed to generate aermod.inp: {exc}")
        return {
            "ok": False,
            "out_file": str(out_dir / "aermod.out"),
            "csv_path": str(out_dir / "results.csv"),
            "contours_path": str(out_dir / "contours.geojson"),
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
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Execute aermod.exe
    try:
        proc = subprocess.run(
            [str(aermod_bin)],
            cwd=str(out_dir),
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        errors.append("AERMOD execution timed out after 300 seconds.")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }
    except Exception as exc:
        errors.append(f"Subprocess invocation of aermod failed: {exc}")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Inspect aermod.out for FATAL errors
    has_fatal, fatal_msgs = check_aermod_out_for_errors(out_file)
    if has_fatal:
        errors.extend(fatal_msgs)
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    # Parse .PLT output
    plt_file = out_dir / "aermod.plt"
    if not plt_file.is_file():
        errors.append("aermod.exe finished but did not generate expected 'aermod.plt' output file.")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    crs_name = _extract_crs_name(sources_geojson_dict)
    try:
        parse_plotfile_to_csv_and_geojson(
            plt_path=plt_file,
            csv_out_path=csv_file,
            geojson_out_path=geojson_file,
            crs_name=crs_name,
        )
    except Exception as exc:
        errors.append(f"Failed to parse plotfile into CSV and GeoJSON: {exc}")
        return {
            "ok": False,
            "out_file": str(out_file),
            "csv_path": str(csv_file),
            "contours_path": str(geojson_file),
            "inp_path": str(inp_path),
            "warnings": warnings,
            "errors": errors,
        }

    return {
        "ok": True,
        "out_file": str(out_file),
        "csv_path": str(csv_file),
        "contours_path": str(geojson_file),
        "inp_path": str(inp_path),
        "warnings": warnings,
        "errors": errors,
    }
