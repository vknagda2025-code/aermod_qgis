"""AERMOD QGIS Plugin - Core Package.

Decoupled pure Python modules for meteorological conversion, AERMOD deck generation,
binary execution, output parsing, and contour generation.
NO dependencies on qgis.core or PyQt.
"""

from .schema import (
    SCHEMAS,
    SOURCE_TYPES,
    LAYER_NAMES,
    GEOM_TYPES,
    SourceField,
    get_schema_fields,
    get_schema_field_names,
    validate_attributes,
)
from .met_converter import (
    excel_to_sfc_pfl,
    validate_met_excel,
    MetValidationError,
    MetQAQCReport,
    MetQAQCFinding,
)
from .aermod_runner import (
    run_aermod_pipeline,
    generate_aermod_inp,
    parse_plotfile_to_csv_and_geojson,
)

__all__ = [
    "SCHEMAS",
    "SOURCE_TYPES",
    "LAYER_NAMES",
    "GEOM_TYPES",
    "SourceField",
    "get_schema_fields",
    "get_schema_field_names",
    "validate_attributes",
    "excel_to_sfc_pfl",
    "validate_met_excel",
    "MetValidationError",
    "MetQAQCReport",
    "MetQAQCFinding",
    "run_aermod_pipeline",
    "generate_aermod_inp",
    "parse_plotfile_to_csv_and_geojson",
]
