"""Pure Python Excel Import/Export for AERMOD Emission Sources.

Allows environmental engineers and consultants to bulk export and import
fixed-schema emission source parameters (POINT, LINE, AREAPOLY, OPENPIT)
via Excel (.xlsx) templates, similar to AERMOD View.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple, Union

import pandas as pd

from .schema import SCHEMAS, get_schema_fields, validate_attributes, is_blank_or_null


# Template example rows when an exported layer is empty
SAMPLE_ROWS: Dict[str, Dict[str, Any]] = {
    "POINT": {
        "source_id": "SAMPLE_STACK",
        "src_group": "ALL",
        "x": 500000.0,
        "y": 4000000.0,
        "emis_rate": 10.0,
        "release_h": 35.0,
        "temp_k": 420.0,
        "exit_vel": 15.0,
        "diam_m": 2.5,
        "base_elev": 0.0,
    },
    "LINE": {
        "source_id": "SAMPLE_ROAD",
        "src_group": "HAUL_RD",
        "x_start": 500100.0,
        "y_start": 4000100.0,
        "x_end": 500800.0,
        "y_end": 4000500.0,
        "emis_rate": 2.5,
        "release_h": 1.5,
        "init_sy": 5.0,
        "init_sz": 1.2,
        "width_m": 12.0,
        "base_elev": 0.0,
    },
    "AREAPOLY": {
        "source_id": "SAMPLE_AREA",
        "src_group": "MINING",
        "vertices": "499500,3999500; 499800,3999500; 499800,3999800; 499500,3999800",
        "emis_rate": 1.5,
        "release_h": 0.0,
        "init_sz": 1.0,
        "base_elev": 0.0,
    },
    "OPENPIT": {
        "source_id": "SAMPLE_PIT",
        "src_group": "MINING",
        "x": 501000.0,
        "y": 4001000.0,
        "x_dimension": 250.0,
        "y_dimension": 180.0,
        "pit_depth": 25.0,
        "angle": 0.0,
        "emis_rate": 8.0,
        "release_h": 0.0,
        "base_elev": 0.0,
    },
    "RECEPTOR": {
        "receptor_id": "SAMPLE_REC",
        "x": 500500.0,
        "y": 4000500.0,
        "z_elev": 0.0,
        "z_hill": 0.0,
        "z_flag": 0.0,
        "label": "Sample discrete receptor",
    },
}


def _parse_vertices(val: Any, min_points: int = 2) -> Optional[List[Tuple[float, float]]]:
    """Parse geometry vertices from string format (semicolon-separated pairs, LINESTRING, or POLYGON WKT).

    Returns None if text cannot be parsed into at least min_points valid coordinate pairs.
    Never invents fallback dummy coordinates at (0, 0).
    """
    if val is None or is_blank_or_null(val):
        return None

    if isinstance(val, (list, tuple)):
        pts = []
        for p in val:
            if not isinstance(p, (list, tuple)) or len(p) < 2:
                raise ValueError(f"Invalid coordinate item '{p}': expected (x, y) coordinate pair.")
            try:
                pts.append((float(p[0]), float(p[1])))
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Non-numeric coordinate in vertex list '{p}': {exc}") from exc
        if len(pts) < min_points:
            raise ValueError(f"Vertex list contains only {len(pts)} points; at least {min_points} are required.")
        return pts

    text = str(val).strip()
    if not text or text.lower() in ("nan", "none", "null", "<null>"):
        return None

    # 1. Check for WKT format: POLYGON((x y, x y, ...)) or LINESTRING(x y, x y, ...)
    geom_match = re.search(r"(?:POLYGON\s*\(\s*\(|LINESTRING\s*\()(.*?)\)+", text, re.IGNORECASE)
    if geom_match:
        coord_pairs = [p.strip() for p in geom_match.group(1).split(",") if p.strip()]
        pts = []
        for pair in coord_pairs:
            parts = pair.split()
            if len(parts) < 2:
                raise ValueError(f"Incomplete coordinate pair '{pair}' in WKT geometry string.")
            try:
                pts.append((float(parts[0]), float(parts[1])))
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"Invalid non-numeric coordinate '{pair}' in geometry string (check for typos like letter 'O' instead of '0'): {exc}"
                ) from exc
        if len(pts) < min_points:
            raise ValueError(f"Geometry has only {len(pts)} valid points, but at least {min_points} are required.")
        return pts

    # 2. Semicolon or newline separated coordinates: x1,y1; x2,y2; ...
    pairs = [p.strip() for p in re.split(r"[;\n]", text) if p.strip()]
    if not pairs:
        return None
    pts = []
    for pair in pairs:
        coords = [c.strip() for c in re.split(r"[, ]+", pair) if c.strip()]
        if len(coords) < 2:
            raise ValueError(f"Incomplete coordinate pair '{pair}' in vertex string.")
        try:
            pts.append((float(coords[0]), float(coords[1])))
        except (ValueError, TypeError) as exc:
            raise ValueError(
                f"Invalid non-numeric coordinate '{pair}' in vertex string (check for typos like letter 'O' instead of '0'): {exc}"
            ) from exc

    if len(pts) < min_points:
        raise ValueError(f"Vertex string contains only {len(pts)} points, but at least {min_points} are required.")

    return pts


def export_sources_to_excel(
    sources_data: Dict[str, Any],
    out_xlsx_path: Union[str, Path],
    include_samples_if_empty: bool = False,
) -> Path:
    """Export standardized sources and discrete receptors dictionary to a multi-sheet Excel workbook.

    Creates sheets:
    - PROJECT_INFO: CRS and metadata
    - POINT: Point sources (stacks, flares, vents)
    - LINE: Line sources (roadways, conveyors; supports road_mode='LINE'|'VOLUME' and vol_spacing)
    - AREAPOLY: Area polygon sources (stockpiles, tailings)
    - OPENPIT: Open pit sources (mines, quarries; supports optional rotation 'angle')
    - RECEPTOR: Optional discrete receptor points (DISCCART)

    Args:
        sources_data: Standard sources dictionary from QGIS or core runner.
        out_xlsx_path: Destination path for .xlsx file.
        include_samples_if_empty: Whether to populate sample template rows
            for empty source types so users have an editing reference.

    Returns:
        Path to the exported Excel workbook.
    """
    out_file = Path(out_xlsx_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    crs_val = str(sources_data.get("crs", "EPSG:32633"))

    with pd.ExcelWriter(out_file, engine="openpyxl") as writer:
        # 1. Project Info sheet
        df_info = pd.DataFrame({
            "Property": [
                "Project CRS",
                "Description",
                "Template Version",
                "LINE Geometry Note",
                "OPENPIT Geometry Note",
                "RECEPTOR Sheet Note",
            ],
            "Value": [
                crs_val,
                "AERMOD Source & Receptor Inventory Template",
                "1.3.0",
                "If 'vertices' is populated, it defines the full road geometry and takes precedence over x_start/x_end. Set road_mode='VOLUME' and vol_spacing (m) to model a road as spaced VolumeSource elements.",
                "Custom polygon 'vertices' are preserved on reimport unless x_dimension or y_dimension are edited. Leave 'angle' blank to auto-fit a rotated rectangle from polygon vertices, or enter degrees clockwise from North (-180 to 180).",
                "Optional discrete receptor points exported as DISCCART. z_elev and z_hill are updated by AERMAP when terrain_type='ELEVATED'.",
            ],
        })
        df_info.to_excel(writer, sheet_name="PROJECT_INFO", index=False)

        # 2. Export each source type and discrete receptors
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT", "RECEPTOR"):
            raw_items = sources_data.get(stype, [])
            rows: List[Dict[str, Any]] = []

            for item in raw_items:
                row = dict(item)
                if stype in ("AREAPOLY", "LINE", "OPENPIT") and "vertices" in row:
                    verts = row["vertices"]
                    if isinstance(verts, (list, tuple)):
                        row["vertices"] = "; ".join(f"{v[0]:.2f},{v[1]:.2f}" for v in verts)
                rows.append(row)

            if not rows and include_samples_if_empty:
                rows.append(SAMPLE_ROWS[stype].copy())

            if rows:
                df_sheet = pd.DataFrame(rows)
            else:
                # Empty schema dataframe
                cols = [f.name for f in get_schema_fields(stype)]
                if stype == "POINT":
                    cols = ["source_id", "src_group", "x", "y"] + [c for c in cols if c not in ("source_id", "src_group")]
                elif stype == "LINE":
                    cols = ["source_id", "src_group", "vertices", "x_start", "y_start", "x_end", "y_end"] + [c for c in cols if c not in ("source_id", "src_group")]
                elif stype == "AREAPOLY":
                    cols = ["source_id", "src_group", "vertices"] + [c for c in cols if c not in ("source_id", "src_group")]
                elif stype == "OPENPIT":
                    cols = ["source_id", "src_group", "vertices", "x", "y", "x_dimension", "y_dimension"] + [c for c in cols if c not in ("source_id", "src_group")]
                elif stype == "RECEPTOR":
                    cols = ["receptor_id", "x", "y"] + [c for c in cols if c != "receptor_id"]
                df_sheet = pd.DataFrame(columns=cols)

            df_sheet.to_excel(writer, sheet_name=stype, index=False)

    return out_file


class ImportedSources(dict):
    """Dictionary of imported sources by type with recorded warning messages."""

    def __init__(self, *args, warnings: Optional[List[str]] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.warnings: List[str] = warnings or []


def import_sources_from_excel(
    xlsx_path: Union[str, Path],
    warnings: Optional[List[str]] = None,
    strict: bool = False,
) -> ImportedSources:
    """Import emission sources from a multi-sheet Excel file.

    Reads POINT, LINE, AREAPOLY, and OPENPIT sheets, validates attributes,
    and returns a standardized dictionary ready for QGIS layers or AERMOD execution.

    Args:
        xlsx_path: Path to the .xlsx source template.
        warnings: Optional list to append warning strings to.
        strict: If True, raises ValueError on missing source_ids or invalid attributes
            to guarantee zero data loss before any layer modification.

    Returns:
        ImportedSources dictionary with attached .warnings attribute:
        {
            "crs": str,
            "POINT": [...],
            "LINE": [...],
            "AREAPOLY": [...],
            "OPENPIT": [...]
        }
    """
    xlsx_file = Path(xlsx_path).resolve()
    if not xlsx_file.is_file():
        raise FileNotFoundError(f"Source Excel file not found: {xlsx_file}")

    warn_list = warnings if warnings is not None else []

    excel = pd.ExcelFile(xlsx_file, engine="openpyxl")
    sheet_names = [s.strip().upper() for s in excel.sheet_names]

    # Extract CRS if present in PROJECT_INFO
    crs_val = "EPSG:32644"
    for sname in excel.sheet_names:
        if sname.strip().upper() == "PROJECT_INFO":
            try:
                df_info = pd.read_excel(excel, sheet_name=sname)
                for _, r in df_info.iterrows():
                    prop = str(r.iloc[0]).strip().lower()
                    if "crs" in prop:
                        crs_val = str(r.iloc[1]).strip()
                        break
            except Exception:
                pass

    result: Dict[str, Any] = {
        "crs": crs_val,
        "POINT": [],
        "LINE": [],
        "AREAPOLY": [],
        "OPENPIT": [],
        "RECEPTOR": [],
        "_present_sheets": [],
    }

    present_sheets: List[str] = []

    # Map sheets
    for target_stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT", "RECEPTOR"):
        matching_sheet = None
        for sname in excel.sheet_names:
            if sname.strip().upper() == target_stype:
                matching_sheet = sname
                present_sheets.append(target_stype)
                break

        if not matching_sheet:
            continue

        try:
            df = pd.read_excel(excel, sheet_name=matching_sheet)
        except Exception:
            continue

        if df.empty:
            continue

        for idx, row in df.iterrows():
            row_dict = row.to_dict()
            # Clean nan values
            cleaned_row = {k: v for k, v in row_dict.items() if pd.notna(v)}

            if target_stype == "RECEPTOR":
                raw_rid = str(cleaned_row.get("receptor_id", cleaned_row.get("source_id", ""))).strip()
                if not raw_rid:
                    if any(k not in ("receptor_id", "source_id") for k in cleaned_row.keys()):
                        if strict:
                            raise ValueError(
                                f"Sheet '{matching_sheet}' Row {idx+2}: Missing or blank 'receptor_id' for receptor with data."
                            )
                        warn_list.append(
                            f"Sheet '{matching_sheet}' Row {idx+2}: Skipped receptor with missing or blank 'receptor_id'."
                        )
                    continue
                if raw_rid.upper().startswith("SAMPLE_"):
                    continue
                rec_attrs = validate_attributes("RECEPTOR", cleaned_row, prefix_id=f"R{idx+1}")
                raw_x = cleaned_row.get("x", cleaned_row.get("easting"))
                raw_y = cleaned_row.get("y", cleaned_row.get("northing"))
                if is_blank_or_null(raw_x) or is_blank_or_null(raw_y):
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Missing or blank coordinate for RECEPTOR '{raw_rid}'. "
                        f"Both X and Y (or easting/northing) must be provided."
                    )
                try:
                    rx = float(raw_x)
                    ry = float(raw_y)
                except (ValueError, TypeError) as exc:
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Invalid non-numeric coordinate for RECEPTOR '{raw_rid}' (x='{raw_x}', y='{raw_y}')."
                    ) from exc
                rec_attrs["x"] = rx
                rec_attrs["y"] = ry
                result["RECEPTOR"].append(rec_attrs)
                continue

            raw_sid = str(cleaned_row.get("source_id", "")).strip().upper()
            if not raw_sid:
                # If row contains data but source_id is blank, handle error or warning
                if any(k != "source_id" for k in cleaned_row.keys()):
                    if strict:
                        raise ValueError(
                            f"Sheet '{matching_sheet}' Row {idx+2}: Missing or blank 'source_id' for feature with data. "
                            f"Every source must have a unique non-blank source ID to prevent accidental data loss."
                        )
                    warn_list.append(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Skipped feature with missing or blank 'source_id'."
                    )
                continue
            if raw_sid.startswith("SAMPLE_"):
                continue

            attrs = validate_attributes(target_stype, cleaned_row, prefix_id=f"{target_stype}_{idx+1}")

            if target_stype == "POINT":
                raw_x = cleaned_row.get("x", cleaned_row.get("easting"))
                raw_y = cleaned_row.get("y", cleaned_row.get("northing"))
                if is_blank_or_null(raw_x) or is_blank_or_null(raw_y):
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Missing or blank coordinate for POINT source '{raw_sid}'. "
                        f"Both X and Y (or easting/northing) must be provided."
                    )
                try:
                    attrs["x"] = float(raw_x)
                    attrs["y"] = float(raw_y)
                except (ValueError, TypeError) as exc:
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Invalid non-numeric coordinate for POINT source '{raw_sid}' (x='{raw_x}', y='{raw_y}')."
                    ) from exc
                result["POINT"].append(attrs)

            elif target_stype == "LINE":
                raw_verts = cleaned_row.get("vertices", "")
                verts = None
                if not is_blank_or_null(raw_verts):
                    try:
                        verts = _parse_vertices(raw_verts, min_points=2)
                    except ValueError as exc:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Invalid 'vertices' for LINE source '{raw_sid}': {exc}") from exc
                if verts and len(verts) >= 2:
                    attrs["vertices"] = verts
                    attrs["x_start"] = verts[0][0]
                    attrs["y_start"] = verts[0][1]
                    attrs["x_end"] = verts[-1][0]
                    attrs["y_end"] = verts[-1][1]
                else:
                    raw_xs = cleaned_row.get("x_start", cleaned_row.get("x1"))
                    raw_ys = cleaned_row.get("y_start", cleaned_row.get("y1"))
                    raw_xe = cleaned_row.get("x_end", cleaned_row.get("x2"))
                    raw_ye = cleaned_row.get("y_end", cleaned_row.get("y2"))
                    if is_blank_or_null(raw_xs) or is_blank_or_null(raw_ys) or is_blank_or_null(raw_xe) or is_blank_or_null(raw_ye):
                        raise ValueError(
                            f"Sheet '{matching_sheet}' Row {idx+2}: Missing or incomplete coordinates for LINE source '{raw_sid}'. "
                            f"Provide either multi-point 'vertices' (e.g. 'x1,y1; x2,y2; ...') or endpoint coordinates ('x_start', 'y_start', 'x_end', 'y_end')."
                        )
                    try:
                        xs = float(raw_xs)
                        ys = float(raw_ys)
                        xe = float(raw_xe)
                        ye = float(raw_ye)
                    except (ValueError, TypeError) as exc:
                        raise ValueError(
                            f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric coordinates for LINE source '{raw_sid}'."
                        ) from exc
                    attrs["x_start"] = xs
                    attrs["y_start"] = ys
                    attrs["x_end"] = xe
                    attrs["y_end"] = ye
                    attrs["vertices"] = [(xs, ys), (xe, ye)]
                result["LINE"].append(attrs)

            elif target_stype == "AREAPOLY":
                raw_verts = cleaned_row.get("vertices", "")
                if is_blank_or_null(raw_verts):
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: AREAPOLY source '{raw_sid}' has missing or incomplete 'vertices'. "
                        f"At least 3 valid polygon corner coordinates (x1,y1; x2,y2; x3,y3) are required."
                    )
                try:
                    verts = _parse_vertices(raw_verts, min_points=3)
                except ValueError as exc:
                    raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Invalid 'vertices' for AREAPOLY source '{raw_sid}': {exc}") from exc
                if not verts or len(verts) < 3:
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: AREAPOLY source '{raw_sid}' has missing or incomplete 'vertices'. "
                        f"At least 3 valid polygon corner coordinates (x1,y1; x2,y2; x3,y3) are required."
                    )
                if len(verts) > 3 and verts[0] == verts[-1]:
                    verts = verts[:-1]
                attrs["vertices"] = verts
                result["AREAPOLY"].append(attrs)

            elif target_stype == "OPENPIT":
                raw_x = cleaned_row.get("x", cleaned_row.get("easting"))
                raw_y = cleaned_row.get("y", cleaned_row.get("northing"))
                raw_verts = cleaned_row.get("vertices", "")
                verts = None
                if not is_blank_or_null(raw_verts):
                    try:
                        verts = _parse_vertices(raw_verts, min_points=3)
                    except ValueError as exc:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Invalid 'vertices' for OPENPIT source '{raw_sid}': {exc}") from exc

                raw_x_dim = cleaned_row.get("x_dimension", cleaned_row.get("x_dim"))
                raw_y_dim = cleaned_row.get("y_dimension", cleaned_row.get("y_dim"))
                user_x_dim = None
                user_y_dim = None
                if not is_blank_or_null(raw_x_dim):
                    try:
                        user_x_dim = max(1.0, float(raw_x_dim))
                    except (ValueError, TypeError) as exc:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric 'x_dimension' for OPENPIT source '{raw_sid}'.") from exc
                if not is_blank_or_null(raw_y_dim):
                    try:
                        user_y_dim = max(1.0, float(raw_y_dim))
                    except (ValueError, TypeError) as exc:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric 'y_dimension' for OPENPIT source '{raw_sid}'.") from exc

                dims_edited = False
                if verts and len(verts) >= 3:
                    if len(verts) > 3 and verts[0] == verts[-1]:
                        verts = verts[:-1]
                    attrs["vertices"] = verts
                    xs = [p[0] for p in verts]
                    ys = [p[1] for p in verts]
                    calc_x = float((min(xs) + max(xs)) / 2.0)
                    calc_y = float((min(ys) + max(ys)) / 2.0)
                    calc_x_dim = max(10.0, float(max(xs) - min(xs)))
                    calc_y_dim = max(10.0, float(max(ys) - min(ys)))

                    if user_x_dim is not None and abs(user_x_dim - calc_x_dim) > 0.5:
                        dims_edited = True
                    if user_y_dim is not None and abs(user_y_dim - calc_y_dim) > 0.5:
                        dims_edited = True

                    if not is_blank_or_null(raw_x):
                        try:
                            user_x = float(raw_x)
                        except (ValueError, TypeError) as exc:
                            raise ValueError(
                                f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric 'x' coordinate for OPENPIT source '{raw_sid}'."
                            ) from exc
                    else:
                        user_x = calc_x

                    if not is_blank_or_null(raw_y):
                        try:
                            user_y = float(raw_y)
                        except (ValueError, TypeError) as exc:
                            raise ValueError(
                                f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric 'y' coordinate for OPENPIT source '{raw_sid}'."
                            ) from exc
                    else:
                        user_y = calc_y

                    dx = user_x - calc_x
                    dy = user_y - calc_y
                    if abs(dx) > 0.5 or abs(dy) > 0.5:
                        verts = [(vx + dx, vy + dy) for vx, vy in verts]
                        attrs["vertices"] = verts

                    attrs["x"] = user_x
                    attrs["y"] = user_y
                    attrs["x_dimension"] = user_x_dim if (user_x_dim is not None) else calc_x_dim
                    attrs["y_dimension"] = user_y_dim if (user_y_dim is not None) else calc_y_dim
                    attrs["_dimensions_edited"] = dims_edited
                elif not is_blank_or_null(raw_x) and not is_blank_or_null(raw_y):
                    try:
                        attrs["x"] = float(raw_x)
                        attrs["y"] = float(raw_y)
                    except (ValueError, TypeError) as exc:
                        raise ValueError(
                            f"Sheet '{matching_sheet}' Row {idx+2}: Non-numeric coordinates for OPENPIT source '{raw_sid}'."
                        ) from exc
                    if user_x_dim is None:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Missing 'x_dimension' for OPENPIT source '{raw_sid}'.")
                    if user_y_dim is None:
                        raise ValueError(f"Sheet '{matching_sheet}' Row {idx+2}: Missing 'y_dimension' for OPENPIT source '{raw_sid}'.")
                    attrs["x_dimension"] = user_x_dim
                    attrs["y_dimension"] = user_y_dim
                    attrs["_dimensions_edited"] = True
                else:
                    raise ValueError(
                        f"Sheet '{matching_sheet}' Row {idx+2}: Missing coordinates for OPENPIT source '{raw_sid}'. "
                        f"Provide center 'x' and 'y' (or easting/northing) or polygon 'vertices'."
                    )

                result["OPENPIT"].append(attrs)

    result["_present_sheets"] = present_sheets
    return ImportedSources(result, warnings=warn_list)
