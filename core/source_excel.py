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

from .schema import SCHEMAS, get_schema_fields, validate_attributes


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
        "emis_rate": 8.0,
        "release_h": 0.0,
        "base_elev": 0.0,
    },
}


def _parse_vertices(val: Any, min_points: int = 2) -> List[Tuple[float, float]]:
    """Parse geometry vertices from string format (semicolon-separated pairs, LINESTRING, or POLYGON WKT)."""
    if isinstance(val, (list, tuple)):
        return [(float(p[0]), float(p[1])) for p in val]

    text = str(val).strip()
    if not text or text.lower() == "nan":
        if min_points <= 2:
            return [(0.0, 0.0), (100.0, 100.0)]
        return [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]

    # 1. Check for WKT format: POLYGON((x y, x y, ...)) or LINESTRING(x y, x y, ...)
    geom_match = re.search(r"(?:POLYGON\s*\(\s*\(|LINESTRING\s*\()(.*?)\)+", text, re.IGNORECASE)
    if geom_match:
        coord_pairs = geom_match.group(1).split(",")
        pts = []
        for pair in coord_pairs:
            parts = pair.strip().split()
            if len(parts) >= 2:
                pts.append((float(parts[0]), float(parts[1])))
        if len(pts) >= min_points:
            return pts

    # 2. Semicolon or newline separated coordinates: x1,y1; x2,y2; ...
    pairs = [p.strip() for p in re.split(r"[;\n]", text) if p.strip()]
    pts = []
    for pair in pairs:
        coords = [c.strip() for c in re.split(r"[, ]+", pair) if c.strip()]
        if len(coords) >= 2:
            pts.append((float(coords[0]), float(coords[1])))

    if len(pts) >= min_points:
        return pts

    # Fallback
    if min_points <= 2:
        return [(0.0, 0.0), (100.0, 100.0)]
    return [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)]


def export_sources_to_excel(
    sources_data: Dict[str, Any],
    out_xlsx_path: Union[str, Path],
    include_samples_if_empty: bool = False,
) -> Path:
    """Export standardized sources dictionary to a multi-sheet Excel workbook.

    Creates sheets:
    - PROJECT_INFO: CRS and metadata
    - POINT: Point sources (stacks, flares, vents)
    - LINE: Line sources (roadways, conveyors)
    - AREAPOLY: Area polygon sources (stockpiles, tailings)
    - OPENPIT: Open pit sources (mines, quarries)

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
            "Property": ["Project CRS", "Description", "Template Version"],
            "Value": [crs_val, "AERMOD Source Inventory Template", "1.1.0"],
        })
        df_info.to_excel(writer, sheet_name="PROJECT_INFO", index=False)

        # 2. Export each source type
        for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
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
    }

    # Map sheets
    for target_stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
        matching_sheet = None
        for sname in excel.sheet_names:
            if sname.strip().upper() == target_stype:
                matching_sheet = sname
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
                attrs["x"] = float(cleaned_row.get("x", cleaned_row.get("easting", 0.0)))
                attrs["y"] = float(cleaned_row.get("y", cleaned_row.get("northing", 0.0)))
                result["POINT"].append(attrs)

            elif target_stype == "LINE":
                raw_verts = cleaned_row.get("vertices", "")
                verts = _parse_vertices(raw_verts, min_points=2) if raw_verts else []
                if len(verts) >= 2:
                    attrs["vertices"] = verts
                    attrs["x_start"] = verts[0][0]
                    attrs["y_start"] = verts[0][1]
                    attrs["x_end"] = verts[-1][0]
                    attrs["y_end"] = verts[-1][1]
                else:
                    attrs["x_start"] = float(cleaned_row.get("x_start", cleaned_row.get("x1", 0.0)))
                    attrs["y_start"] = float(cleaned_row.get("y_start", cleaned_row.get("y1", 0.0)))
                    attrs["x_end"] = float(cleaned_row.get("x_end", cleaned_row.get("x2", 100.0)))
                    attrs["y_end"] = float(cleaned_row.get("y_end", cleaned_row.get("y2", 100.0)))
                    attrs["vertices"] = [(attrs["x_start"], attrs["y_start"]), (attrs["x_end"], attrs["y_end"])]
                result["LINE"].append(attrs)

            elif target_stype == "AREAPOLY":
                raw_verts = cleaned_row.get("vertices", "")
                verts = _parse_vertices(raw_verts, min_points=3)
                # Strip duplicate closing vertex
                if len(verts) > 3 and verts[0] == verts[-1]:
                    verts = verts[:-1]
                attrs["vertices"] = verts
                result["AREAPOLY"].append(attrs)

            elif target_stype == "OPENPIT":
                raw_verts = cleaned_row.get("vertices", "")
                if raw_verts:
                    verts = _parse_vertices(raw_verts, min_points=3)
                    if len(verts) > 3 and verts[0] == verts[-1]:
                        verts = verts[:-1]
                    attrs["vertices"] = verts
                attrs["x"] = float(cleaned_row.get("x", cleaned_row.get("easting", 0.0)))
                attrs["y"] = float(cleaned_row.get("y", cleaned_row.get("northing", 0.0)))
                attrs["x_dimension"] = float(cleaned_row.get("x_dimension", cleaned_row.get("x_dim", 100.0)))
                attrs["y_dimension"] = float(cleaned_row.get("y_dimension", cleaned_row.get("y_dim", 100.0)))
                result["OPENPIT"].append(attrs)

    return ImportedSources(result, warnings=warn_list)
