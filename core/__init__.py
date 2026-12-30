"""AERMOD QGIS Plugin - Core Package.

Decoupled pure Python modules for meteorological conversion, AERMOD deck generation,
binary execution, output parsing, and contour generation.
NO dependencies on qgis.core or PyQt.
"""

from .schema import (
    SCHEMAS,
    SOURCE_TYPES,
    RECEPTOR_TYPE,
    LAYER_NAMES,
    GEOM_TYPES,
    SourceField,
    get_schema_fields,
    get_schema_field_names,
    validate_attributes,
    get_effective_emission_rate,
    is_blank_or_null,
)
from .aermet_workflow import (
    ONSITE_MISSING_CODE,
    MetQAQCFinding,
    MetQAQCReport,
    MetValidationError,
    find_aermet_executable,
    inspect_existing_met_files,
    run_aermet_workflow,
    validate_ist_gmt_offset,
    validate_mmif_files,
    validate_onsite_excel,
    validate_surface_characteristics,
    write_onsite_fixed_format,
)
from .source_excel import (
    export_sources_to_excel,
    import_sources_from_excel,
)
from .aermod_runner import (
    build_aermod_project,
    find_aermod_executable,
    run_aermod_pipeline,
    run_multi_pollutant_pipeline,
    generate_aermod_inp,
    parse_deposition_config,
    validate_aermod_pre_run,
    parse_plotfile_to_csv_and_geojson,
    stop_all_runs,
)

from .terrain_prep import (
    check_non_rectangular_openpits,
    extract_utm_zone_and_datum,
    find_aermap_executable,
    fit_rotated_openpit,
    inspect_and_validate_dem,
    openpit_corners_from_params,
    prepare_dem_with_gdal,
    run_aermap_for_project,
)

from .run_record import (
    check_aermet_aermod_version_mismatch,
    get_plugin_commit,
    inspect_epa_binaries,
    sha256_file,
    write_run_record,
)

__all__ = [
    "SCHEMAS",
    "SOURCE_TYPES",
    "RECEPTOR_TYPE",
    "LAYER_NAMES",
    "GEOM_TYPES",
    "SourceField",
    "get_schema_fields",
    "get_schema_field_names",
    "validate_attributes",
    "get_effective_emission_rate",
    "ONSITE_MISSING_CODE",
    "MetValidationError",
    "MetQAQCReport",
    "MetQAQCFinding",
    "find_aermet_executable",
    "inspect_existing_met_files",
    "run_aermet_workflow",
    "validate_ist_gmt_offset",
    "validate_mmif_files",
    "validate_onsite_excel",
    "validate_surface_characteristics",
    "write_onsite_fixed_format",
    "export_sources_to_excel",
    "import_sources_from_excel",
    "build_aermod_project",
    "find_aermod_executable",
    "run_aermod_pipeline",
    "run_multi_pollutant_pipeline",
    "generate_aermod_inp",
    "parse_deposition_config",
    "validate_aermod_pre_run",
    "parse_plotfile_to_csv_and_geojson",
    "stop_all_runs",
    "check_non_rectangular_openpits",
    "extract_utm_zone_and_datum",
    "find_aermap_executable",
    "fit_rotated_openpit",
    "inspect_and_validate_dem",
    "openpit_corners_from_params",
    "prepare_dem_with_gdal",
    "run_aermap_for_project",
    "check_aermet_aermod_version_mismatch",
    "get_plugin_commit",
    "inspect_epa_binaries",
    "sha256_file",
    "write_run_record",
]
