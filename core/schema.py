"""Shared fixed attribute schema for AERMOD sources.

Defines schemas for POINT, LINE, AREAPOLY, and OPENPIT emission sources.
All emission rates are in g/s, distances and heights in meters, temperatures in Kelvin.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Type


@dataclass(frozen=True)
class SourceField:
    """Definition of an attribute field for an emission source layer."""
    name: str
    data_type: Type
    default: Any
    unit: str
    description: str


SOURCE_TYPES = ("POINT", "LINE", "AREAPOLY", "OPENPIT")

LAYER_NAMES = {
    "POINT": "AERMOD_POINT",
    "LINE": "AERMOD_LINE",
    "AREAPOLY": "AERMOD_AREAPOLY",
    "OPENPIT": "AERMOD_OPENPIT",
}

GEOM_TYPES = {
    "POINT": "Point",
    "LINE": "LineString",
    "AREAPOLY": "Polygon",
    "OPENPIT": "Polygon",
}

# Fixed schemas strictly adhering to the specification
SCHEMAS: Dict[str, List[SourceField]] = {
    "POINT": [
        SourceField("source_id", str, "POINT1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_ROAD, CHP, ALL)"),
        SourceField("emis_rate", float, 1.0, "g/s", "Emission rate"),
        SourceField("release_h", float, 10.0, "m", "Stack release height above ground"),
        SourceField("temp_k", float, 293.15, "K", "Stack gas exit temperature"),
        SourceField("exit_vel", float, 5.0, "m/s", "Stack gas exit velocity"),
        SourceField("diam_m", float, 1.0, "m", "Stack inside diameter"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "LINE": [
        SourceField("source_id", str, "LINE1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_ROAD, CHP, ALL)"),
        SourceField("emis_rate", float, 1.0, "g/s", "Total emission rate for line"),
        SourceField("release_h", float, 1.0, "m", "Release height above ground"),
        SourceField("init_sy", float, 5.0, "m", "Initial lateral dispersion parameter sigma-y"),
        SourceField("init_sz", float, 1.0, "m", "Initial vertical dispersion parameter sigma-z"),
        SourceField("width_m", float, 10.0, "m", "Width of the line/roadway"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "AREAPOLY": [
        SourceField("source_id", str, "AREA1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_ROAD, CHP, ALL)"),
        SourceField("emis_rate", float, 1.0, "g/s", "Total emission rate for area"),
        SourceField("release_h", float, 0.0, "m", "Release height above ground"),
        SourceField("init_sz", float, 1.0, "m", "Initial vertical dispersion parameter sigma-z"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "OPENPIT": [
        SourceField("source_id", str, "PIT1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_ROAD, CHP, ALL)"),
        SourceField("emis_rate", float, 1.0, "g/s", "Total emission rate for open pit"),
        SourceField("release_h", float, 0.0, "m", "Release height above ground"),
        SourceField("pit_depth", float, 10.0, "m", "Average pit depth"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
}


def get_schema_fields(source_type: str) -> List[SourceField]:
    """Return the list of field definitions for a given source type.

    Args:
        source_type: One of 'POINT', 'LINE', 'AREAPOLY', 'OPENPIT'.

    Returns:
        List of SourceField objects.

    Raises:
        ValueError: If source_type is unrecognized.
    """
    st_upper = source_type.upper()
    if st_upper not in SCHEMAS:
        raise ValueError(f"Unknown source type '{source_type}'. Expected one of: {list(SCHEMAS.keys())}")
    return SCHEMAS[st_upper]


def get_schema_field_names(source_type: str) -> List[str]:
    """Return the list of field names for a given source type."""
    return [f.name for f in get_schema_fields(source_type)]


def validate_attributes(source_type: str, raw_attrs: Dict[str, Any], prefix_id: Optional[str] = None) -> Dict[str, Any]:
    """Validate and coerce attributes against the schema, applying defaults for missing values.

    Args:
        source_type: One of 'POINT', 'LINE', 'AREAPOLY', 'OPENPIT'.
        raw_attrs: Dictionary of input attributes.
        prefix_id: Optional fallback prefix if source_id is missing or empty.

    Returns:
        Dictionary of validated and type-coerced attributes.
    """
    fields = get_schema_fields(source_type)
    cleaned: Dict[str, Any] = {}

    # Case-insensitive lookup map
    lookup = {k.lower(): v for k, v in raw_attrs.items()}

    for f in fields:
        raw_val = lookup.get(f.name.lower())
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            val = f.default
            if f.name == "source_id" and prefix_id:
                val = prefix_id
        else:
            try:
                if f.data_type == float:
                    val = float(raw_val)
                elif f.data_type == int:
                    val = int(raw_val)
                elif f.data_type == str:
                    val = str(raw_val).strip()
                else:
                    val = f.data_type(raw_val)
            except (ValueError, TypeError):
                val = f.default
        cleaned[f.name] = val

    # Extra sanity checks
    if source_type.upper() == "POINT":
        if cleaned["release_h"] <= 0:
            cleaned["release_h"] = max(cleaned["release_h"], 0.1)
        if cleaned["diam_m"] <= 0:
            cleaned["diam_m"] = max(cleaned["diam_m"], 0.1)
        if cleaned["temp_k"] <= 0:
            cleaned["temp_k"] = 293.15
        if cleaned["exit_vel"] < 0:
            cleaned["exit_vel"] = 0.0

    elif source_type.upper() == "LINE":
        if cleaned["width_m"] <= 0:
            cleaned["width_m"] = 10.0
        if cleaned["init_sy"] <= 0:
            cleaned["init_sy"] = 1.0

    elif source_type.upper() == "OPENPIT":
        if cleaned["pit_depth"] <= 0:
            cleaned["pit_depth"] = 1.0

    return cleaned
