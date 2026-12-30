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
RECEPTOR_TYPE = "RECEPTOR"

LAYER_NAMES = {
    "POINT": "AERMOD_POINT",
    "LINE": "AERMOD_LINE",
    "AREAPOLY": "AERMOD_AREAPOLY",
    "OPENPIT": "AERMOD_OPENPIT",
    "RECEPTOR": "AERMOD_RECEPTOR",
}

GEOM_TYPES = {
    "POINT": "Point",
    "LINE": "LineString",
    "AREAPOLY": "Polygon",
    "OPENPIT": "Polygon",
    "RECEPTOR": "Point",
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
        SourceField("init_sy", float, 5.0, "m", "Initial lateral dispersion parameter sigma-y (m, used in VOLUME road mode)"),
        SourceField("init_sz", float, 1.0, "m", "Initial vertical dispersion parameter sigma-z (m)"),
        SourceField("width_m", float, 10.0, "m", "Width of the line/roadway"),
        SourceField("base_elev", float, 0.0, "m", "Source base elevation above MSL"),
        SourceField("road_mode", str, "LINE", "", "Road representation: 'LINE' (default) or 'VOLUME'"),
        SourceField("vol_spacing", float, None, "m", "Center-to-center spacing (m) for VOLUME road mode (required when road_mode='VOLUME')"),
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
        SourceField("angle", float, None, "deg", "Clockwise rotation angle from North (-180 to 180 deg; auto-fit from polygon if blank)"),
    ],
    "RECEPTOR": [
        SourceField("receptor_id", str, "R1", "", "Unique discrete receptor identifier"),
        SourceField("z_elev", float, 0.0, "m", "Receptor terrain elevation above MSL (updated by AERMAP in ELEVATED mode)"),
        SourceField("z_hill", float, 0.0, "m", "Hill height scale above MSL (updated by AERMAP in ELEVATED mode)"),
        SourceField("z_flag", float, 0.0, "m", "Flagpole receptor height above local ground"),
        SourceField("label", str, "", "", "Optional receptor name/label (not written to AERMOD)"),
    ],
}


def get_schema_fields(source_type: str) -> List[SourceField]:
    """Return the list of field definitions for a given source or receptor layer type.

    Args:
        source_type: One of 'POINT', 'LINE', 'AREAPOLY', 'OPENPIT', 'RECEPTOR'.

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


POLLUTANT_RATE_FIELDS = ("emis_pm10", "emis_pm25", "emis_so2", "emis_nox")


def get_pollutant_field_name(pollutant: str) -> Optional[str]:
    """Return the fixed-schema pollutant-specific emission column name for a pollutant."""
    pol_clean = str(pollutant).strip().upper().replace(".", "")
    if pol_clean == "PM10":
        return "emis_pm10"
    if pol_clean == "PM25":
        return "emis_pm25"
    if pol_clean == "SO2":
        return "emis_so2"
    if pol_clean in ("NOX", "NO2"):
        return "emis_nox"
    return None


def has_any_pollutant_specific_rate(attrs: Dict[str, Any]) -> bool:
    """Return True if any pollutant-specific emission field is non-blank."""
    for field_name in POLLUTANT_RATE_FIELDS:
        if field_name in attrs and not is_blank_or_null(attrs.get(field_name)):
            return True
    return False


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


def get_effective_emission_rate(attrs: Dict[str, Any], pollutant: str = "PM10") -> Optional[float]:
    """Retrieve the emission rate in g/s for ``pollutant`` without silently mixing pollutants.

    - If the pollutant-specific field (e.g. ``emis_pm25``) is non-blank, return it
      (including negative values so validation flags them).
    - If ANY pollutant-specific field (``emis_pm10``, ``emis_pm25``, ``emis_so2``,
      ``emis_nox``) is non-blank while the requested pollutant's field is blank,
      return ``None`` so the caller stops instead of silently substituting ``emis_rate``.
    - Only when ALL pollutant-specific fields are blank is the general ``emis_rate``
      returned as a fallback (callers should emit a warning).
    """
    pol_field = get_pollutant_field_name(pollutant)

    if pol_field is not None and pol_field in attrs:
        raw = attrs.get(pol_field)
        if not is_blank_or_null(raw):
            try:
                return float(raw)
            except (ValueError, TypeError):
                pass

    if pol_field is not None and has_any_pollutant_specific_rate(attrs):
        return None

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
