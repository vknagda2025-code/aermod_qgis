"""Shared fixed attribute schema for AERMOD sources.

Defines schemas for POINT, LINE, AREAPOLY, and OPENPIT emission sources.
All emission rates are in g/s (total mass rate), distances and heights in meters, temperatures in Kelvin.
The core runner automatically handles area-normalization for LINE, AREAPOLY, and OPENPIT sources.

CRITICAL: Pure Python module - DO NOT IMPORT qgis.core or PyQt.
"""

import math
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

# Fixed schemas strictly adhering to the specification.
# Emission rates default to None so that missing/unspecified rates are caught before model execution.
SCHEMAS: Dict[str, List[SourceField]] = {
    "POINT": [
        SourceField("source_id", str, "POINT1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_RD, CHP, ALL)"),
        SourceField("emis_rate", float, None, "g/s", "General emission rate (g/s)"),
        SourceField("emis_pm10", float, None, "g/s", "PM10 emission rate (g/s)"),
        SourceField("emis_pm25", float, None, "g/s", "PM2.5 emission rate (g/s)"),
        SourceField("emis_so2", float, None, "g/s", "SO2 emission rate (g/s)"),
        SourceField("emis_nox", float, None, "g/s", "NOx emission rate (g/s)"),
        SourceField("release_h", float, None, "m", "Stack release height above ground"),
        SourceField("temp_k", float, None, "K", "Stack gas exit temperature"),
        SourceField("exit_vel", float, None, "m/s", "Stack gas exit velocity"),
        SourceField("diam_m", float, None, "m", "Stack inside diameter"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "LINE": [
        SourceField("source_id", str, "LINE1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_RD, CHP, ALL)"),
        SourceField("emis_rate", float, None, "g/s", "Total line emission rate (g/s)"),
        SourceField("emis_pm10", float, None, "g/s", "PM10 emission rate (g/s)"),
        SourceField("emis_pm25", float, None, "g/s", "PM2.5 emission rate (g/s)"),
        SourceField("emis_so2", float, None, "g/s", "SO2 emission rate (g/s)"),
        SourceField("emis_nox", float, None, "g/s", "NOx emission rate (g/s)"),
        SourceField("release_h", float, 1.0, "m", "Release height above ground"),
        SourceField("init_sy", float, 5.0, "m", "Initial lateral dispersion parameter sigma-y"),
        SourceField("init_sz", float, 1.0, "m", "Initial vertical dispersion parameter sigma-z"),
        SourceField("width_m", float, 10.0, "m", "Width of the line/roadway"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "AREAPOLY": [
        SourceField("source_id", str, "AREA1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_RD, CHP, ALL)"),
        SourceField("emis_rate", float, None, "g/s", "Total area emission rate (g/s)"),
        SourceField("emis_pm10", float, None, "g/s", "PM10 emission rate (g/s)"),
        SourceField("emis_pm25", float, None, "g/s", "PM2.5 emission rate (g/s)"),
        SourceField("emis_so2", float, None, "g/s", "SO2 emission rate (g/s)"),
        SourceField("emis_nox", float, None, "g/s", "NOx emission rate (g/s)"),
        SourceField("release_h", float, 0.0, "m", "Release height above ground"),
        SourceField("init_sz", float, 1.0, "m", "Initial vertical dispersion parameter sigma-z"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
    ],
    "OPENPIT": [
        SourceField("source_id", str, "PIT1", "", "Unique source identifier"),
        SourceField("src_group", str, "ALL", "", "Source group tag (e.g. MINING, HAUL_RD, CHP, ALL)"),
        SourceField("emis_rate", float, None, "g/s", "Total open pit emission rate (g/s)"),
        SourceField("emis_pm10", float, None, "g/s", "PM10 emission rate (g/s)"),
        SourceField("emis_pm25", float, None, "g/s", "PM2.5 emission rate (g/s)"),
        SourceField("emis_so2", float, None, "g/s", "SO2 emission rate (g/s)"),
        SourceField("emis_nox", float, None, "g/s", "NOx emission rate (g/s)"),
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


def get_effective_emission_rate(attrs: Dict[str, Any], pollutant: str = "PM10") -> Optional[float]:
    """Return the pollutant-specific emission rate in g/s, falling back to emis_rate.

    If neither a pollutant-specific rate nor a general emis_rate is defined, returns None.
    Negative rates are returned directly so they can be explicitly caught by model validation.

    Args:
        attrs: Dictionary of validated attributes.
        pollutant: Name of the pollutant (e.g. 'PM10', 'PM2.5', 'SO2', 'NOx').

    Returns:
        Emission rate in g/s (float), or None if unspecified/blank.
    """
def is_blank_or_null(val: Any) -> bool:
    """Check if a value represents a blank, None, NaN, QGIS NULL, or unset QVariant.

    Handles pure Python types, pandas NaN, string 'NULL'/'<NULL>', and QGIS/PyQt
    QVariant / QgsUnsetValue objects without importing PyQt or qgis.core.
    """
    if val is None:
        return True
    if isinstance(val, float) and math.isnan(val):
        return True
    if isinstance(val, str):
        s = val.strip()
        return not s or s.upper() in ("NULL", "<NULL>", "NONE", "NAN", "N/A", "#N/A", "UNDEFINED")
    # Support QGIS / PyQt objects (checked by type name to keep core decouple from PyQt/QGIS)
    tname = type(val).__name__
    if tname in ("QVariant", "QgsUnsetValue", "Null"):
        if hasattr(val, "isNull") and val.isNull():
            return True
        if str(val).strip().upper() in ("NULL", "<NULL>", "NONE", ""):
            return True
    s_val = str(val).strip().upper()
    if s_val in ("NULL", "<NULL>", "NONE", "NAN"):
        return True
    return False


def get_effective_emission_rate(attrs: Dict[str, Any], pollutant: str) -> Optional[float]:
    """Retrieve pollutant-specific emission rate from source attributes, falling back to general emis_rate.

    Args:
        attrs: Dictionary of source attributes.
        pollutant: Name of the pollutant (e.g. 'PM10', 'PM2.5', 'SO2', 'NOx').

    Returns:
        Emission rate in g/s (float), or None if unspecified/blank.
    """
    pol_clean = str(pollutant).strip().upper().replace(".", "")
    pol_field = None

    if pol_clean == "PM10":
        pol_field = "emis_pm10"
    elif pol_clean in ("PM25", "PM2.5"):
        pol_field = "emis_pm25"
    elif pol_clean == "SO2":
        pol_field = "emis_so2"
    elif pol_clean in ("NOX", "NO2"):
        pol_field = "emis_nox"

    if pol_field is not None and pol_field in attrs:
        raw = attrs.get(pol_field)
        if not is_blank_or_null(raw):
            try:
                return float(raw)
            except (ValueError, TypeError):
                pass

    raw_gen = attrs.get("emis_rate")
    if not is_blank_or_null(raw_gen):
        try:
            return float(raw_gen)
        except (ValueError, TypeError):
            pass

    return None


def validate_attributes(source_type: str, raw_attrs: Dict[str, Any], prefix_id: Optional[str] = None) -> Dict[str, Any]:
    """Validate and coerce attributes against the schema, applying defaults for missing values.

    Does NOT silently clamp physically invalid numbers (e.g. non-positive heights or diameters)
    so that downstream model validation can explicitly flag them to the user.
    Treats QGIS NULL and blank values as empty/missing, applying default values.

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
        if is_blank_or_null(raw_val):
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
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"Invalid {f.data_type.__name__} value '{raw_val}' for field '{f.name}' in {source_type} source. "
                    f"Please provide numeric values without unit strings or suffixes (e.g., enter 35 instead of '35 m', or Kelvin instead of '150 C')."
                ) from exc
        cleaned[f.name] = val

    return cleaned
