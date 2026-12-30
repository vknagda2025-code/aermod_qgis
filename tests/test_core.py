"""Unit tests for aermod_qgis core modules (Pure Python - No QGIS / PyQt).

Tests:
1. Schema verification for POINT, LINE, AREAPOLY, OPENPIT with src_group
2. Meteorological conversion of synthetic 24-hr Excel to .sfc and .pfl with QA/QC validation
3. Source Excel export and import round-trip (AERMOD View style templates)
4. Pre-run validation catching negative emissions, zero diameters, bad release heights
5. Source Groups (SRCGROUP) and per-group plotfiles in AERMOD .inp
6. Readable error extraction from aermod.err and aermod.out
7. Plotfile parsing into results.csv and contours.geojson (Matplotlib cs.allsegs)
8. Multi-pollutant (Multi-Chem) batch pipeline execution
9. Graceful fallback when binary is absent
"""

import json
from pathlib import Path
import numpy as np
import pandas as pd
import pytest

from pyaermod import read_profile_file, read_surface_file

from aermod_qgis.core.schema import (
    SCHEMAS,
    SOURCE_TYPES,
    get_schema_field_names,
    validate_attributes,
    get_effective_emission_rate,
    is_blank_or_null,
)
from aermod_qgis.core.aermet_workflow import (
    ONSITE_MISSING_CODE,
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
from aermod_qgis.core.source_excel import (
    export_sources_to_excel,
    import_sources_from_excel,
)
from aermod_qgis.core.aermod_runner import (
    build_aermod_project,
    generate_aermod_inp,
    validate_aermod_pre_run,
    parse_plotfile_to_csv_and_geojson,
    run_aermod_pipeline,
    run_multi_pollutant_pipeline,
    sanitize_group_tag,
    stop_all_runs,
)

def _write_synthetic_sfc(path: Path, year: int = 2024) -> Path:
    """Write a minimal SYNTHETIC surface file readable by read_surface_period."""
    yr2 = year % 100
    content = (
        "   21.150N   79.080E          UA_ID: 99999     SF_ID: 99999     OS_ID:          VERSION: 26135\n"
        f"{yr2:2d}  1  1   1  1   -5.0  0.200 -9.000 -9.000 -999.   200.   50.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  0  NAD  NS\n"
    )
    path.write_text(content, encoding="ascii")
    return path



# =============================================================================
# 1. Schema Tests
# =============================================================================
def test_schema_definitions():
    """Verify fixed attribute schemas for all 4 emission source types, including src_group."""
    assert "POINT" in SCHEMAS
    assert "LINE" in SCHEMAS
    assert "AREAPOLY" in SCHEMAS
    assert "OPENPIT" in SCHEMAS
    assert "RECEPTOR" in SCHEMAS

    point_fields = get_schema_field_names("POINT")
    assert point_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "temp_k", "exit_vel", "diam_m", "base_elev"
    ]

    line_fields = get_schema_field_names("LINE")
    assert line_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "init_sy", "init_sz", "width_m", "base_elev", "road_mode", "vol_spacing"
    ]

    area_fields = get_schema_field_names("AREAPOLY")
    assert area_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "init_sz", "base_elev"
    ]

    pit_fields = get_schema_field_names("OPENPIT")
    assert pit_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "pit_depth", "base_elev", "angle"
    ]

    rec_fields = get_schema_field_names("RECEPTOR")
    assert rec_fields == ["receptor_id", "z_elev", "z_hill", "z_flag", "label"]


def test_schema_attribute_validation():
    """Verify attribute validation, default filling, and source grouping."""
    # Test valid point attributes with custom source group
    raw_pt = {
        "SOURCE_ID": "STACK_01",
        "src_group": "CHP",
        "emis_rate": "12.5",
        "release_h": 45.0,
        "temp_k": 410.0,
        "exit_vel": 15.0,
        "diam_m": 2.0,
        "base_elev": 100.0,
    }
    validated = validate_attributes("POINT", raw_pt)
    assert validated["source_id"] == "STACK_01"
    assert validated["src_group"] == "CHP"
    assert validated["emis_rate"] == 12.5
    assert validated["release_h"] == 45.0
    assert validated["temp_k"] == 410.0

    # Test defaults for missing attributes (src_group defaults to "ALL")
    empty_pt = validate_attributes("POINT", {}, prefix_id="AUTO_1")
    assert empty_pt["source_id"] == "AUTO_1"
    assert empty_pt["src_group"] == "ALL"
    assert empty_pt["release_h"] is None
    assert empty_pt["diam_m"] is None


# =============================================================================
# 2. AERMET Workflow Tests (Routes A, B, C; legacy met_converter removed in Phase 3)
# =============================================================================








# =============================================================================
# 3. Source Excel Import / Export Tests (AERMOD View Style)
# =============================================================================
def test_source_excel_export_and_import_roundtrip(tmp_path: Path):
    """Verify round-trip Excel export and import of emission sources with all parameters."""
    sources_data = {
        "crs": "EPSG:32643",
        "POINT": [
            {
                "source_id": "STACK_01",
                "src_group": "CHP",
                "x": 650000.0,
                "y": 2500000.0,
                "emis_rate": 15.0,
                "release_h": 50.0,
                "temp_k": 425.0,
                "exit_vel": 18.0,
                "diam_m": 2.2,
                "base_elev": 15.0,
            }
        ],
        "LINE": [
            {
                "source_id": "ROAD_HAUL",
                "src_group": "HAUL_RD",
                "x_start": 650100.0,
                "y_start": 2500100.0,
                "x_end": 650900.0,
                "y_end": 2500600.0,
                "emis_rate": 3.5,
                "release_h": 2.0,
                "init_sy": 6.0,
                "init_sz": 1.5,
                "width_m": 14.0,
                "base_elev": 12.0,
            }
        ],
        "AREAPOLY": [
            {
                "source_id": "STOCKPILE_COAL",
                "src_group": "MINING",
                "vertices": [
                    (649500.0, 2499500.0),
                    (649900.0, 2499500.0),
                    (649900.0, 2499900.0),
                    (649500.0, 2499900.0),
                ],
                "emis_rate": 2.0,
                "release_h": 0.0,
                "init_sz": 1.0,
                "base_elev": 10.0,
            }
        ],
        "OPENPIT": [
            {
                "source_id": "PIT_NORTH",
                "src_group": "MINING",
                "x": 651200.0,
                "y": 2501200.0,
                "x_dimension": 300.0,
                "y_dimension": 200.0,
                "pit_depth": 35.0,
                "emis_rate": 9.0,
                "release_h": 0.0,
                "base_elev": 8.0,
            }
        ],
    }

    out_xlsx = tmp_path / "sources_template.xlsx"
    export_sources_to_excel(sources_data, out_xlsx)

    assert out_xlsx.is_file()

    # Verify sheet names
    excel_file = pd.ExcelFile(out_xlsx, engine="openpyxl")
    assert "PROJECT_INFO" in excel_file.sheet_names
    assert "POINT" in excel_file.sheet_names
    assert "LINE" in excel_file.sheet_names
    assert "AREAPOLY" in excel_file.sheet_names
    assert "OPENPIT" in excel_file.sheet_names

    # Import back and verify integrity
    imported = import_sources_from_excel(out_xlsx)
    assert imported["crs"] == "EPSG:32643"
    assert len(imported["POINT"]) == 1
    assert len(imported["LINE"]) == 1
    assert len(imported["AREAPOLY"]) == 1
    assert len(imported["OPENPIT"]) == 1

    pt = imported["POINT"][0]
    assert pt["source_id"] == "STACK_01"
    assert pt["src_group"] == "CHP"
    assert pt["x"] == 650000.0
    assert pt["y"] == 2500000.0
    assert pt["emis_rate"] == 15.0
    assert pt["release_h"] == 50.0

    ln = imported["LINE"][0]
    assert ln["source_id"] == "ROAD_HAUL"
    assert ln["src_group"] == "HAUL_RD"
    assert ln["x_start"] == 650100.0
    assert ln["width_m"] == 14.0

    ar = imported["AREAPOLY"][0]
    assert ar["source_id"] == "STOCKPILE_COAL"
    assert ar["src_group"] == "MINING"
    assert len(ar["vertices"]) == 4

    pit = imported["OPENPIT"][0]
    assert pit["source_id"] == "PIT_NORTH"
    assert pit["src_group"] == "MINING"
    assert pit["pit_depth"] == 35.0


# =============================================================================
# 4. Pre-Run Validation Tests
# =============================================================================
def test_validate_aermod_pre_run_catches_invalid_inputs(tmp_path: Path):
    """Verify that validate_aermod_pre_run catches invalid heights, rates, and diameters."""
    sfc_dummy = tmp_path / "valid.sfc"
    pfl_dummy = tmp_path / "valid.pfl"
    sfc_dummy.write_text("DUMMY SFC DATA")
    pfl_dummy.write_text("DUMMY PFL DATA")

    # 1. Invalid sources: negative emission, zero release height, zero diameter
    bad_sources = {
        "crs": "EPSG:32633",
        "POINT": [
            {
                "source_id": "P_BAD_RATE",
                "x": 500000.0,
                "y": 4000000.0,
                "emis_rate": -5.0,  # Negative emission rate
                "release_h": 20.0,
                "diam_m": 1.0,
            },
            {
                "source_id": "P_ZERO_HEIGHT",
                "x": 500100.0,
                "y": 4000100.0,
                "emis_rate": 2.0,
                "release_h": -10.0, # Negative height
                "diam_m": 1.0,
            },
        ],
    }

    is_valid, errors, warnings = validate_aermod_pre_run(
        sources_data=bad_sources,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
    )

    # Note: schema.validate_attributes clamps negative release_h to >= 0.1,
    # but negative emission rate is directly flagged as an error:
    assert any("negative" in err.lower() for err in errors)

    # 2. Test missing or empty met file checks
    missing_sfc = tmp_path / "nonexistent.sfc"
    empty_pfl = tmp_path / "empty.pfl"
    empty_pfl.write_text("")

    is_valid_met, met_errors, _ = validate_aermod_pre_run(
        sources_data={"POINT": [{"source_id": "P1", "x": 100, "y": 100}]},
        sfc_path=missing_sfc,
        pfl_path=empty_pfl,
    )
    assert is_valid_met is False
    assert any("Surface met file (.sfc) not found" in err for err in met_errors)
    assert any("Profile met file (.pfl) is empty" in err for err in met_errors)


# =============================================================================
# 5. AERMOD Runner & Input Deck Tests
# =============================================================================
def test_aermod_runner_generate_inp():
    """Verify that pyaermod generates a valid 5-pathway .inp deck with per-group plotfiles."""
    sources_dict = {
        "crs": "EPSG:32633",
        "POINT": [
            {
                "source_id": "P_BOILER",
                "src_group": "CHP",
                "x": 500000.0,
                "y": 4000000.0,
                "emis_rate": 15.0,
                "release_h": 40.0,
                "temp_k": 430.0,
                "exit_vel": 18.0,
                "diam_m": 2.5,
                "base_elev": 10.0,
            }
        ],
        "LINE": [
            {
                "source_id": "L_ROAD",
                "src_group": "HAUL_RD",
                "x_start": 500100.0,
                "y_start": 4000100.0,
                "x_end": 500600.0,
                "y_end": 4000600.0,
                "emis_rate": 5.0,
                "release_h": 1.5,
                "init_sy": 5.0,
                "init_sz": 1.2,
                "width_m": 12.0,
                "base_elev": 5.0,
            }
        ],
        "AREAPOLY": [
            {
                "source_id": "A_STOCKPILE",
                "src_group": "MINING",
                "vertices": [
                    (499500.0, 3999500.0),
                    (499800.0, 3999500.0),
                    (499800.0, 3999800.0),
                    (499500.0, 3999800.0),
                ],
                "emis_rate": 3.0,
                "release_h": 0.0,
                "init_sz": 1.0,
                "base_elev": 0.0,
            }
        ],
        "OPENPIT": [
            {
                "source_id": "PIT_MINE",
                "src_group": "MINING",
                "x": 500800.0,
                "y": 4000800.0,
                "x_dimension": 200.0,
                "y_dimension": 150.0,
                "pit_depth": 20.0,
                "emis_rate": 8.0,
                "base_elev": 0.0,
            }
        ],
    }

    inp_text = generate_aermod_inp(
        sources_data=sources_dict,
        sfc_filename="site.sfc",
        pfl_filename="site.pfl",
        pollutant="PM10",
        avg_time=24,
        grid_spacing=100.0,
        grid_radius=1000.0,
        start_year=2024,
    )

    assert "DFAULT" in inp_text
    assert "ELEV" in inp_text

    # 1. Assert all 5 AERMOD pathways are present
    assert "CO STARTING" in inp_text and "CO FINISHED" in inp_text
    assert "SO STARTING" in inp_text and "SO FINISHED" in inp_text
    assert "RE STARTING" in inp_text and "RE FINISHED" in inp_text
    assert "ME STARTING" in inp_text and "ME FINISHED" in inp_text
    assert "OU STARTING" in inp_text and "OU FINISHED" in inp_text

    # 2. Assert all 4 source types were rendered
    assert "LOCATION  P_BOILER POINT" in inp_text
    assert "LOCATION  L_ROAD   LINE" in inp_text
    assert "LOCATION  A_STOCKPILE AREAPOLY" in inp_text
    assert "LOCATION  PIT_MINE OPENPIT" in inp_text

    # 3. Assert Meteorology and Output pathways with Source Groups
    assert "SURFFILE  site.sfc" in inp_text
    assert "PROFFILE  site.pfl" in inp_text
    assert "PLOTFILE  24  ALL  FIRST  aermod_ALL.plt" in inp_text
    assert "SRCGROUP  CHP" in inp_text
    assert "SRCGROUP  HAUL_RD" in inp_text
    assert "SRCGROUP  MINING" in inp_text
    assert "PLOTFILE  24  CHP  FIRST  aermod_CHP.plt" in inp_text
    assert "PLOTFILE  24  HAUL_RD  FIRST  aermod_HAUL_RD.plt" in inp_text
    assert "PLOTFILE  24  MINING  FIRST  aermod_MINING.plt" in inp_text


def test_aermod_runner_plotfile_parsing_to_csv_and_geojson(tmp_path: Path):
    """Verify synthetic Fortran-formatted .PLT is parsed via pyaermod.read_plotfile to CSV and GeoJSON."""
    plt_content = '* AERMOD ( 26135): Synthetic Plotfile Test\n* MODELING OPTIONS USED: RegDFAULT CONC FLAT\n* PLOT FILE OF HIGH  1ST HIGH 24-HR VALUES FOR SOURCE GROUP: ALL\n* FORMAT: (3(1X,F13.5),3(1X,F8.2),2X,A6,2X,A8,2X,A5,1X,A8,2X,A8)\n*   X            Y        AVERAGE CONC    ZELEV   ZHILL   ZFLAG    AVE    GRP       RANK    NET ID    DATE(CONC)\n  499000.00000 3999000.00000       2.50000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  500000.00000 3999000.00000      12.00000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  501000.00000 3999000.00000       3.50000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  499000.00000 4000000.00000       8.00000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  500000.00000 4000000.00000      45.00000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  501000.00000 4000000.00000      10.50000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  499000.00000 4001000.00000       1.80000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  500000.00000 4001000.00000       9.20000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n  501000.00000 4001000.00000       2.10000     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     24010124\n'
    plt_file = tmp_path / "aermod_ALL.plt"
    plt_file.write_text(plt_content)
    csv_file = tmp_path / "results_ALL.csv"
    geojson_file = tmp_path / "contours_ALL.geojson"
    parse_plotfile_to_csv_and_geojson(
        plt_path=plt_file, csv_out_path=csv_file, geojson_out_path=geojson_file,
        crs_name="EPSG:32633", group_name="ALL",
    )
    df_res = pd.read_csv(csv_file)
    assert list(df_res.columns) == ["x", "y", "max_conc", "rank", "date"]
    assert len(df_res) == 9
    assert df_res["max_conc"].max() == pytest.approx(45.0)
    gj = json.loads(geojson_file.read_text(encoding="utf-8"))
    assert gj["type"] == "FeatureCollection"
    assert gj["crs"]["properties"]["name"] == "EPSG:32633"
    assert len(gj["features"]) > 0

def test_run_multi_pollutant_pipeline_batch_directory_structure(tmp_path: Path):
    """Verify multi-pollutant batch creates clean pollutant subdirectories with missing binary handled strictly."""
    sfc_dummy = _write_synthetic_sfc(tmp_path / "test.sfc", 2024)
    pfl_dummy = tmp_path / "test.pfl"
    pfl_dummy.write_text("DUMMY PFL DATA")

    empty_bin_dir = tmp_path / "bin"
    empty_bin_dir.mkdir()

    base_out = tmp_path / "multi_run"
    batch_result = run_multi_pollutant_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=base_out,
        bin_dir=empty_bin_dir,
        pollutants=["PM10", "PM2.5", "SO2", "NOx"],
        avg_time=24,
        terrain_type="FLAT",
    )
    assert batch_result["ok"] is False
    assert len(batch_result["runs"]) == 4
    for pol in ["PM10", "PM2.5", "SO2", "NOX"]:
        assert (base_out / pol).is_dir()
        assert any("not found" in e.lower() for e in batch_result["runs"][pol]["errors"])

def test_run_aermod_pipeline_graceful_missing_binary(tmp_path: Path):
    """Verify run_aermod_pipeline reports missing aermod executable strictly in user-selected bin_dir."""
    sfc_dummy = _write_synthetic_sfc(tmp_path / "test.sfc", 2024)
    pfl_dummy = tmp_path / "test.pfl"
    pfl_dummy.write_text("DUMMY PFL")

    empty_bin_dir = tmp_path / "no_bin"
    empty_bin_dir.mkdir()

    status = run_aermod_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=tmp_path / "run",
        bin_dir=empty_bin_dir,
        pollutant="PM10",
        avg_time=24,
        terrain_type="FLAT",
    )
    assert status["ok"] is False
    assert any("aermod.exe" in err for err in status["errors"])

def test_dockwidget_import_with_stubbed_qgis():
    """Item 1: Verify dockwidget.py loads without NameError: name 'List' is not defined."""
    import sys
    import importlib
    from unittest.mock import MagicMock

    modules_to_mock = [
        "qgis", "qgis.PyQt", "qgis.PyQt.QtWidgets", "qgis.PyQt.QtCore",
        "qgis.PyQt.QtGui", "qgis.core", "qgis.gui", "PyQt5",
        "PyQt5.QtWidgets", "PyQt5.QtCore", "PyQt5.QtGui"
    ]
    saved = {m: sys.modules.get(m) for m in modules_to_mock}
    for m in modules_to_mock:
        sys.modules[m] = MagicMock()

    try:
        import aermod_qgis.dockwidget as dw
        importlib.reload(dw)
        assert hasattr(dw, "AermodDockWidget")
    finally:
        for m, orig in saved.items():
            if orig is None:
                sys.modules.pop(m, None)
            else:
                sys.modules[m] = orig


def test_emission_units_area_normalization():
    """Item 2, 3, 4: Verify area-normalization, road width, and SW pit coordinates in AERMOD deck."""
    # 1. AREAPOLY: 200m x 100m = 20,000 m2. Total 2.0 g/s -> 0.000100 g/(s·m2)
    # 2. LINE: (1000, 1000) to (1500, 1000) length=500m, width=10m -> Area=5000 m2.
    #    Total 5.0 g/s -> 0.001000 g/(s·m2). Road width must be 10.0 m.
    # 3. OPENPIT: center (1000, 2000), 250m x 200m -> Area=50,000 m2.
    #    Total 10.0 g/s -> 0.000200 g/(s·m2). SW corner = (1000 - 125, 2000 - 100) = (875, 1900).
    sources = {
        "AREAPOLY": [{
            "source_id": "PILE_1",
            "src_group": "STORAGE",
            "emis_rate": 2.0,
            "release_h": 5.0,
            "init_sz": 1.5,
            "base_elev": 10.0,
            "polygon": [
                [1000.0, 1000.0],
                [1200.0, 1000.0],
                [1200.0, 1100.0],
                [1000.0, 1100.0],
                [1000.0, 1000.0],
            ]
        }],
        "LINE": [{
            "source_id": "ROAD_1",
            "src_group": "HAUL_RD",
            "emis_rate": 5.0,
            "release_h": 2.0,
            "width_m": 10.0,
            "init_sz": 1.0,
            "base_elev": 5.0,
            "coordinates": [
                [1000.0, 1000.0],
                [1500.0, 1000.0],
            ]
        }],
        "OPENPIT": [{
            "source_id": "PIT_1",
            "src_group": "MINING",
            "emis_rate": 10.0,
            "release_h": 0.0,
            "pit_depth": 35.0,
            "base_elev": 250.0,
            "polygon": [
                [875.0, 1900.0],
                [1125.0, 1900.0],
                [1125.0, 2100.0],
                [875.0, 2100.0],
                [875.0, 1900.0],
            ]
        }],
    }

    content = generate_aermod_inp(
        sources_data=sources,
        sfc_filename="site.sfc",
        pfl_filename="site.pfl",
        pollutant="PM10",
        start_year=2024,
    )

    # Verify AREAPOLY: rate 0.000100 g/(s·m2) (not 2.0!)
    assert "PILE_1" in content
    assert "0.000100" in content or "1.000000E-04" in content or "1.0000E-04" in content

    # Verify LINE: rate 0.001000 g/(s·m2) (not 5.0!) and roadway width 10.0
    assert "ROAD_1" in content
    assert "0.001000" in content or "1.000000E-03" in content or "1.0000E-03" in content

    # Verify OPENPIT: rate 0.000200 g/(s·m2) and SW corner coordinates (875.0, 1900.0)
    assert "PIT_1" in content
    assert "0.000200" in content or "2.000000E-04" in content or "2.0000E-04" in content
    assert "875" in content and "1900" in content


def test_pollutant_specific_emission_rates():
    """Item 5: Verify pollutant-specific emission rates override general rate and fall back gracefully."""
    # 1. Unit helper verification: negative rate is preserved so validator catches it
    attrs = {
        "emis_rate": 10.0,
        "emis_pm10": 2.5,
        "emis_pm25": 1.2,
        "emis_so2": -1.0,  # Negative -> preserved, NOT silently replaced by emis_rate
        "emis_nox": 8.0,
    }
    assert get_effective_emission_rate(attrs, "PM10") == 2.5
    assert get_effective_emission_rate(attrs, "PM2.5") == 1.2
    assert get_effective_emission_rate(attrs, "PM25") == 1.2
    assert get_effective_emission_rate(attrs, "SO2") == -1.0  # Preserves negative
    assert get_effective_emission_rate(attrs, "NOX") == 8.0

    # Do NOT fall back to general emis_rate when ANY pollutant-specific rate is populated!
    attrs_mixed = {"emis_rate": 10.0, "emis_pm10": 2.5}
    assert get_effective_emission_rate(attrs_mixed, "SO2") is None
    assert get_effective_emission_rate(attrs_mixed, "PM2.5") is None

    # Fallback to general emis_rate only when ALL pollutant-specific columns are blank
    attrs_gen_only = {"emis_rate": 10.0}
    assert get_effective_emission_rate(attrs_gen_only, "SO2") == 10.0

    # Returns None when neither pollutant rate nor general emis_rate is defined
    attrs_none = {"emis_pm10": 2.5}
    assert get_effective_emission_rate(attrs_none, "SO2") is None

    # 2. Deck generation verification with pollutant-specific rate
    sources = {
        "POINT": [{
            "source_id": "STACK_1",
            "src_group": "CHP",
            "emis_rate": 10.0,
            "emis_pm10": 2.5,
            "emis_so2": 15.0,
            "release_h": 30.0,
            "temp_k": 400.0,
            "exit_vel": 12.0,
            "diam_m": 1.5,
            "base_elev": 0.0,
            "x": 100.0,
            "y": 200.0,
        }]
    }

    # PM10 run should write 2.5 g/s
    content_pm10 = generate_aermod_inp(sources, "site.sfc", "site.pfl", pollutant="PM10", start_year=2024)
    assert "2.5" in content_pm10

    # SO2 run should write 15.0 g/s
    content_so2 = generate_aermod_inp(sources, "site.sfc", "site.pfl", pollutant="SO2", start_year=2024)
    assert "15.0" in content_so2


def test_dem_fallback_to_flat_when_aermap_absent(tmp_path: Path):
    """Rule 2.4: ELEVATED terrain without DEM/AERMAP/UTM stops (never falls back silently to FLAT)."""
    sfc_dummy = _write_synthetic_sfc(tmp_path / "test.sfc", 2024)
    pfl_dummy = tmp_path / "test.pfl"
    dem_dummy = tmp_path / "dem.tif"
    pfl_dummy.write_text("DUMMY PFL")
    dem_dummy.write_text("DUMMY DEM")

    utm_sources = {
        "crs": "EPSG:32644",
        "POINT": [{"source_id": "P1", "x": 500000.0, "y": 2300000.0, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}],
    }

    # 1. ELEVATED + DEM + missing aermap.exe -> refuses silent fallback
    res_no_aermap = run_aermod_pipeline(
        sources_geojson_dict=utm_sources, sfc_path=sfc_dummy, pfl_path=pfl_dummy,
        dem_path=dem_dummy, output_dir=tmp_path / "elev_run1", bin_dir=tmp_path / "no_bin",
        terrain_type="ELEVATED",
    )
    assert res_no_aermap["ok"] is False
    assert any("aermap" in e.lower() and "refusing to fall back" in e.lower() for e in res_no_aermap["errors"])

    # 2. ELEVATED + no DEM -> refuses
    res_no_dem = run_aermod_pipeline(
        sources_geojson_dict=utm_sources, sfc_path=sfc_dummy, pfl_path=pfl_dummy,
        dem_path=None, output_dir=tmp_path / "elev_run2", bin_dir=tmp_path / "no_bin",
        terrain_type="ELEVATED",
    )
    assert res_no_dem["ok"] is False
    assert any("requires a dem" in e.lower() for e in res_no_dem["errors"])

    # 3. FLAT + DEM -> stops to avoid ambiguity
    res_flat_dem = run_aermod_pipeline(
        sources_geojson_dict=utm_sources, sfc_path=sfc_dummy, pfl_path=pfl_dummy,
        dem_path=dem_dummy, output_dir=tmp_path / "flat_dem", bin_dir=tmp_path / "no_bin",
        terrain_type="FLAT",
    )
    assert res_flat_dem["ok"] is False
    assert any("ambiguity" in e.lower() for e in res_flat_dem["errors"])

def test_false_success_prevention(tmp_path: Path):
    """Verify AERMOD exiting with code 0 after a fatal error is treated as FAILED via pyaermod."""
    import os, sys
    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_body = (
        "import pathlib\n"
        "text = (\n"
        "    ' *** Message Summary : AERMOD Model Execution ***\\n'\n"
        "    ' MX E480      97         MAIN: Less than 1yr for ANNUAL Ave\\n'\n"
        "    ' A Total of     1 Fatal Error Message(s)\\n'\n"
        "    ' *** AERMOD Finishes UN-successfully ***\\n'\n"
        ")\n"
        "pathlib.Path('aermod.out').write_text(text, encoding='latin-1')\n"
        "raise SystemExit(0)\n"
    )
    fatal_py = tmp_path / "fake_fatal.py"
    fatal_py.write_text(fake_body, encoding="utf-8")
    fake_exe = fake_bin / "aermod"
    fake_exe.write_text(f"#!/bin/sh\nexec {sys.executable} {fatal_py}\n", encoding="utf-8")
    fake_exe.chmod(0o755)
    sfc_dummy = _write_synthetic_sfc(tmp_path / "test.sfc", 2024)
    pfl_dummy = tmp_path / "test.pfl"
    pfl_dummy.write_text("DUMMY PFL")
    res = run_aermod_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_path=sfc_dummy, pfl_path=pfl_dummy, dem_path=None,
        output_dir=tmp_path / "run_fail", bin_dir=fake_bin, terrain_type="FLAT",
    )
    assert res["ok"] is False
    assert res["aermod_result"]["return_code"] == 0
    assert res["aermod_result"]["fatal_count"] == 1
    assert any("E480" in err for err in res["errors"])

def test_no_invented_sources_and_sample_rows_not_reimported(tmp_path: Path):
    """Item 8: Verify empty source inventory fails validation and sample rows are not imported."""
    # 1. Empty inventory fails pre-run check
    is_valid, errors, warnings = validate_aermod_pre_run(
        sources_data={},
        sfc_path=tmp_path / "dummy.sfc",
        pfl_path=tmp_path / "dummy.pfl",
    )
    assert is_valid is False
    assert any("No emission sources provided" in e for e in errors)

    # 2. Export empty layers without sample rows
    xlsx_path = tmp_path / "clean_empty.xlsx"
    export_sources_to_excel({}, xlsx_path, include_samples_if_empty=False)
    imported = import_sources_from_excel(xlsx_path)
    assert len(imported["POINT"]) == 0
    assert len(imported["LINE"]) == 0
    assert len(imported["AREAPOLY"]) == 0
    assert len(imported["OPENPIT"]) == 0








def test_pipeline_does_not_delete_user_files(tmp_path: Path):
    """Verify that user files (e.g. mine_boundary.geojson, baseline_aaq.csv) are NEVER deleted."""
    out_dir = tmp_path / "run_folder"
    out_dir.mkdir()

    # Create user files in the output directory
    user_csv = out_dir / "baseline_aaq.csv"
    user_geojson = out_dir / "mine_boundary.geojson"
    user_csv.write_text("site,pm10,so2\nA,45,12\n")
    user_geojson.write_text('{"type": "FeatureCollection", "features": []}')

    sfc_dummy = tmp_path / "site.sfc"
    pfl_dummy = tmp_path / "site.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    # 1. Run pipeline where validation fails (e.g. negative rate)
    bad_sources = {
        "POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": -5.0}]
    }
    res_fail = run_aermod_pipeline(
        sources_geojson_dict=bad_sources,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=out_dir,
        bin_dir=tmp_path / "bin",
    )
    assert res_fail["ok"] is False
    assert user_csv.is_file(), "User CSV was deleted during failed validation!"
    assert user_geojson.is_file(), "User GeoJSON was deleted during failed validation!"

    # 2. Run pipeline where validation passes but binary is missing
    valid_sources = {
        "POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0}]
    }
    res_valid = run_aermod_pipeline(
        sources_geojson_dict=valid_sources,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=out_dir,
        bin_dir=tmp_path / "bin",
    )
    assert res_valid["ok"] is False
    assert user_csv.is_file(), "User CSV was deleted during pipeline execution!"
    assert user_geojson.is_file(), "User GeoJSON was deleted during pipeline execution!"




def test_blank_and_negative_emission_rates_fail_pre_run(tmp_path: Path):
    """Verify blank emission rates and negative rates fail pre-run validation."""
    sfc_dummy = tmp_path / "test.sfc"
    pfl_dummy = tmp_path / "test.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    # 1. Stack with only PM10 filled in; when modeling SO2, it must fail because SO2 rate is blank!
    src_pm10_only = {
        "POINT": [{
            "source_id": "STACK_PM_ONLY",
            "x": 100.0,
            "y": 200.0,
            "emis_pm10": 2.5,
        }]
    }
    is_valid_so2, errs_so2, _ = validate_aermod_pre_run(
        sources_data=src_pm10_only,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        pollutant="SO2",
    )
    assert is_valid_so2 is False
    assert any("blank" in e.lower() and "so2" in e.lower() for e in errs_so2)

    # 2. Source with negative pollutant rate (-5.0 g/s)
    src_negative = {
        "POINT": [{
            "source_id": "STACK_NEG",
            "x": 100.0,
            "y": 200.0,
            "emis_rate": 10.0,
            "emis_so2": -5.0,  # Negative SO2 rate must NOT fall back to emis_rate
        }]
    }
    is_valid_neg, errs_neg, _ = validate_aermod_pre_run(
        sources_data=src_negative,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        pollutant="SO2",
    )
    assert is_valid_neg is False
    assert any("negative" in e.lower() and "-5" in e for e in errs_neg)


def test_geographic_crs_blocked_epsg4269_and_crs84(tmp_path: Path):
    """Verify all angular degree CRSs (EPSG:4269, CRS84, EPSG:4326) are blocked by pre-run check."""
    sfc_dummy = tmp_path / "test.sfc"
    pfl_dummy = tmp_path / "test.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    for bad_crs in ["EPSG:4269", "CRS84", "OGC:CRS84", "EPSG:4326"]:
        srcs = {
            "crs": bad_crs,
            "POINT": [{"source_id": "P1", "x": 78.5, "y": 21.2, "emis_rate": 1.0}],
        }
        is_valid, errors, _ = validate_aermod_pre_run(
            sources_data=srcs,
            sfc_path=sfc_dummy,
            pfl_path=pfl_dummy,
            pollutant="PM10",
        )
        assert is_valid is False
        assert any("geographic" in e.lower() or "degree" in e.lower() for e in errors), f"Failed for CRS: {bad_crs}"


def test_excel_import_warns_on_blank_source_id(tmp_path: Path):
    """Verify that rows with missing source_id are skipped with explicit warnings."""
    df_pts = pd.DataFrame([
        {"source_id": "P1", "x": 100.0, "y": 200.0, "emis_rate": 2.0, "release_h": 20.0},
        {"source_id": "", "x": 150.0, "y": 250.0, "emis_rate": 3.0, "release_h": 25.0},  # Blank source_id
        {"source_id": "P3", "x": 200.0, "y": 300.0, "emis_rate": 4.0, "release_h": 30.0},
    ])
    xlsx_path = tmp_path / "test_sources.xlsx"
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        df_pts.to_excel(writer, sheet_name="POINT", index=False)

    warnings = []
    imported = import_sources_from_excel(xlsx_path, warnings=warnings)
    assert len(imported["POINT"]) == 2
    assert imported["POINT"][0]["source_id"] == "P1"
    assert imported["POINT"][1]["source_id"] == "P3"
    assert len(warnings) >= 1
    assert any("blank 'source_id'" in w for w in warnings)


def test_roundtrip_all_geometries_and_attributes(tmp_path: Path):
    """Verify Excel export and import round-trip preserves multi-vertex geometries and all attributes."""
    bent_road_vertices = [
        (500100.0, 4000100.0),
        (500300.0, 4000250.0),
        (500450.0, 4000400.0),
        (500600.0, 4000600.0),
    ]
    poly_vertices = [
        (499500.0, 3999500.0),
        (499800.0, 3999500.0),
        (499800.0, 3999800.0),
        (499500.0, 3999800.0),
    ]
    pit_vertices = [
        (500800.0, 4000800.0),
        (501000.0, 4000800.0),
        (501000.0, 4001000.0),
        (500800.0, 4001000.0),
    ]
    original_sources = {
        "crs": "EPSG:32644",
        "POINT": [{
            "source_id": "P_MAIN",
            "src_group": "PLANT",
            "x": 500200.0,
            "y": 4000200.0,
            "emis_rate": 12.5,
            "emis_pm10": 10.0,
            "emis_pm25": 4.5,
            "emis_so2": 8.0,
            "emis_nox": 15.0,
            "release_h": 45.0,
            "temp_k": 420.0,
            "exit_vel": 19.5,
            "diam_m": 2.2,
            "base_elev": 15.0,
        }],
        "LINE": [{
            "source_id": "L_BENT_ROAD",
            "src_group": "HAUL",
            "vertices": bent_road_vertices,
            "x_start": 500100.0,
            "y_start": 4000100.0,
            "x_end": 500600.0,
            "y_end": 4000600.0,
            "emis_rate": 3.5,
            "release_h": 1.5,
            "init_sy": 6.0,
            "init_sz": 1.2,
            "width_m": 14.0,
            "base_elev": 5.0,
        }],
        "AREAPOLY": [{
            "source_id": "A_DUMP",
            "src_group": "MINING",
            "vertices": poly_vertices,
            "emis_rate": 2.8,
            "release_h": 2.0,
            "init_sz": 1.5,
            "base_elev": 8.0,
        }],
        "OPENPIT": [{
            "source_id": "PIT_NORTH",
            "src_group": "MINING",
            "x": 500800.0,
            "y": 4000800.0,
            "x_dimension": 200.0,
            "y_dimension": 200.0,
            "pit_depth": 30.0,
            "emis_rate": 7.0,
            "release_h": 0.0,
            "base_elev": 10.0,
            "vertices": pit_vertices,
        }],
    }

    xlsx_path = tmp_path / "roundtrip_test.xlsx"
    export_sources_to_excel(original_sources, xlsx_path)
    assert xlsx_path.is_file()

    warnings = []
    imported = import_sources_from_excel(xlsx_path, strict=True, warnings=warnings)
    assert len(warnings) == 0

    # 1. Check CRS
    assert imported["crs"] == "EPSG:32644"

    # 2. Check POINT
    assert len(imported["POINT"]) == 1
    pt = imported["POINT"][0]
    assert pt["source_id"] == "P_MAIN"
    assert pt["src_group"] == "PLANT"
    assert pt["x"] == 500200.0
    assert pt["y"] == 4000200.0
    assert pt["emis_rate"] == 12.5
    assert pt["emis_pm10"] == 10.0
    assert pt["emis_pm25"] == 4.5
    assert pt["emis_so2"] == 8.0
    assert pt["emis_nox"] == 15.0
    assert pt["release_h"] == 45.0
    assert pt["diam_m"] == 2.2

    # 3. Check LINE: multi-vertex preservation
    assert len(imported["LINE"]) == 1
    line = imported["LINE"][0]
    assert line["source_id"] == "L_BENT_ROAD"
    assert line["src_group"] == "HAUL"
    assert "vertices" in line
    assert len(line["vertices"]) == 4
    for orig_v, imp_v in zip(bent_road_vertices, line["vertices"]):
        assert pytest.approx(orig_v[0], abs=0.01) == imp_v[0]
        assert pytest.approx(orig_v[1], abs=0.01) == imp_v[1]
    assert pytest.approx(line["x_start"], abs=0.01) == 500100.0
    assert pytest.approx(line["y_start"], abs=0.01) == 4000100.0
    assert pytest.approx(line["x_end"], abs=0.01) == 500600.0
    assert pytest.approx(line["y_end"], abs=0.01) == 4000600.0
    assert line["width_m"] == 14.0

    # 4. Check AREAPOLY: vertices
    assert len(imported["AREAPOLY"]) == 1
    poly = imported["AREAPOLY"][0]
    assert poly["source_id"] == "A_DUMP"
    assert len(poly["vertices"]) == 4
    for orig_v, imp_v in zip(poly_vertices, poly["vertices"]):
        assert pytest.approx(orig_v[0], abs=0.01) == imp_v[0]
        assert pytest.approx(orig_v[1], abs=0.01) == imp_v[1]

    # 5. Check OPENPIT: coordinates & dimensions
    assert len(imported["OPENPIT"]) == 1
    pit = imported["OPENPIT"][0]
    assert pit["source_id"] == "PIT_NORTH"
    assert pit["x"] == 500800.0
    assert pit["y"] == 4000800.0
    assert pit["x_dimension"] == 200.0
    assert pit["y_dimension"] == 200.0
    assert pit["pit_depth"] == 30.0


def test_plotfile_format_and_contour_generation(tmp_path: Path):
    """Verify synthetic Fortran-formatted plotfile parses cleanly via pyaermod.read_plotfile."""
    epa_plt = '* AERMOD ( 26135): SYNTHETIC PLOTFILE SAMPLE\n* MODELING OPTIONS USED: RegDFAULT CONC FLAT\n* PLOT FILE OF HIGH  1ST HIGH 24-HR VALUES FOR SOURCE GROUP: ALL\n* FORMAT: (3(1X,F13.5),3(1X,F8.2),2X,A6,2X,A8,2X,A5,1X,A8,2X,A8)\n*   X            Y        AVERAGE CONC    ZELEV   ZHILL   ZFLAG    AVE    GRP       RANK    NET ID    DATE(CONC)\n     100.00000     100.00000       5.12345     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     25010124\n     200.00000     100.00000      12.67890     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     25010124\n     100.00000     200.00000      25.43210     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     25010124\n     200.00000     200.00000       8.90123     0.00     0.00     0.00  24-HR   ALL       1ST   GRID1     25010124\n'
    plt_file = tmp_path / "synthetic_sample.plt"
    plt_file.write_text(epa_plt)
    csv_file = tmp_path / "synthetic_results.csv"
    geojson_file = tmp_path / "synthetic_contours.geojson"
    parse_plotfile_to_csv_and_geojson(
        plt_path=plt_file, csv_out_path=csv_file, geojson_out_path=geojson_file,
        crs_name="EPSG:32633", group_name="ALL",
    )
    df = pd.read_csv(csv_file)
    assert len(df) == 4
    assert df["max_conc"].max() == pytest.approx(25.43210)
    assert df["x"].min() == pytest.approx(100.0)
    geo = json.loads(geojson_file.read_text(encoding="utf-8"))
    assert geo["type"] == "FeatureCollection"
    assert len(geo["features"]) >= 1

def test_unreadable_values_raise_error():
    """Verify that unreadable or unit-suffixed values like '35 m' or '150 C' raise clear ValueError."""
    with pytest.raises(ValueError, match=r"Invalid float value '35 m' for field 'release_h'"):
        validate_attributes("POINT", {"source_id": "P1", "release_h": "35 m"})

    with pytest.raises(ValueError, match=r"Invalid float value '150 C' for field 'temp_k'"):
        validate_attributes("POINT", {"source_id": "P1", "temp_k": "150 C"})

    with pytest.raises(ValueError, match=r"Invalid float value '18 m/s' for field 'exit_vel'"):
        validate_attributes("POINT", {"source_id": "P1", "exit_vel": "18 m/s"})

    with pytest.raises(ValueError, match=r"Invalid float value '12 meters' for field 'width_m'"):
        validate_attributes("LINE", {"source_id": "L1", "width_m": "12 meters"})


def test_feet_crs_blocked_epsg2263(tmp_path: Path):
    """Verify non-metric coordinate systems in feet (EPSG:2263) are rejected with clear message."""
    sfc_dummy = tmp_path / "test.sfc"
    pfl_dummy = tmp_path / "test.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    srcs_feet = {
        "crs": "EPSG:2263",  # NAD83 / New York Long Island (ftUS)
        "POINT": [{"source_id": "P1", "x": 1000000.0, "y": 200000.0, "emis_rate": 2.0}],
    }
    is_valid, errors, _ = validate_aermod_pre_run(
        sources_data=srcs_feet,
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        pollutant="PM10",
    )
    assert is_valid is False
    assert any("metric" in e.lower() or "feet" in e.lower() or "foot" in e.lower() for e in errors)




def test_pre_run_check_validates_all_pollutants(tmp_path: Path):
    """Verify pre-run validation validates every selected pollutant in multi-pollutant setup."""
    sfc_dummy = tmp_path / "site.sfc"
    pfl_dummy = tmp_path / "site.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    sources = {
        "POINT": [{
            "source_id": "STACK_1",
            "x": 100.0,
            "y": 100.0,
            "release_h": 35.0,
            "temp_k": 400.0,
            "exit_vel": 12.0,
            "diam_m": 2.0,
            "emis_rate": None,
            "emis_pm10": 4.0,
            "emis_so2": None,  # Missing SO2
        }]
    }
    # Validate PM10 -> Valid
    ok_pm10, err_pm10, _ = validate_aermod_pre_run(sources, sfc_dummy, pfl_dummy, pollutant="PM10")
    assert ok_pm10 is True

    # Validate SO2 -> Invalid
    ok_so2, err_so2, _ = validate_aermod_pre_run(sources, sfc_dummy, pfl_dummy, pollutant="SO2")
    assert ok_so2 is False
    assert any("so2" in e.lower() for e in err_so2)




def test_qgis_null_handled_as_blank():
    """Verify that QGIS NULL string values ('NULL', '<NULL>') and unpopulated fields
    are treated as blank rather than crashing with ValueError: Invalid float value 'NULL'.
    """
    raw_pt = {
        "source_id": "P_NULL",
        "emis_rate": "NULL",
        "emis_pm10": "<NULL>",
        "emis_so2": "NONE",
        "emis_nox": "nan",
        "release_h": "NULL",
        "diam_m": 2.0,
    }
    validated = validate_attributes("POINT", raw_pt)
    assert validated["source_id"] == "P_NULL"
    assert validated["emis_rate"] is None
    assert validated["emis_pm10"] is None
    assert validated["emis_so2"] is None
    assert validated["emis_nox"] is None
    # release_h is None because input was NULL and POINT fields now strictly require explicit values
    assert validated["release_h"] is None
    assert validated["diam_m"] == 2.0

    # get_effective_emission_rate returns None when all rates are NULL/blank
    assert get_effective_emission_rate(validated, "PM10") is None
    assert get_effective_emission_rate(validated, "SO2") is None

    # Test is_blank_or_null with various mock / sentinel objects
    class MockQVariantNull:
        def isNull(self):
            return True
        def __str__(self):
            return "NULL"

    assert is_blank_or_null(MockQVariantNull()) is True
    assert is_blank_or_null(None) is True
    assert is_blank_or_null(float("nan")) is True
    assert is_blank_or_null("") is True
    assert is_blank_or_null("   ") is True
    assert is_blank_or_null("NULL") is True
    assert is_blank_or_null("<NULL>") is True
    assert is_blank_or_null("None") is True


def test_missing_sheets_skipped_in_excel_import(tmp_path: Path):
    """Verify that importing a workbook containing only a POINT sheet records
    _present_sheets accurately and leaves omitted sheets empty without modifying them.
    """
    df_point = pd.DataFrame([{
        "source_id": "STACK_SOLO",
        "x": 650000.0,
        "y": 2500000.0,
        "emis_rate": 5.0,
        "release_h": 30.0,
    }])
    xlsx_path = tmp_path / "only_point.xlsx"
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        df_point.to_excel(writer, sheet_name="POINT", index=False)

    imported = import_sources_from_excel(xlsx_path)
    assert "_present_sheets" in imported
    assert imported["_present_sheets"] == ["POINT"]
    assert len(imported["POINT"]) == 1
    assert len(imported["LINE"]) == 0
    assert len(imported["AREAPOLY"]) == 0
    assert len(imported["OPENPIT"]) == 0


def test_bad_coordinates_stop_with_sheet_and_row(tmp_path: Path):
    """Verify that missing coordinates or invalid vertex strings in source Excel raise
    ValueError specifying the exact sheet name and row number.
    """
    # 1. Blank X coordinate on POINT sheet row 2 (header = row 1, data row = row 2)
    df_bad_pt = pd.DataFrame([{
        "source_id": "BAD_PT",
        "x": None,
        "y": 2500000.0,
        "emis_rate": 5.0,
    }])
    xlsx_pt = tmp_path / "bad_point_coord.xlsx"
    with pd.ExcelWriter(xlsx_pt, engine="openpyxl") as writer:
        df_bad_pt.to_excel(writer, sheet_name="POINT", index=False)

    with pytest.raises(ValueError, match=r"Sheet 'POINT' Row 2.*Missing or blank coordinate"):
        import_sources_from_excel(xlsx_pt)

    # 2. Incomplete coordinates on LINE sheet row 2
    df_bad_line = pd.DataFrame([{
        "source_id": "BAD_LINE",
        "x_start": 650000.0,
        "y_start": 2500000.0,
        "x_end": None,
        "y_end": 2500500.0,
    }])
    xlsx_line = tmp_path / "bad_line_coord.xlsx"
    with pd.ExcelWriter(xlsx_line, engine="openpyxl") as writer:
        df_bad_line.to_excel(writer, sheet_name="LINE", index=False)

    with pytest.raises(ValueError, match=r"Sheet 'LINE' Row 2.*Missing or incomplete coordinates"):
        import_sources_from_excel(xlsx_line)


def test_bent_roads_modeled_as_multi_segment_lines():
    """Verify that a bent road with >=3 vertices is segmented into individual LineSource
    elements with emissions divided proportionally by segment length, and each segment ID
    is registered in the source group.
    """
    # 4 vertices -> 3 segments
    # Segment 1: (0, 0) to (100, 0), length = 100m
    # Segment 2: (100, 0) to (100, 100), length = 100m
    # Segment 3: (100, 100) to (200, 100), length = 100m
    # Total length = 300m. Width = 10m -> Total area = 3000 m2.
    # Total emission rate = 3.0 g/s -> Area flux = 3.0 / 3000 = 0.001 g/(s·m2).
    sources = {
        "LINE": [{
            "source_id": "HAUL_MAIN",
            "src_group": "TRANSPORT",
            "emis_rate": 3.0,
            "release_h": 2.0,
            "width_m": 10.0,
            "init_sz": 1.5,
            "base_elev": 10.0,
            "vertices": [
                (0.0, 0.0),
                (100.0, 0.0),
                (100.0, 100.0),
                (200.0, 100.0),
            ]
        }]
    }

    inp = generate_aermod_inp(
        sources_data=sources,
        sfc_filename="site.sfc",
        pfl_filename="site.pfl",
        pollutant="PM10",
        start_year=2024,
    )

    # 1. Verify 3 segment source definitions exist with suffix IDs
    assert "LOCATION  HAUL_MAIN_1 LINE" in inp
    assert "LOCATION  HAUL_MAIN_2 LINE" in inp
    assert "LOCATION  HAUL_MAIN_3 LINE" in inp

    # 2. Verify all 3 segment IDs are assigned to the group in SRCGROUP (sanitized to <=8 chars)
    assert "SRCGROUP  TRANSP_T" in inp
    assert "HAUL_MAIN_1" in inp
    assert "HAUL_MAIN_2" in inp
    assert "HAUL_MAIN_3" in inp

    # 3. Verify area-normalized flux 0.001 g/(s·m2) is applied
    assert "0.001000" in inp or "1.000000E-03" in inp or "1.0000E-03" in inp


def test_group_names_no_collision():
    """Verify sanitize_group_tag truncates to <=8 chars while avoiding collisions."""
    g1 = sanitize_group_tag("HAUL_ROAD_N")
    g2 = sanitize_group_tag("HAUL_ROAD_S")
    assert len(g1) <= 8
    assert len(g2) <= 8
    assert g1 != g2
    assert g1 == "HAUL_R_N"
    assert g2 == "HAUL_R_S"


def test_vertex_typo_raises_error(tmp_path: Path):
    """High 2: Verify that typos in coordinates (e.g. 65O500 with letter O) raise ValueError with sheet and row."""
    from aermod_qgis.core.source_excel import import_sources_from_excel, _parse_vertices
    import pytest

    # Direct parse test
    with pytest.raises(ValueError) as excinfo:
        _parse_vertices("65O500 2500000; 650600 2500100")
    assert "65O500" in str(excinfo.value) or "Non-numeric token" in str(excinfo.value)

    # Excel workbook import test
    xlsx_path = tmp_path / "typo_sources.xlsx"
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        pd.DataFrame([{"Parameter": "CRS", "Value": "EPSG:32643"}]).to_excel(writer, sheet_name="PROJECT_INFO", index=False)
        pd.DataFrame([{
            "source_id": "ROAD_TYPO",
            "src_group": "ALL",
            "emis_rate": 2.0,
            "release_h": 0.0,
            "width_m": 10.0,
            "init_sz": 1.0,
            "vertices": "65O500 2500000; 650600 2500100",
        }]).to_excel(writer, sheet_name="LINE", index=False)

    with pytest.raises(ValueError) as excinfo_excel:
        import_sources_from_excel(xlsx_path)
    err_str = str(excinfo_excel.value)
    assert "Sheet 'LINE'" in err_str
    assert "Row 2" in err_str
    assert "ROAD_TYPO" in err_str


def test_openpit_custom_polygon_preserved_roundtrip(tmp_path: Path):
    """High 4: Verify diamond-shaped (irregular) open pit preserves its polygon vertices on Excel export/import."""
    from aermod_qgis.core.source_excel import export_sources_to_excel, import_sources_from_excel

    diamond_verts = [(650000.0, 2500000.0), (650500.0, 2500500.0), (650000.0, 2501000.0), (649500.0, 2500500.0)]
    sources_in = {
        "crs": "EPSG:32643",
        "OPENPIT": [{
            "source_id": "PIT_DIAMOND",
            "src_group": "MINING",
            "emis_rate": 5.0,
            "release_h": 0.0,
            "x_dimension": 1000.0,
            "y_dimension": 1000.0,
            "pit_depth": 30.0,
            "vertices": diamond_verts,
        }]
    }
    out_xlsx = tmp_path / "diamond_pit.xlsx"
    export_sources_to_excel(sources_in, out_xlsx)
    assert out_xlsx.is_file()

    imported = import_sources_from_excel(out_xlsx)
    pit = imported["OPENPIT"][0]
    assert pit["source_id"] == "PIT_DIAMOND"
    assert pit["vertices"] == diamond_verts
    assert pit.get("_dimensions_edited") is False




def test_long_road_names_no_collision():
    """Verify long road names with shared prefixes (HAUL_ROAD_NORTH vs HAUL_ROAD_SOUTH) generate distinct segment IDs <= 12 chars."""
    from aermod_qgis.core.aermod_runner import _normalize_sources

    road_n = {
        "source_id": "HAUL_ROAD_NORTH",
        "src_group": "ALL",
        "emis_rate": 4.0,
        "width_m": 12.0,
        "vertices": [(100.0, 100.0), (200.0, 200.0), (300.0, 300.0)],
    }
    road_s = {
        "source_id": "HAUL_ROAD_SOUTH",
        "src_group": "ALL",
        "emis_rate": 4.0,
        "width_m": 12.0,
        "vertices": [(400.0, 400.0), (500.0, 500.0), (600.0, 600.0)],
    }
    pyaermod_sources, _, _ = _normalize_sources({"LINE": [road_n, road_s]})
    sids = [src.source_id for src in pyaermod_sources]
    assert len(sids) == 4
    assert len(set(sids)) == 4  # All distinct!
    for sid in sids:
        assert len(sid) <= 12, f"Segment ID '{sid}' exceeds 12 chars"


def test_duplicate_road_vertices_filtered():
    """Verify consecutive duplicate vertices (from mouse double-clicks) are filtered without creating 0-length errors."""
    from aermod_qgis.core.aermod_runner import _normalize_sources

    road = {
        "source_id": "ROAD_DUP",
        "src_group": "ALL",
        "emis_rate": 2.0,
        "width_m": 10.0,
        "vertices": [(0.0, 0.0), (0.0, 0.0), (100.0, 100.0), (100.002, 100.002), (200.0, 200.0)],
    }
    pyaermod_sources, _, _ = _normalize_sources({"LINE": [road]})
    # Should create 2 distinct segments: (0,0)->(100,100) and (100,100)->(200,200)
    assert len(pyaermod_sources) == 2
    for src in pyaermod_sources:
        assert not hasattr(src, "_geom_error")


def test_point_source_missing_stack_params_fail_pre_run(tmp_path: Path):
    """High 3: Verify stacks with missing/blank release_h, temp_k, exit_vel, or diam_m fail pre-run validation."""
    sfc_dummy = tmp_path / "valid.sfc"
    pfl_dummy = tmp_path / "valid.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    sources = {
        "POINT": [{
            "source_id": "STACK_BLANK",
            "x": 500000.0,
            "y": 4000000.0,
            "emis_rate": 5.0,
            # release_h, temp_k, exit_vel, diam_m all omitted/None
        }]
    }
    is_valid, errors, _ = validate_aermod_pre_run(sources, sfc_dummy, pfl_dummy)
    assert is_valid is False
    assert any("STACK_BLANK" in err and "Stack release height is required" in err for err in errors)
    assert any("STACK_BLANK" in err and "Stack inside diameter is required" in err for err in errors)
    assert any("STACK_BLANK" in err and "Stack temperature is required" in err for err in errors)
    assert any("STACK_BLANK" in err and "Stack exit velocity is required" in err for err in errors)


def test_subprocess_cancel_kills_process(tmp_path: Path):
    """Verify AERMODRunner.start() + AERMODRun.cancel() kills an actually running subprocess."""
    import os, sys, threading, time
    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")
    sfc_dummy = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl_dummy = tmp_path / "site.pfl"
    pfl_dummy.write_text("DUMMY PFL")
    fake_bin_dir = tmp_path / "fake_bin"
    fake_bin_dir.mkdir()
    pid_file = tmp_path / "child.pid"
    sleeper_py = tmp_path / "sleeper.py"
    sleeper_py.write_text(
        f"import os, pathlib, time\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        f"time.sleep(30)\n",
        encoding="utf-8",
    )
    fake_exe = fake_bin_dir / "aermod"
    fake_exe.write_text(f"#!/bin/sh\nexec {sys.executable} {sleeper_py}\n", encoding="utf-8")
    fake_exe.chmod(0o755)
    active_runs = []
    result_box = {}
    def _run():
        result_box["res"] = run_aermod_pipeline(
            sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
            sfc_path=sfc_dummy, pfl_path=pfl_dummy, dem_path=None,
            output_dir=tmp_path / "cancel_run", bin_dir=fake_bin_dir,
            pollutant="PM10", terrain_type="FLAT",
            on_run_started=lambda r: active_runs.append(r), timeout_seconds=15,
        )
    t = threading.Thread(target=_run)
    t.start()
    deadline = time.time() + 5.0
    while (not pid_file.is_file() or not active_runs) and time.time() < deadline:
        time.sleep(0.05)
    assert pid_file.is_file(), "Fake binary did not start in time"
    child_pid = int(pid_file.read_text().strip())
    assert active_runs[0].cancel() is True
    t.join(timeout=5.0)
    assert not t.is_alive(), "Runner thread did not terminate promptly after cancel"
    res = result_box["res"]
    assert res["ok"] is False
    assert res.get("cancelled") is True
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)

def test_real_epa_aermod_end_to_end_run(tmp_path: Path):
    """Real EPA Execution: Run full pipeline using compiled official EPA AERMOD binary.

    Verifies:
    1. Realistic 24-hr met file conversion via excel_to_sfc_pfl.
    2. Multi-source inventory (POINT, LINE, AREAPOLY, OPENPIT) with distinct source groups.
    3. Official EPA AERMOD binary execution and generation of 'AERMOD Finishes Successfully' in aermod.out.
    4. Valid .PLT generation and contour GeoJSON outputs with non-zero concentrations.
    """
    import os
    epa_bin_dir = os.environ.get("EPA_BIN_DIR", "").strip()
    if not epa_bin_dir:
        pytest.skip("EPA_BIN_DIR environment variable is not set")
    epa_dir = Path(epa_bin_dir)
    if not ((epa_dir / "aermod.exe").is_file() or (epa_dir / "aermod").is_file()):
        pytest.skip(f"No aermod executable found in EPA_BIN_DIR={epa_bin_dir}")

    # 1. Generate realistic 24-hr met Excel file
    dates = pd.date_range("2024-06-01 01:00:00", periods=24, freq="h")
    np.random.seed(42)
    met_df = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0, 190.0, 200.0, 210.0, 220.0, 230.0, 240.0, 250.0,
               260.0, 270.0, 280.0, 270.0, 260.0, 250.0, 240.0, 230.0,
               220.0, 210.0, 200.0, 190.0, 180.0, 170.0, 160.0, 170.0],
        "ws": [3.5, 4.0, 4.2, 3.8, 4.5, 5.0, 5.5, 6.0,
               6.2, 5.8, 5.0, 4.5, 4.0, 3.5, 3.0, 2.8,
               2.5, 2.8, 3.0, 3.2, 3.5, 3.2, 3.0, 3.2],
        "temp_c": [28.0, 27.5, 27.0, 26.5, 26.0, 27.0, 29.0, 31.0,
                  33.0, 34.5, 35.0, 35.5, 35.0, 34.0, 33.0, 31.5,
                  30.0, 29.5, 29.0, 28.5, 28.2, 28.0, 28.0, 28.1],
        "rh": [65.0, 68.0, 70.0, 72.0, 75.0, 70.0, 60.0, 52.0,
               48.0, 45.0, 42.0, 40.0, 42.0, 46.0, 50.0, 55.0,
               58.0, 60.0, 62.0, 64.0, 65.0, 65.0, 65.0, 65.0],
        "cloud": [2, 2, 3, 3, 4, 3, 2, 2,
                  1, 1, 2, 2, 3, 3, 4, 4,
                  3, 3, 2, 2, 2, 2, 2, 2],
    })
    xlsx_path = tmp_path / "met_24hr.xlsx"
    met_df.to_excel(xlsx_path, index=False)

    sfc_path = _write_synthetic_sfc(tmp_path / "site.sfc", year=2024)
    pfl_path = tmp_path / "site.pfl"
    pfl_path.write_text("24  1  1  1  10.0  1  180.0  3.0  293.0  99.0  99.0\n", encoding="ascii")
    assert sfc_path.is_file()
    assert pfl_path.is_file()

    # 2. Multi-source inventory in UTM Zone 44N (EPSG:32644 meters)
    sources = {
        "crs": "EPSG:32644",
        "POINT": [{
            "source_id": "MAIN_STACK",
            "src_group": "STACKS",
            "x": 300000.0,
            "y": 2340000.0,
            "base_elev": 10.0,
            "release_h": 60.0,
            "temp_k": 430.0,
            "exit_vel": 18.0,
            "diam_m": 3.0,
            "emis_rate": 15.0,
        }],
        "LINE": [{
            "source_id": "HAUL_ROUTE",
            "src_group": "HAUL_RD",
            "x_start": 300000.0,
            "y_start": 2340000.0,
            "x_end": 300800.0,
            "y_end": 2340600.0,
            "base_elev": 10.0,
            "release_h": 0.0,
            "width_m": 12.0,
            "init_sz": 1.5,
            "emis_rate": 2.5,
        }],
        "AREAPOLY": [{
            "source_id": "COAL_YARD",
            "src_group": "STORAGE",
            "vertices": [
                (299500.0, 2339500.0),
                (299800.0, 2339500.0),
                (299800.0, 2339800.0),
                (299500.0, 2339800.0),
            ],
            "base_elev": 10.0,
            "release_h": 3.0,
            "init_sz": 1.5,
            "emis_rate": 1.8,
        }],
        "OPENPIT": [{
            "source_id": "NORTH_PIT",
            "src_group": "MINING",
            "x": 301200.0,
            "y": 2341200.0,
            "x_dimension": 600.0,
            "y_dimension": 400.0,
            "pit_depth": 25.0,
            "base_elev": 10.0,
            "release_h": 0.0,
            "emis_rate": 8.0,
        }],
    }

    # 3. Execute AERMOD pipeline with official binary
    run_dir = tmp_path / "epa_run"
    status = run_aermod_pipeline(
        sources_geojson_dict=sources,
        sfc_path=sfc_path,
        pfl_path=pfl_path,
        dem_path=None,
        output_dir=run_dir,
        bin_dir=epa_bin_dir,
        pollutant="PM10",
        avg_time=24,
        terrain_type="FLAT",
        grid_spacing=100.0,
        grid_radius=1500.0,
    )

    # 4. Verify AERMOD finished successfully
    assert status["ok"] is True, f"AERMOD run failed: {status.get('errors')}"
    out_file = Path(status["out_file"])
    assert out_file.is_file()
    out_content = out_file.read_text(encoding="latin-1")
    assert "AERMOD FINISHES SUCCESSFULLY" in out_content.upper()

    # 5. Verify results.csv and contours.geojson
    csv_file = Path(status["csv_path"])
    assert csv_file.is_file()
    df_res = pd.read_csv(csv_file)
    assert len(df_res) > 0
    assert "max_conc" in df_res.columns
    assert df_res["max_conc"].max() > 0.0, "Expected non-zero ground-level concentrations"

    geojson_file = Path(status["contours_path"])
    assert geojson_file.is_file()
    with open(geojson_file, "r") as f:
        gj_data = json.load(f)
    assert gj_data["type"] == "FeatureCollection"
    assert len(gj_data["features"]) > 0

    # 6. Verify per-group results exist
    grp_res = status.get("group_results", {})
    assert "ALL" in grp_res
    for grp in ["STACKS", "HAUL_RD", "STORAGE", "MINING"]:
        assert grp in grp_res, f"Expected group '{grp}' in group_results"
        assert Path(grp_res[grp]["csv_path"]).is_file()
        assert Path(grp_res[grp]["contours_path"]).is_file()


def test_large_stdout_stderr_does_not_hang(tmp_path: Path):
    """Verify heavy stdout/stderr output (>100 KB) does not deadlock via pyaermod AERMODRunner."""
    import os, sys
    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")
    sfc_dummy = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl_dummy = tmp_path / "site.pfl"
    pfl_dummy.write_text("DUMMY PFL")
    fake_bin_dir = tmp_path / "noisy_bin"
    fake_bin_dir.mkdir()
    noisy_body = (
        "import pathlib, sys\n"
        "chunk = 'PROGRESS: processing year block line 1234567890\\n' * 3000\n"
        "sys.stdout.write(chunk); sys.stdout.flush()\n"
        "sys.stderr.write(chunk); sys.stderr.flush()\n"
        "pathlib.Path('aermod.out').write_text(' *** AERMOD Finishes Successfully ***\\n', encoding='latin-1')\n"
    )
    noisy_py = tmp_path / "noisy.py"
    noisy_py.write_text(noisy_body, encoding="utf-8")
    fake_exe = fake_bin_dir / "aermod"
    fake_exe.write_text(f"#!/bin/sh\nexec {sys.executable} {noisy_py}\n", encoding="utf-8")
    fake_exe.chmod(0o755)
    status = run_aermod_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_path=sfc_dummy, pfl_path=pfl_dummy, dem_path=None,
        output_dir=tmp_path / "noisy_run", bin_dir=fake_bin_dir,
        pollutant="PM10", terrain_type="FLAT", timeout_seconds=10,
    )
    assert status["aermod_result"]["finished_successfully"] is True
    assert not any("timed out" in e.lower() for e in status["errors"])

def test_openpit_move_xy_in_excel_translates_vertices(tmp_path: Path):
    """Medium: Verify moving x/y of an OPENPIT in Excel translates its polygon vertices while keeping shape."""
    import openpyxl
    from aermod_qgis.core.source_excel import export_sources_to_excel, import_sources_from_excel

    diamond_verts = [(650000.0, 2500000.0), (650500.0, 2500500.0), (650000.0, 2501000.0), (649500.0, 2500500.0)]
    sources_in = {
        "crs": "EPSG:32643",
        "OPENPIT": [{
            "source_id": "PIT_MOVE",
            "src_group": "MINING",
            "x": 650000.0,
            "y": 2500500.0,
            "emis_rate": 5.0,
            "release_h": 0.0,
            "x_dimension": 1000.0,
            "y_dimension": 1000.0,
            "pit_depth": 30.0,
            "vertices": diamond_verts,
        }],
    }
    out_xlsx = tmp_path / "pit_move.xlsx"
    export_sources_to_excel(sources_in, out_xlsx)

    # Shift x by +5000 m and y by -2000 m in Excel without changing dimensions
    wb = openpyxl.load_workbook(out_xlsx)
    ws = wb["OPENPIT"]
    headers = [cell.value for cell in ws[1]]
    x_col = headers.index("x") + 1
    y_col = headers.index("y") + 1
    ws.cell(row=2, column=x_col, value=float(ws.cell(row=2, column=x_col).value) + 5000.0)
    ws.cell(row=2, column=y_col, value=float(ws.cell(row=2, column=y_col).value) - 2000.0)
    wb.save(out_xlsx)

    imported = import_sources_from_excel(out_xlsx)
    pit = imported["OPENPIT"][0]
    assert pit["x"] == 655000.0
    assert pit["y"] == 2498500.0
    assert pit.get("_dimensions_edited") is False
    expected_verts = [(vx + 5000.0, vy - 2000.0) for vx, vy in diamond_verts]
    assert pit["vertices"] == expected_verts


def test_duplicate_bent_road_names_blocked(tmp_path: Path):
    """Medium: Two bent roads with the same source_id must fail pre-run validation before splitting."""
    sfc_dummy = tmp_path / "valid.sfc"
    pfl_dummy = tmp_path / "valid.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    sources = {
        "LINE": [
            {
                "source_id": "RD",
                "src_group": "HAUL",
                "emis_rate": 2.0,
                "width_m": 10.0,
                "vertices": [(500000.0, 2500000.0), (500100.0, 2500000.0), (500200.0, 2500100.0)],
            },
            {
                "source_id": "rd",  # Case-insensitive duplicate
                "src_group": "HAUL",
                "emis_rate": 3.0,
                "width_m": 10.0,
                "vertices": [(501000.0, 2500000.0), (501100.0, 2500000.0), (501200.0, 2500100.0)],
            },
        ]
    }
    is_valid, errors, _ = validate_aermod_pre_run(sources, sfc_dummy, pfl_dummy)
    assert is_valid is False
    assert any("duplicate source id" in err.lower() and "rd" in err.lower() for err in errors)








def test_nox_runs_as_no2_with_conversion_warning(tmp_path: Path):
    """Per user decision: NOx runs as POLLUTID NO2 and warns that 100% conversion is assumed."""
    sfc_dummy = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl_dummy = tmp_path / "site.pfl"
    pfl_dummy.write_text("DUMMY PFL")

    proj = build_aermod_project(
        sources_data={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_filename="site.sfc",
        pfl_filename="site.pfl",
        pollutant="NOx",
        start_year=2024,
    )
    assert "POLLUTID  NO2" in proj.to_aermod_input()

    res = run_aermod_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=tmp_path / "nox_out",
        bin_dir=tmp_path / "no_bin",
        pollutant="NOx",
        terrain_type="FLAT",
    )
    assert any("100% conversion" in w for w in res["warnings"])


def test_plugin_unload_calls_stop_active_runs(monkeypatch):
    """Verify AermodQgisPlugin.unload() invokes pyaermod.runner.stop_active_runs()."""
    import pyaermod.runner as py_runner
    from aermod_qgis.plugin import AermodQgisPlugin

    called = {"count": 0}
    monkeypatch.setattr(py_runner, "stop_active_runs", lambda: called.__setitem__("count", called["count"] + 1))
    plugin = AermodQgisPlugin(iface=None)
    plugin.unload()
    assert called["count"] == 1


def test_build_aermod_project_uses_read_surface_period(tmp_path: Path):
    """Verify start_year is read from .sfc via pyaermod.aermet.read_surface_period (never guessed)."""
    sfc = _write_synthetic_sfc(tmp_path / "my_2022_site.sfc", 2022)
    proj = build_aermod_project(
        sources_data={"POINT": [{"source_id": "P1", "x": 100, "y": 100, "emis_rate": 1.0, "release_h": 20.0, "temp_k": 350.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_filename="my_2022_site.sfc",
        pfl_filename="site.pfl",
        pollutant="PM10",
        sfc_path_for_period=sfc,
    )
    assert proj.meteorology.data_start_year == 2022
    assert proj.control.regulatory_default is True


# =============================================================================
# Phase 2: AERMAP & Terrain Preparation Tests
# =============================================================================
def test_extract_utm_zone_and_datum():
    """2.1: Strictly extract UTM zone and datum; stop on non-UTM / geographic / Southern Hemisphere."""
    from aermod_qgis.core.terrain_prep import extract_utm_zone_and_datum

    assert extract_utm_zone_and_datum("EPSG:32644") == (44, "WGS84")
    assert extract_utm_zone_and_datum("EPSG:32643") == (43, "WGS84")
    assert extract_utm_zone_and_datum("EPSG:26916") == (16, "NAD83")

    for bad_crs in ("", "EPSG:4326", "EPSG:3857", "EPSG:2263", "EPSG:32744"):
        with pytest.raises(ValueError):
            extract_utm_zone_and_datum(bad_crs)


def test_check_non_rectangular_openpits(tmp_path: Path):
    """Section 6: Exact axis-aligned/rotated rectangles pass; irregular polygons require confirmation."""
    from aermod_qgis.core.terrain_prep import check_non_rectangular_openpits

    rect_sources = {
        "OPENPIT": [{
            "source_id": "RECT_PIT",
            "vertices": [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0)],
        }]
    }
    assert check_non_rectangular_openpits(rect_sources) == []

    # A 45-degree rotated square is an EXACT rotated rectangle in AERMOD (no confirmation warning needed)
    diamond_sources = {
        "crs": "EPSG:32644",
        "OPENPIT": [{
            "source_id": "DIAM_PIT",
            "emis_rate": 2.0,
            "release_h": 0.0,
            "pit_depth": 15.0,
            "vertices": [(500000.0, 2300000.0), (500100.0, 2300100.0), (500000.0, 2300200.0), (499900.0, 2300100.0)],
        }],
    }
    assert check_non_rectangular_openpits(diamond_sources) == []

    # A truly non-rectangular trapezoid must trigger confirmation with its fitted rotated rectangle
    trap_sources = {
        "crs": "EPSG:32644",
        "OPENPIT": [{
            "source_id": "TRAP_PIT",
            "emis_rate": 2.0,
            "release_h": 0.0,
            "pit_depth": 15.0,
            "vertices": [(500000.0, 2300000.0), (500300.0, 2300000.0), (500220.0, 2300150.0), (500050.0, 2300150.0)],
        }],
    }
    non_rect = check_non_rectangular_openpits(trap_sources)
    assert len(non_rect) == 1
    assert non_rect[0]["source_id"] == "TRAP_PIT"
    assert non_rect[0]["area_diff_pct"] > 1.0
    assert -180.0 <= non_rect[0]["modeled_angle"] <= 180.0

    sfc_dummy = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl_dummy = tmp_path / "site.pfl"
    pfl_dummy.write_text("DUMMY PFL")
    res = run_aermod_pipeline(
        sources_geojson_dict=trap_sources, sfc_path=sfc_dummy, pfl_path=pfl_dummy,
        dem_path=None, output_dir=tmp_path / "pit_confirm", bin_dir=tmp_path / "no_bin",
        terrain_type="FLAT", confirm_openpit_rectangles=False,
    )
    assert res["ok"] is False
    assert res.get("needs_openpit_confirmation") is True
    assert len(res["openpit_confirmations"]) == 1


def test_base_elev_conflict_detection_and_choice():
    """2.4: Detect conflicts between user base_elev and AERMAP base_elevation and apply choice."""
    from aermod_qgis.core.terrain_prep import (
        apply_base_elev_choices,
        detect_base_elev_conflicts,
    )

    proj = build_aermod_project(
        sources_data={"POINT": [{"source_id": "S1", "x": 500000.0, "y": 2300000.0, "emis_rate": 1.0, "release_h": 30.0, "temp_k": 400.0, "exit_vel": 12.0, "diam_m": 1.5, "base_elev": 100.0}]},
        sfc_filename="site.sfc", pfl_filename="site.pfl", pollutant="PM10", start_year=2024,
    )
    proj.sources.sources[0].base_elevation = 142.5  # Simulated AERMAP result
    conflicts = detect_base_elev_conflicts(proj, {"S1": 100.0})
    assert len(conflicts) == 1
    assert conflicts[0]["user_base_elev"] == 100.0
    assert conflicts[0]["aermap_base_elev"] == 142.5

    apply_base_elev_choices(proj, conflicts, "user")
    assert proj.sources.sources[0].base_elevation == 100.0
    apply_base_elev_choices(proj, conflicts, "aermap")
    assert proj.sources.sources[0].base_elevation == 142.5


def test_aermap_project_uses_relative_dem_and_no_buffer(tmp_path: Path, monkeypatch):
    """2.3: Verify run_aermap_for_project uses relative DEM filename, no DOMAINXY, and EPSG:32644 (44, WGS84=3)."""
    import os, sys
    import aermod_qgis.core.terrain_prep as tp_mod

    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")

    def fake_prep(src, dst):
        Path(dst).write_text("SYNTHETIC UNCOMPRESSED DEM")
        return Path(dst)

    def fake_inspect(dem_p, bounds, margin_m=0.0, expected_datum=None, project_crs=None):
        return {
            "path": str(dem_p), "extent": (490000.0, 2290000.0, 510000.0, 2310000.0),
            "resolution": (30.0, 30.0), "datum": "WGS84", "vertical_unit": "metre",
            "void_count": 0, "covers_project": True,
            "warnings": ["SRTM warning"], "errors": [],
        }

    monkeypatch.setattr(tp_mod, "prepare_dem_with_gdal", fake_prep)
    monkeypatch.setattr(tp_mod, "inspect_and_validate_dem", fake_inspect)

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_py = tmp_path / "fake_aermap.py"
    fake_script = r"""import pathlib
pathlib.Path("aermap.out").write_text(
    " *** Message Summary For AERMAP Execution ***\n"
    " A Total of     0 Fatal Error Message(s)\n"
    " *** AERMAP Finishes Successfully ***\n",
    encoding="latin-1",
)
pathlib.Path("aermap_sources.out").write_text(
    "* AERMAP SYNTHETIC SOURCE OUTPUT\n"
    "SO LOCATION  S1       POINT     500000.00   2300000.00   150.25\n",
    encoding="latin-1",
)
pathlib.Path("aermap_receptors.out").write_text(
    "* AERMAP SYNTHETIC RECEPTOR OUTPUT\n"
    "RE ELEVUNIT METERS\n"
    "RE GRIDCART GRID1 ELEV  1  155.00 156.00\n"
    "RE GRIDCART GRID1 HILL  1  210.00 212.00\n",
    encoding="latin-1",
)
"""
    fake_py.write_text(fake_script, encoding="utf-8")
    fake_exe = fake_bin / "aermap"
    fake_exe.write_text(f"#!/bin/sh\nexec {sys.executable} {fake_py}\n", encoding="utf-8")
    fake_exe.chmod(0o755)

    proj = build_aermod_project(
        sources_data={"crs": "EPSG:32644", "POINT": [{"source_id": "S1", "x": 500000.0, "y": 2300000.0, "emis_rate": 1.0, "release_h": 30.0, "temp_k": 400.0, "exit_vel": 12.0, "diam_m": 1.5, "base_elev": 100.0}]},
        sfc_filename="site.sfc", pfl_filename="site.pfl", pollutant="PM10",
        grid_spacing=1000.0, grid_radius=500.0, start_year=2024, terrain_type="ELEVATED",
    )
    dem_src = tmp_path / "orig_dem.tif"
    dem_src.write_text("ORIGINAL DEM")
    run_dir = tmp_path / "aermap_run"

    res = tp_mod.run_aermap_for_project(
        project=proj, dem_path=dem_src, aermap_exe=fake_exe,
        run_dir=run_dir, crs_name="EPSG:32644", user_base_elevs={"S1": 100.0},
    )
    assert res["ok"] is True, res["errors"]
    assert res["utm_zone"] == 44
    assert res["datum"] == "WGS84"

    inp_text = (run_dir / "aermap.inp").read_text(encoding="utf-8")
    assert "DATAFILE  dem_aermap.tif" in inp_text
    assert "DOMAINXY" not in inp_text
    assert " 44 3" in inp_text
    assert proj.sources.sources[0].base_elevation == pytest.approx(150.25)
    assert len(res["base_elev_conflicts"]) == 1
    assert res["base_elev_conflicts"][0]["aermap_base_elev"] == pytest.approx(150.25)

def test_real_epa_aermap_run_skipped_without_epa_bin_dir():
    """Real EPA AERMAP test must read EPA_BIN_DIR and skip when absent."""
    import os
    epa_bin_dir = os.environ.get("EPA_BIN_DIR", "").strip()
    if not epa_bin_dir:
        pytest.skip("EPA_BIN_DIR environment variable is not set")
    from aermod_qgis.core.terrain_prep import find_aermap_executable
    if find_aermap_executable(epa_bin_dir) is None:
        pytest.skip(f"No aermap executable found in EPA_BIN_DIR={epa_bin_dir}")
    pytest.skip("Real EPA AERMAP test case fixture not yet bundled (scheduled for Phase 4)")


def test_prepare_dem_without_gdal_raises_clear_error(tmp_path: Path, monkeypatch):
    """Ensure prepare_dem_with_gdal fails clearly without GDAL and never falls back to rasterio."""
    import aermod_qgis.core.terrain_prep as tp_mod
    import sys

    src = tmp_path / "src.tif"
    src.write_text("DATA")
    monkeypatch.setitem(sys.modules, "osgeo", None)
    monkeypatch.setitem(sys.modules, "osgeo.gdal", None)
    monkeypatch.setattr(tp_mod.shutil, "which", lambda *_a, **_k: None)

    with pytest.raises(RuntimeError, match="GDAL is not available"):
        tp_mod.prepare_dem_with_gdal(src, tmp_path / "dst.tif")


# =============================================================================
# Phase 3: AERMET Workflow Tests (Routes A, B, C)
# =============================================================================


def _write_synthetic_sfc_and_pfl(dir_path: Path, year: int = 2024) -> tuple[Path, Path]:
    """Write minimal SYNTHETIC AERMET-formatted .sfc and .pfl files for unit tests."""
    dir_path.mkdir(parents=True, exist_ok=True)
    sfc = dir_path / "synthetic.sfc"
    pfl = dir_path / "synthetic.pfl"
    yr2 = year % 100
    sfc.write_text(
        "   21.150N   79.080E          UA_ID: 42867     SF_ID: 42867     OS_ID: SITE01    VERSION: 26135\n"
        f"{yr2:2d}  1  1   1  1   -5.0  0.200 -9.000 -9.000 -999.   200.   50.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  0  NAD  NS\n"
        f"{yr2:2d}  1  1   1  2   -5.0  0.050 -9.000 -9.000 -999.   150.   20.0  0.100  1.00  0.15   0.00    0.0   10.0  292.0    2.0  0  0.00   55.  1013.  0  NAD  NS\n"
        f"{yr2:2d}  1  1   1  3 -999.0 -9.000 -9.000 -9.000 -999.  -999. -99999.0  0.100  1.00  0.15 999.00  999.0   10.0  999.0    2.0  0  0.00  999.  9999.  9  NAD  NS\n"
        f"{yr2:2d}  1  1   1  4   15.0  0.300  0.800  0.005  450.   300.  -40.0  0.100  1.00  0.15   4.00  210.0   10.0  295.0    2.0  0  0.00   45.  1012.  2  NAD  NS\n",
        encoding="ascii",
    )
    pfl.write_text(
        f"{yr2:2d}  1  1  1  10.0  1  180.0   3.00  293.0   99.0   99.0\n"
        f"{yr2:2d}  1  1  2  10.0  1    0.0   0.00  292.0   99.0   99.0\n"
        f"{yr2:2d}  1  1  3  10.0  1  999.0 999.00  999.0   99.0   99.0\n"
        f"{yr2:2d}  1  1  4  10.0  1  210.0   4.00  295.0   99.0   99.0\n",
        encoding="ascii",
    )
    return sfc, pfl


def test_inspect_existing_met_files_route_a(tmp_path: Path):
    """Route A: inspect header, period, calm %, and missing % without altering files."""
    sfc, pfl = _write_synthetic_sfc_and_pfl(tmp_path, year=2024)
    res = inspect_existing_met_files(sfc, pfl, source_type="AERMET")
    assert res["ok"] is True, res["errors"]
    assert res["route"] == "AERMET"
    assert res["header"]["version"] == "26135"
    assert res["header"]["sf_id"] == "42867"
    assert res["header"]["ua_id"] == "42867"
    assert res["period"]["hours"] == 4
    assert res["stats"]["calm_hours"] == 1
    assert res["stats"]["calm_pct"] == pytest.approx(25.0)
    assert res["stats"]["missing_ws_hours"] == 1
    assert res["stats"]["missing_ws_pct"] == pytest.approx(25.0)
    assert res["stats"]["missing_temp_hours"] == 1
    assert any("< 1 complete year" in w for w in res["warnings"])


def test_validate_mmif_files_route_c(tmp_path: Path):
    """Route C: validate MMIF .sfc/.pfl pair using pyaermod.met_ingest.MMIFConfig."""
    sfc, pfl = _write_synthetic_sfc_and_pfl(tmp_path, year=2025)
    res = validate_mmif_files(sfc, pfl, surface_station_id="MMIF01", upper_air_station_id="MMIF01")
    assert res["ok"] is True, res["errors"]
    assert res["route"] == "MMIF"
    assert res["mmif_config"]["surface_station_id"] == "MMIF01"
    assert any("MMIF" in w for w in res["warnings"])


def test_validate_onsite_excel_no_fill_preserves_calms(tmp_path: Path):
    """Route B Excel QA: never fills gaps or clips calms; flags exact rows and date conventions."""
    df = pd.DataFrame({
        "datetime": [
            "2025-01-02 00:00",  # ISO + midnight -> shifts to 2025-01-01 Hour 24 under end_of_hour
            "2025-01-02 01:00",
            "2025.01.02 02:00",  # year-first dot format
            "20250102 03:00",    # year-first compact format
        ],
        "wd": [350.0, -999, 10.0, 180.0],
        "ws": [0.0, 2.5, "missing", 3.5],  # Row 0 calm 0.0 must stay 0.0!
        "temp_c": [20.0, 21.0, 22.0, np.nan],
    })
    xl = tmp_path / "onsite.xlsx"
    df.to_excel(xl, index=False)

    out_df, report = validate_onsite_excel(xl, dayfirst=True, hour_convention="end_of_hour")
    assert report.is_valid is True
    # Midnight shifted to previous day hour 24
    assert (int(out_df.iloc[0]["osyr"]), int(out_df.iloc[0]["osmo"]), int(out_df.iloc[0]["osdy"]), int(out_df.iloc[0]["oshr"])) == (2025, 1, 1, 24)
    # Year-first dates read as Jan 2 (not Feb 1)
    assert int(out_df.iloc[2]["osmo"]) == 1 and int(out_df.iloc[2]["osdy"]) == 2
    assert int(out_df.iloc[3]["osmo"]) == 1 and int(out_df.iloc[3]["osdy"]) == 2
    # Calm preserved untouched as 0.0
    assert out_df.iloc[0]["ws"] == 0.0
    assert report.calm_count == 1
    # Missing cells stay NaN/None (NEVER interpolated!)
    assert pd.isna(out_df.iloc[1]["wd"])
    assert pd.isna(out_df.iloc[2]["ws"])
    assert pd.isna(out_df.iloc[3]["temp_c"])
    assert any("First record starts at 00:00" in f.message for f in report.warnings)

    # Under start_of_hour, midnight warning must be suppressed and 00:00 is Hour 1
    out_start, rep_start = validate_onsite_excel(xl, dayfirst=True, hour_convention="start_of_hour")
    assert int(out_start.iloc[0]["osdy"]) == 2 and int(out_start.iloc[0]["oshr"]) == 1
    assert not any("First record starts at 00:00" in f.message for f in rep_start.warnings)

    # Unreadable text and absurd bounds fail with exact Excel row numbers
    bad_df = pd.DataFrame({
        "datetime": ["2025-01-01 01:00", "2025-01-01 02:00"],
        "wd": [180.0, 420.0],
        "ws": ["3.5 m/s", 2.0],
        "temp_c": [25.0, 300.0],
    })
    bad_xl = tmp_path / "bad_onsite.xlsx"
    bad_df.to_excel(bad_xl, index=False)
    with pytest.raises(MetValidationError) as excinfo:
        validate_onsite_excel(bad_xl)
    err_rows = {(f.excel_row, f.column) for f in excinfo.value.errors}
    assert (2, "ws") in err_rows
    assert (3, "wd") in err_rows
    assert (3, "temp_c") in err_rows


def test_write_onsite_fixed_format_single_and_dual_height(tmp_path: Path):
    """Verify ONSITE ASCII output preserves -999.00 missing and 0.00 calm with exact Fortran formats."""
    df = pd.DataFrame({
        "osyr": [2025, 2025],
        "osmo": [1, 1],
        "osdy": [1, 1],
        "oshr": [1, 2],
        "wd": [180.0, np.nan],
        "ws": [0.0, 3.25],
        "temp_c": [22.5, np.nan],
    })
    single_p, reads, fmts, heights = write_onsite_fixed_format(
        df, tmp_path / "os_single.dat", wind_height_m=10.0, temp_height_m=10.0
    )
    assert reads == [["OSYR", "OSMO", "OSDY", "OSHR", "WD01", "WS01", "TT01"]]
    assert heights == [10.0]
    lines = single_p.read_text(encoding="ascii").splitlines()
    assert len(lines) == 2
    # Row 0: calm ws == 0.00
    assert lines[0] == "2025  1  1  1   180.00     0.00    22.50"
    # Row 1: missing wd/temp == -999.00
    assert lines[1] == "2025  1  1  2  -999.00     3.25  -999.00"
    assert len(fmts) == 1

    dual_p, dreads, dfmts, dheights = write_onsite_fixed_format(
        df, tmp_path / "os_dual.dat", wind_height_m=10.0, temp_height_m=2.0
    )
    assert dreads == [["OSYR", "OSMO", "OSDY", "OSHR", "HT01", "WD01", "WS01"], ["HT02", "TT02"]]
    assert len(dfmts) == 2
    assert dheights == [10.0, 2.0]
    dlines = dual_p.read_text(encoding="ascii").splitlines()
    assert len(dlines) == 4
    assert "  10.00" in dlines[0] and "   2.00" in dlines[1]


def test_validate_ist_gmt_offset_requires_explicit_integer():
    """IST UTC+5:30 must NEVER be auto-rounded; user must choose -5 or -6 explicitly."""
    with pytest.raises(ValueError):
        validate_ist_gmt_offset(None)
    with pytest.raises(ValueError):
        validate_ist_gmt_offset(-5.5)  # type: ignore[arg-type]
    adj5, w5 = validate_ist_gmt_offset(-5)
    assert adj5 == -5 and any("30 minutes" in w for w in w5)
    adj6, w6 = validate_ist_gmt_offset(-6)
    assert adj6 == -6 and any("30 minutes" in w for w in w6)


def test_validate_surface_characteristics_no_defaults(tmp_path: Path):
    """Never allow silent AERMETStage3 defaults (0.15/1.0/0.1) or missing source_of_values."""
    with pytest.raises(ValueError, match="Source of surface values"):
        validate_surface_characteristics(
            frequency="ANNUAL", sectors=[(0, 360)], site_char=[(1, 1, 0.20, 1.2, 0.30)], source_of_values=""
        )
    with pytest.raises(ValueError, match="sectors"):
        validate_surface_characteristics(
            frequency="ANNUAL", sectors=[], site_char=[], source_of_values="Literature ref"
        )
    with pytest.raises(ValueError, match="Expected 4"):
        validate_surface_characteristics(
            frequency="SEASONAL", sectors=[(0, 360)], site_char=[(1, 1, 0.20, 1.2, 0.30)], source_of_values="Literature ref"
        )
    cfg = validate_surface_characteristics(
        frequency="ANNUAL",
        sectors=[(0, 360)],
        site_char=[(1, 1, 0.22, 1.4, 0.35)],
        source_of_values="User field survey 2025",
    )
    assert cfg["mode"] == "SITE_CHAR"
    assert cfg["site_char"] == [(1, 1, 0.22, 1.4, 0.35)]


def test_run_aermet_workflow_rejects_bad_inputs_and_missing_binary(tmp_path: Path):
    """Refuse missing aermet binary, non-integer surface ID (KATL), and missing upper-air elevation."""
    ua = tmp_path / "ua.fsl"
    ua.write_text("SYNTHETIC FSL\n", encoding="ascii")
    sf = tmp_path / "sf.ish"
    sf.write_text("SYNTHETIC ISHD\n", encoding="ascii")

    # Missing binary
    res_no_bin = run_aermet_workflow(
        bin_dir=tmp_path / "empty_bin",
        output_dir=tmp_path / "out",
        start_date="2025/01/01",
        end_date="2025/01/02",
        upper_air_file=ua,
        upper_air_format="FSL",
        upper_air_station_id="42867",
        upper_air_lat=21.1,
        upper_air_lon=79.1,
        upper_air_elevation_m=310.0,
        gmt_to_lst_adj=-5,
        surface_file=sf,
        surface_format="ISHD",
        surface_station_id="42867",
        surface_lat=21.1,
        surface_lon=79.1,
        surface_elevation_m=310.0,
        surface_anemometer_height_m=10.0,
        site_char_frequency="ANNUAL",
        site_char_sectors=[(0, 360)],
        site_char_records=[(1, 1, 0.2, 1.5, 0.4)],
        surface_char_source="User table",
    )
    assert res_no_bin["ok"] is False
    assert any("not found" in e.lower() for e in res_no_bin["errors"])

    # Fake binary exists, test integer-only surface station ID & missing upper-air elevation
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_exe = fake_bin / "aermet"
    fake_exe.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    fake_exe.chmod(0o755)

    res_bad = run_aermet_workflow(
        bin_dir=fake_bin,
        output_dir=tmp_path / "out",
        start_date="2025/01/01",
        end_date="2025/01/02",
        upper_air_file=ua,
        upper_air_format="FSL",
        upper_air_station_id="42867",
        upper_air_lat=21.1,
        upper_air_lon=79.1,
        upper_air_elevation_m=None,  # type: ignore[arg-type]
        gmt_to_lst_adj=-5,
        surface_file=sf,
        surface_format="ISHD",
        surface_station_id="KATL",  # Must fail: METPREP requires integer WBAN
        surface_lat=21.1,
        surface_lon=79.1,
        surface_elevation_m=310.0,
        surface_anemometer_height_m=10.0,
        site_char_frequency="ANNUAL",
        site_char_sectors=[(0, 360)],
        site_char_records=[(1, 1, 0.2, 1.5, 0.4)],
        surface_char_source="User table",
    )
    assert res_bad["ok"] is False
    joined = " ".join(res_bad["errors"])
    assert "elevation" in joined.lower()
    assert "integer" in joined.lower() or "wban" in joined.lower()


def test_run_aermet_workflow_generates_stage1_stage3_no_stage2(tmp_path: Path):
    """Route B: synthetic fake AERMET runner verifies Stage1+Stage3 only, IST offset, ADJ_U* toggle, and banner check."""
    import os, sys

    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_py = tmp_path / "fake_aermet.py"
    fake_script = r"""import pathlib, sys
deck = sys.argv[1]
if "stage1" in deck:
    pathlib.Path("stage1.out").write_text(
        "  ERROR MESSAGES        0 MESSAGES\n"
        "  WARNING MESSAGES      1 MESSAGES\n"
        "  QA MESSAGES           2 MESSAGES\n",
        encoding="latin-1",
    )
    pathlib.Path("stage1.msg").write_text(
        " SURFACE    W41     CHK_LOC   : Synthetic warning\n"
        " ONSITE     Q61     OS_QA     : Synthetic QA note\n",
        encoding="latin-1",
    )
    pathlib.Path("stage1_ua.qa").write_text("SYNTHETIC\n", encoding="ascii")
    pathlib.Path("stage1_os.qa").write_text("SYNTHETIC\n", encoding="ascii")
    print(" AERMET FINISHED SUCCESSFULLY")
else:
    mode = pathlib.Path("FAKE_MODE").read_text().strip() if pathlib.Path("FAKE_MODE").exists() else "ok"
    if mode == "fail_exit0":
        pathlib.Path("stage3.out").write_text("  ERROR MESSAGES        1 MESSAGES\n", encoding="latin-1")
        pathlib.Path("stage3.msg").write_text(" METPREP    E72     PBL_TEST  : Synthetic fatal error\n", encoding="latin-1")
        print(" AERMET FINISHED UN-SUCCESSFULLY")
    else:
        pathlib.Path("stage3.out").write_text("  ERROR MESSAGES        0 MESSAGES\n", encoding="latin-1")
        pathlib.Path("stage3.msg").write_text(" METPREP    I70     PBL_TEST  : Synthetic ok\n", encoding="latin-1")
        pathlib.Path("aermod.sfc").write_text(
            "   21.150N   79.080E          UA_ID: 42867     SF_ID:          OS_ID: SITE01    VERSION: 26135\n"
            "25  1  1   1  1   -5.0  0.200 -9.000 -9.000 -999.   200.   50.0  0.250  1.20  0.22   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  0  NAD  NS\n"
            "25  1  1   1  2   -5.0  0.050 -9.000 -9.000 -999.   150.   20.0  0.250  1.20  0.22   0.00    0.0   10.0  292.0    2.0  0  0.00   55.  1013.  0  NAD  NS\n",
            encoding="ascii",
        )
        pathlib.Path("aermod.pfl").write_text(
            "25  1  1  1  10.0  1  180.0   3.00  293.0   99.0   99.0\n"
            "25  1  1  2  10.0  1    0.0   0.00  292.0   99.0   99.0\n",
            encoding="ascii",
        )
        print(" AERMET FINISHED SUCCESSFULLY")
"""
    fake_py.write_text(fake_script, encoding="utf-8")
    fake_exe = fake_bin / "aermet"
    fake_exe.write_text(f'#!/bin/sh\nexec {sys.executable} {fake_py} "$@"\n', encoding="utf-8")
    fake_exe.chmod(0o755)

    ua = tmp_path / "ua.fsl"
    ua.write_text("SYNTHETIC FSL\n", encoding="ascii")
    sf = tmp_path / "sf.ish"
    sf.write_text("SYNTHETIC ISHD\n", encoding="ascii")
    os_xl = tmp_path / "onsite.xlsx"
    pd.DataFrame({
        "datetime": ["2025-01-01 01:00", "2025-01-01 02:00"],
        "wd": [180.0, 190.0],
        "ws": [3.0, 0.0],
        "temp_c": [20.0, 19.0],
    }).to_excel(os_xl, index=False)

    res = run_aermet_workflow(
        bin_dir=fake_bin,
        output_dir=tmp_path / "aermet_out",
        start_date="2025/01/01",
        end_date="2025/01/01",
        upper_air_file=ua,
        upper_air_format="FSL",
        upper_air_station_id="42867",
        upper_air_lat=21.15,
        upper_air_lon=79.08,
        upper_air_elevation_m=310.0,
        gmt_to_lst_adj=-5,
        surface_file=sf,
        surface_format="ISHD",
        surface_station_id="42867",
        surface_lat=21.15,
        surface_lon=79.08,
        surface_elevation_m=310.0,
        surface_anemometer_height_m=10.0,
        onsite_excel_path=os_xl,
        onsite_station_id="SITE01",
        onsite_lat=21.15,
        onsite_lon=79.08,
        onsite_elevation_m=300.0,
        onsite_wind_height_m=10.0,
        onsite_temp_height_m=10.0,
        onsite_threshold_ms=0.5,
        site_char_frequency="ANNUAL",
        site_char_sectors=[(0.0, 360.0)],
        site_char_records=[(1, 1, 0.22, 1.20, 0.25)],
        surface_char_source="Site landuse survey",
        adj_ustar=False,
    )
    assert res["ok"] is True, res["errors"]
    assert res["gmt_to_lst_adj"] == -5
    assert res["adj_ustar"] is False
    assert res["surface_char_source"] == "Site landuse survey"
    assert res["calm_pct"] == pytest.approx(50.0)
    assert res["missing_pct"] == pytest.approx(0.0)
    assert len(res["stages"]) == 2
    assert [s["stage"] for s in res["stages"]] == [1, 3]
    assert not (Path(res["run_dir"]) / "stage2.inp").exists()

    s1_text = Path(res["stage1_inp"]).read_text(encoding="utf-8")
    assert "42867 21.15N 79.08E -5 310" in s1_text
    assert "SITE01 21.15N 79.08E 0 300" in s1_text
    assert "THRESHOLD  0.5" in s1_text
    assert "RANGE      WS 0 < 50 -999." in s1_text
    assert "OSHEIGHTS  10" in s1_text

    s3_text = Path(res["stage3_inp"]).read_text(encoding="utf-8")
    assert "SITE_CHAR  1 1 0.22 1.2 0.25" in s3_text
    assert "ADJ_U*" not in s3_text


def test_real_epa_aermet_run_skipped_without_epa_bin_dir():
    """Real EPA AERMET test must read EPA_BIN_DIR and skip when absent."""
    import os
    epa_bin_dir = os.environ.get("EPA_BIN_DIR", "").strip()
    if not epa_bin_dir:
        pytest.skip("EPA_BIN_DIR environment variable is not set")
    if find_aermet_executable(epa_bin_dir) is None:
        pytest.skip(f"No aermet executable found in EPA_BIN_DIR={epa_bin_dir}")
    pytest.skip("Real EPA AERMET test case fixture not yet bundled (scheduled for Phase 4)")


def test_aermet_adj_ustar_and_exit0_failure(tmp_path: Path):
    """Verify ADJ_U* is emitted only when enabled and exit-code-0 UN-SUCCESSFULLY is caught."""
    import os, sys

    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_py = tmp_path / "fake_aermet_fail.py"
    fake_script = r"""import pathlib, sys
deck = sys.argv[1]
if "stage1" in deck:
    pathlib.Path("stage1.out").write_text("  ERROR MESSAGES        0 MESSAGES\n", encoding="latin-1")
    pathlib.Path("stage1.msg").write_text("", encoding="latin-1")
    print(" AERMET FINISHED SUCCESSFULLY")
else:
    pathlib.Path("stage3.out").write_text("  ERROR MESSAGES        1 MESSAGES\n", encoding="latin-1")
    pathlib.Path("stage3.msg").write_text(" METPREP    E72     PBL_TEST  : Synthetic fatal\n", encoding="latin-1")
    print(" AERMET FINISHED UN-SUCCESSFULLY")
"""
    fake_py.write_text(fake_script, encoding="utf-8")
    fake_exe = fake_bin / "aermet"
    fake_exe.write_text(f'#!/bin/sh\nexec {sys.executable} {fake_py} "$@"\n', encoding="utf-8")
    fake_exe.chmod(0o755)

    ua = tmp_path / "ua.fsl"
    ua.write_text("SYNTHETIC FSL\n", encoding="ascii")
    sf = tmp_path / "sf.ish"
    sf.write_text("SYNTHETIC ISHD\n", encoding="ascii")
    os_xl = tmp_path / "onsite.xlsx"
    pd.DataFrame({
        "datetime": ["2025-01-01 01:00"],
        "wd": [180.0],
        "ws": [3.0],
        "temp_c": [20.0],
    }).to_excel(os_xl, index=False)

    res = run_aermet_workflow(
        bin_dir=fake_bin,
        output_dir=tmp_path / "aermet_out",
        start_date="2025/01/01",
        end_date="2025/01/01",
        upper_air_file=ua,
        upper_air_format="FSL",
        upper_air_station_id="42867",
        upper_air_lat=21.15,
        upper_air_lon=79.08,
        upper_air_elevation_m=310.0,
        gmt_to_lst_adj=-6,
        surface_file=sf,
        surface_format="ISHD",
        surface_station_id="42867",
        surface_lat=21.15,
        surface_lon=79.08,
        surface_elevation_m=310.0,
        surface_anemometer_height_m=10.0,
        onsite_excel_path=os_xl,
        onsite_station_id="SITE01",
        onsite_lat=21.15,
        onsite_lon=79.08,
        onsite_elevation_m=300.0,
        onsite_wind_height_m=10.0,
        onsite_temp_height_m=10.0,
        onsite_threshold_ms=0.5,
        site_char_frequency="ANNUAL",
        site_char_sectors=[(0.0, 360.0)],
        site_char_records=[(1, 1, 0.22, 1.20, 0.25)],
        surface_char_source="Site landuse survey",
        adj_ustar=True,
    )
    assert res["ok"] is False
    assert res["adj_ustar"] is True
    assert res["gmt_to_lst_adj"] == -6
    s3_text = Path(res["stage3_inp"]).read_text(encoding="utf-8")
    assert "METHOD     STABLEBL ADJ_U*" in s3_text
    assert any("E72" in e or "stage 3 failed" in e.lower() for e in res["errors"])


# =============================================================================
# Phase 4: Run Record Provenance & EPA Binary Version Tests
# =============================================================================


def test_run_record_sha256_and_version_mismatch_warning(tmp_path: Path):
    """Verify run_record.json records commit, pyaermod version, hashes, and version mismatch warning."""
    import json
    from aermod_qgis.core.run_record import (
        check_aermet_aermod_version_mismatch,
        sha256_file,
        write_run_record,
    )

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    aermod_exe = fake_bin / "aermod"
    aermod_exe.write_text("#!/bin/sh\necho 'Usage: AERMOD 26135'\n", encoding="ascii")
    aermod_exe.chmod(0o755)
    aermet_exe = fake_bin / "aermet"
    aermet_exe.write_text("SYNTHETIC AERMET BIN", encoding="ascii")

    sfc = tmp_path / "old_24142.sfc"
    sfc.write_text(
        "   21.150N   79.080E          UA_ID: 42867     SF_ID: 42867     OS_ID:          VERSION: 24142\n"
        "24  1  1   1  1   -5.0  0.200 -9.000 -9.000 -999.   200.   50.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  0  NAD  NS\n",
        encoding="ascii",
    )

    assert check_aermet_aermod_version_mismatch("24142", "26135") is not None
    assert check_aermet_aermod_version_mismatch("26135", "26135") is None

    run_dir = tmp_path / "rec_run"
    rec_path = write_run_record(
        run_dir,
        run_type="AERMOD",
        ok=False,
        bin_dir=fake_bin,
        crs="EPSG:32644",
        options={"pollutant": "PM10", "terrain_type": "FLAT"},
        input_files={"sfc": sfc},
        surface_char_source="User table 2025",
        warnings=["Sample warning"],
        errors=["Sample error"],
        aermet_sfc_file=sfc,
        probe_aermod=True,
    )
    assert rec_path.is_file()
    data = json.loads(rec_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == 1
    assert data["run_type"] == "AERMOD"
    assert data["pyaermod_version"] == "2.3.0"
    assert data["crs"] == "EPSG:32644"
    assert data["surface_char_source"] == "User table 2025"
    assert data["plugin_commit"]  # inside git repo
    assert data["epa_binaries"]["aermod"]["version"] == "26135"
    assert data["epa_binaries"]["aermod"]["sha256"] == sha256_file(aermod_exe)
    assert data["epa_binaries"]["aermet"]["version"] == "24142"
    assert data["epa_binaries"]["aermet"]["sha256"] == sha256_file(aermet_exe)
    assert data["input_files"]["sfc"]["sha256"] == sha256_file(sfc)
    assert any("mismatch" in w.lower() for w in data["warnings"])


def test_aermod_pipeline_writes_run_record_and_flags_mismatch(tmp_path: Path):
    """Verify run_aermod_pipeline writes run_record.json and keeps input/output artifacts."""
    import json, os, sys

    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_py = tmp_path / "fake_aermod_ver.py"
    fake_py.write_text(
        "import pathlib, sys\n"
        "if '--help' in sys.argv:\n"
        "    print('Usage: AERMOD 26135')\n"
        "    sys.exit(0)\n"
        "pathlib.Path('aermod.out').write_text(\n"
        "    ' *** AERMOD - VERSION 26135 ***\\n'\n"
        "    ' *** Message Summary : AERMOD Model Execution ***\\n'\n"
        "    ' A Total of     1 Fatal Error Message(s)\\n'\n"
        "    ' ******** FATAL ERROR MESSAGES ********\\n'\n"
        "    '    CO E100 SYNTAX   : Synthetic error\\n',\n"
        "    encoding='latin-1',\n"
        ")\n",
        encoding="utf-8",
    )
    fake_exe = fake_bin / "aermod"
    fake_exe.write_text(f'#!/bin/sh\nexec {sys.executable} {fake_py} "$@"\n', encoding="utf-8")
    fake_exe.chmod(0o755)

    sfc = tmp_path / "old.sfc"
    sfc.write_text(
        "   21.150N   79.080E          UA_ID: 42867     SF_ID: 42867     OS_ID:          VERSION: 24142\n"
        "24  1  1   1  1   -5.0  0.200 -9.000 -9.000 -999.   200.   50.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  0  NAD  NS\n",
        encoding="ascii",
    )
    pfl = tmp_path / "old.pfl"
    pfl.write_text("24  1  1  1  10.0  1  180.0  3.0  293.0  99.0  99.0\n", encoding="ascii")

    res = run_aermod_pipeline(
        sources_geojson_dict={
            "crs": "EPSG:32644",
            "POINT": [{
                "source_id": "S1", "x": 500000.0, "y": 2300000.0,
                "emis_rate": 1.0, "release_h": 30.0, "temp_k": 400.0,
                "exit_vel": 10.0, "diam_m": 1.0, "base_elev": 0.0,
            }],
        },
        sfc_path=sfc,
        pfl_path=pfl,
        dem_path=None,
        output_dir=tmp_path / "runs",
        bin_dir=fake_bin,
        terrain_type="FLAT",
    )
    assert res["ok"] is False
    assert res.get("run_record_path")
    rec_path = Path(res["run_record_path"])
    assert rec_path.is_file()
    run_dir = Path(res["run_dir"])
    assert (run_dir / "aermod.inp").is_file()
    assert (run_dir / "aermod.out").is_file()
    assert (run_dir / "old.sfc").is_file()
    assert (run_dir / "old.pfl").is_file()
    assert any("mismatch" in w.lower() for w in res["warnings"])
    data = json.loads(rec_path.read_text(encoding="utf-8"))
    assert data["epa_binaries"]["aermod"]["version"] == "26135"
    assert data["epa_binaries"]["aermet"]["version"] == "24142"
    assert any("mismatch" in w.lower() for w in data["warnings"])


# =============================================================================
# Regression Tests for Reviewer Findings (8 Bug Fixes)
# =============================================================================


def test_blank_pollutant_rate_not_filled_from_emis_rate_when_mixed(tmp_path: Path):
    """Bug 1: PM10=3, blank PM2.5, emis_rate=7 must FAIL for PM2.5 (never run at 7 g/s!)."""
    sfc = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl = tmp_path / "site.pfl"
    pfl.write_text("24  1  1  1  10.0  1  180.0  3.0  293.0  99.0  99.0\n", encoding="ascii")

    sources = {
        "crs": "EPSG:32644",
        "LINE": [{
            "source_id": "RD",
            "x_start": 500000.0, "y_start": 2300000.0,
            "x_end": 500500.0, "y_end": 2300000.0,
            "emis_rate": 7.0,
            "emis_pm10": 3.0,
            "emis_pm25": None,
            "emis_so2": None,
            "emis_nox": None,
            "width_m": 10.0,
            "release_h": 1.0,
        }],
    }
    ok_pm10, errs_pm10, _ = validate_aermod_pre_run(sources, sfc, pfl, pollutant="PM10")
    assert ok_pm10 is True, errs_pm10

    for pol, col in (("PM2.5", "emis_pm25"), ("SO2", "emis_so2"), ("NOx", "emis_nox")):
        ok_p, errs_p, _ = validate_aermod_pre_run(sources, sfc, pfl, pollutant=pol)
        assert ok_p is False, f"{pol} should have been blocked when {col} is blank"
        assert any(col in e for e in errs_p), errs_p

    # General emis_rate alone still works, but MUST emit a warning
    gen_only = {
        "crs": "EPSG:32644",
        "LINE": [{
            "source_id": "RD_GEN",
            "x_start": 500000.0, "y_start": 2300000.0,
            "x_end": 500500.0, "y_end": 2300000.0,
            "emis_rate": 5.0,
            "width_m": 10.0,
            "release_h": 1.0,
        }],
    }
    ok_g, errs_g, warns_g = validate_aermod_pre_run(gen_only, sfc, pfl, pollutant="PM2.5")
    assert ok_g is True, errs_g
    assert any("emis_rate" in w and "emis_pm25" in w for w in warns_g), warns_g


def test_bent_road_base_elev_conflicts_match_parent_id():
    """Bug 2: Bent road RD split into RD_1, RD_2 must match user_base_elevs['RD'] and preserve 380 m."""
    from aermod_qgis.core.terrain_prep import (
        apply_base_elev_choices,
        collect_user_base_elevs,
        detect_base_elev_conflicts,
    )

    sources = {
        "crs": "EPSG:32644",
        "LINE": [{
            "source_id": "RD",
            "vertices": [(500000.0, 2300000.0), (500500.0, 2300000.0), (500500.0, 2300500.0)],
            "emis_rate": 2.0, "width_m": 10.0, "release_h": 1.0, "base_elev": 380.0,
        }],
    }
    proj = build_aermod_project(
        sources_data=sources, sfc_filename="s.sfc", pfl_filename="s.pfl",
        pollutant="PM10", start_year=2024, terrain_type="ELEVATED",
    )
    assert len(proj.sources.sources) == 2
    assert [s.source_id for s in proj.sources.sources] == ["RD_1", "RD_2"]
    assert all(getattr(s, "_parent_source_id") == "RD" for s in proj.sources.sources)

    # Simulate AERMAP assigning 500 m to both segments
    for s in proj.sources.sources:
        s.base_elevation = 500.0

    user_elevs = collect_user_base_elevs(sources)
    assert user_elevs == {"RD": 380.0}

    conflicts = detect_base_elev_conflicts(proj, user_elevs)
    assert len(conflicts) == 2
    assert {c["parent_source_id"] for c in conflicts} == {"RD"}
    assert all(c["user_base_elev"] == 380.0 and c["aermap_base_elev"] == 500.0 for c in conflicts)

    # Choosing 'user' keyed by parent ID restores 380 m on EVERY segment
    apply_base_elev_choices(proj, conflicts, {"RD": "user"})
    assert all(s.base_elevation == 380.0 for s in proj.sources.sources)


def test_cancel_stops_aermap_and_aermet_subprocesses_and_unload(tmp_path: Path, monkeypatch):
    """Bug 3: Live cancellation kills sleeping fake AERMAP/AERMET processes; plugin.unload calls cancel_all_processes."""
    import os, sys, threading, time
    import aermod_qgis.core.terrain_prep as tp_mod
    from aermod_qgis.core.process_control import cancel_all_processes

    if os.name == "nt":
        pytest.skip("Fake POSIX shebang script not applicable on Windows")

    # 1. Cancel sleeping fake AERMAP
    def fake_prep(src, dst):
        Path(dst).write_text("SYNTHETIC DEM")
        return Path(dst)

    def fake_inspect(dem_p, bounds, margin_m=0.0, expected_datum=None, project_crs=None):
        return {
            "path": str(dem_p), "extent": (490000.0, 2290000.0, 510000.0, 2310000.0),
            "resolution": (30.0, 30.0), "datum": "WGS84", "vertical_unit": "metre",
            "void_count": 0, "covers_project": True, "warnings": [], "errors": [],
        }

    monkeypatch.setattr(tp_mod, "prepare_dem_with_gdal", fake_prep)
    monkeypatch.setattr(tp_mod, "inspect_and_validate_dem", fake_inspect)

    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    pid_aermap = tmp_path / "aermap.pid"
    sleeper_map = tmp_path / "sleep_map.py"
    sleeper_map.write_text(
        f"import os, pathlib, time\npathlib.Path({str(pid_aermap)!r}).write_text(str(os.getpid()))\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    exe_map = fake_bin / "aermap"
    exe_map.write_text(f"#!/bin/sh\nexec {sys.executable} {sleeper_map}\n", encoding="utf-8")
    exe_map.chmod(0o755)

    proj = build_aermod_project(
        sources_data={"crs": "EPSG:32644", "POINT": [{"source_id": "S1", "x": 500000.0, "y": 2300000.0, "emis_rate": 1.0, "release_h": 30.0, "temp_k": 400.0, "exit_vel": 10.0, "diam_m": 1.0}]},
        sfc_filename="s.sfc", pfl_filename="s.pfl", pollutant="PM10",
        grid_spacing=1000.0, grid_radius=500.0, start_year=2024, terrain_type="ELEVATED",
    )
    dem = tmp_path / "d.tif"
    dem.write_text("SYNTHETIC")
    ev_map = threading.Event()
    box_map = {}

    def _run_map():
        box_map["res"] = tp_mod.run_aermap_for_project(
            project=proj, dem_path=dem, aermap_exe=exe_map,
            run_dir=tmp_path / "map_run", crs_name="EPSG:32644", cancel_event=ev_map,
        )

    tm = threading.Thread(target=_run_map)
    tm.start()
    deadline = time.time() + 5.0
    while not pid_aermap.is_file() and time.time() < deadline:
        time.sleep(0.05)
    assert pid_aermap.is_file()
    child_map_pid = int(pid_aermap.read_text().strip())
    ev_map.set()
    tm.join(timeout=5.0)
    assert not tm.is_alive()
    assert box_map["res"]["ok"] is False and box_map["res"]["cancelled"] is True
    try:
        os.kill(child_map_pid, 0)
        pytest.fail(f"AERMAP child PID {child_map_pid} still alive after cancel")
    except ProcessLookupError:
        pass

    # 2. Cancel sleeping fake AERMET via cancel_all_processes()
    pid_aermet = tmp_path / "aermet.pid"
    sleeper_met = tmp_path / "sleep_met.py"
    sleeper_met.write_text(
        f"import os, pathlib, time\npathlib.Path({str(pid_aermet)!r}).write_text(str(os.getpid()))\ntime.sleep(30)\n",
        encoding="utf-8",
    )
    exe_met = fake_bin / "aermet"
    exe_met.write_text(f"#!/bin/sh\nexec {sys.executable} {sleeper_met}\n", encoding="utf-8")
    exe_met.chmod(0o755)
    ua = tmp_path / "ua.fsl"
    ua.write_text("SYNTHETIC\n")
    sf = tmp_path / "sf.ish"
    sf.write_text("SYNTHETIC\n")
    box_met = {}

    def _run_met():
        box_met["res"] = run_aermet_workflow(
            bin_dir=fake_bin, output_dir=tmp_path / "met_run",
            start_date="2025/01/01", end_date="2025/01/01",
            upper_air_file=ua, upper_air_format="FSL", upper_air_station_id="42867",
            upper_air_lat=21.15, upper_air_lon=79.08, upper_air_elevation_m=310.0,
            gmt_to_lst_adj=-5,
            surface_file=sf, surface_format="ISHD", surface_station_id="42867",
            surface_lat=21.15, surface_lon=79.08, surface_elevation_m=310.0,
            surface_anemometer_height_m=10.0,
            site_char_frequency="ANNUAL", site_char_sectors=[(0.0, 360.0)],
            site_char_records=[(1, 1, 0.2, 1.2, 0.3)], surface_char_source="test",
        )

    tmet = threading.Thread(target=_run_met)
    tmet.start()
    deadline = time.time() + 5.0
    while not pid_aermet.is_file() and time.time() < deadline:
        time.sleep(0.05)
    assert pid_aermet.is_file()
    child_met_pid = int(pid_aermet.read_text().strip())
    assert cancel_all_processes() >= 1
    tmet.join(timeout=5.0)
    assert not tmet.is_alive()
    assert box_met["res"]["ok"] is False
    try:
        os.kill(child_met_pid, 0)
        pytest.fail(f"AERMET child PID {child_met_pid} still alive after cancel_all_processes")
    except ProcessLookupError:
        pass

    # 3. Verify plugin.unload() calls cancel_all_processes() as well as stop_active_runs()
    import aermod_qgis.plugin as plugin_mod
    import aermod_qgis.core.process_control as pc_mod
    import pyaermod.runner as runner_mod
    called = []
    monkeypatch.setattr(runner_mod, "stop_active_runs", lambda: called.append("aermod"))
    monkeypatch.setattr(pc_mod, "cancel_all_processes", lambda: called.append("procs") or 0)
    plugin_mod.AermodQgisPlugin(None).unload()
    assert "aermod" in called and "procs" in called


def test_flat_mode_disables_dfault():
    """Bug 4: AERMOD ignores FLAT under DFAULT (W206); FLAT must omit DFAULT on MODELOPT."""
    proj = build_aermod_project(
        sources_data={
            "crs": "EPSG:32644",
            "POINT": [{"source_id": "S1", "x": 500000.0, "y": 2300000.0, "emis_rate": 1.0, "release_h": 30.0, "temp_k": 400.0, "exit_vel": 10.0, "diam_m": 1.0}],
        },
        sfc_filename="s.sfc", pfl_filename="s.pfl", pollutant="PM10",
        start_year=2024, terrain_type="FLAT", regulatory_default=True,
    )
    inp = proj.to_aermod_input()
    modelopt_line = [ln for ln in inp.splitlines() if "MODELOPT" in ln][0]
    assert "FLAT" in modelopt_line
    assert "DFAULT" not in modelopt_line


def test_transform_bounds_for_latlon_dem():
    """Bug 5: Geographic EPSG:4326 DEMs must compare transformed lat/lon bounds instead of meters."""
    from pyproj import CRS
    from aermod_qgis.core.terrain_prep import _transform_bounds

    # Synthetic UTM Zone 44N coordinates (~24.2 N, 82.6 E)
    utm_bounds = (660000.0, 2675000.0, 665000.0, 2680000.0)
    lon_min, lat_min, lon_max, lat_max = _transform_bounds(utm_bounds, "EPSG:32644", CRS.from_epsg(4326))
    assert 82.0 < lon_min < lon_max < 83.5
    assert 23.5 < lat_min < lat_max < 25.0


def test_scan_dem_voids_catches_undeclared_sentinels():
    """Bug 6: Undeclared -32768 / -9999 voids pass through unless explicitly scanned."""
    from aermod_qgis.core.terrain_prep import _scan_dem_voids

    clean = np.array([[300.0, 310.0], [320.0, 330.0]])
    assert _scan_dem_voids(clean, None) == (0, 0, "")

    srtm_void = np.array([[300.0, -32768.0], [320.0, -9999.0]])
    decl, undecl, detail = _scan_dem_voids(srtm_void, None)
    assert decl == 0 and undecl == 2 and "-32768.0" in detail

    declared = np.array([[300.0, -9999.0], [320.0, 330.0]])
    decl2, undecl2, _ = _scan_dem_voids(declared, -9999.0)
    assert decl2 == 1 and undecl2 == 0


def test_compute_sfc_stats_counts_missing_pbl_hours(tmp_path: Path):
    """Bug 7: Hours with valid ws but missing H=-999 / u*=-9 / L=-99999 must count toward missing_pct."""
    from aermod_qgis.core.aermet_workflow import _compute_sfc_stats

    sfc = tmp_path / "pbl_miss.sfc"
    lines = [
        "   24.200N   82.600E          UA_ID: 42867     SF_ID: 42867     OS_ID:          VERSION: 26135",
    ]
    # 79 valid hours + 21 missing PBL hours (ws valid = 3.0 m/s, H = -999, u* = -9, L = -99999)
    for i in range(100):
        day = 1 + (i // 24)
        hr = 1 + (i % 24)
        if i < 21:
            lines.append(f"25  1 {day:2d}  {day:2d} {hr:2d} -999.0 -9.000 -9.000 -9.000 -999.  -999. -99999.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  99  NAD  NS")
        else:
            lines.append(f"25  1 {day:2d}  {day:2d} {hr:2d}   15.0  0.250  0.600  0.005  400.   250.  -40.0  0.100  1.00  0.15   3.00  180.0   10.0  293.0    2.0  0  0.00   50.  1013.  2  NAD  NS")
    sfc.write_text("\n".join(lines) + "\n", encoding="ascii")

    stats = _compute_sfc_stats(sfc)
    assert stats["missing_ws_pct"] == 0.0
    assert stats["missing_h_pct"] == 21.0
    assert stats["missing_ustar_pct"] == 21.0
    assert stats["missing_l_pct"] == 21.0
    assert stats["missing_any_pct"] == 21.0


def test_onsite_excel_alone_rejected_without_cloud_source(tmp_path: Path):
    """Bug 8: On-site Excel alone (no SURFACE file) must stop because it provides no cloud/radiation source."""
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    exe = fake_bin / "aermet"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    exe.chmod(0o755)
    ua = tmp_path / "ua.fsl"
    ua.write_text("SYNTHETIC\n")
    os_xl = tmp_path / "onsite.xlsx"
    pd.DataFrame({
        "datetime": ["2025-01-01 01:00"],
        "wd": [180.0], "ws": [3.0], "temp_c": [20.0],
    }).to_excel(os_xl, index=False)

    res = run_aermet_workflow(
        bin_dir=fake_bin, output_dir=tmp_path / "out",
        start_date="2025/01/01", end_date="2025/01/01",
        upper_air_file=ua, upper_air_format="FSL", upper_air_station_id="42867",
        upper_air_lat=24.2, upper_air_lon=82.6, upper_air_elevation_m=310.0,
        gmt_to_lst_adj=-5,
        onsite_excel_path=os_xl, onsite_station_id="SITE01",
        onsite_lat=24.2, onsite_lon=82.6, onsite_elevation_m=300.0,
        onsite_wind_height_m=10.0, onsite_temp_height_m=10.0, onsite_threshold_ms=0.5,
        site_char_frequency="ANNUAL", site_char_sectors=[(0.0, 360.0)],
        site_char_records=[(1, 1, 0.2, 1.2, 0.3)], surface_char_source="test",
    )
    assert res["ok"] is False
    assert any("cloud" in e.lower() for e in res["errors"]), res["errors"]


def test_discrete_receptors_inp_aermap_and_excel_roundtrip(tmp_path: Path):
    """Feature 1: Discrete receptors (DISCCART) work in AERMODProject, AERMAPProject, and Excel round-trip."""
    from pyaermod.aermap import AERMAPProject
    from aermod_qgis.core.aermod_runner import build_aermod_project
    from aermod_qgis.core.source_excel import export_sources_to_excel, import_sources_from_excel

    data = {
        "crs": "EPSG:32644",
        "POINT": [{
            "source_id": "STK1", "src_group": "PLANT", "x": 650000.0, "y": 2670000.0,
            "emis_pm10": 5.0, "release_h": 30.0, "temp_k": 400.0, "exit_vel": 12.0, "diam_m": 2.0, "base_elev": 300.0,
        }],
        "RECEPTOR": [
            {"receptor_id": "REC1", "x": 651000.0, "y": 2670500.0, "z_elev": 305.0, "z_hill": 310.0, "z_flag": 1.5, "label": "Station A"},
            {"receptor_id": "REC2", "x": 649200.0, "y": 2669800.0, "z_elev": 298.0, "z_hill": 300.0, "z_flag": 0.0, "label": "Station B"},
        ],
    }

    # Pre-run validation passes
    ok, errs, _ = validate_aermod_pre_run(data, pollutant="PM10")
    assert ok, errs

    # Build project and verify DISCCART lines in aermod.inp
    proj = build_aermod_project(data, "site.sfc", "site.pfl", pollutant="PM10", start_year=2025)
    assert len(proj.receptors.discrete_receptors) == 2
    inp = proj.to_aermod_input()
    assert "DISCCART" in inp
    assert "651000.0000" in inp
    assert "2670500.0000" in inp

    # Verify AERMAPProject includes discrete receptors
    aermap_proj = AERMAPProject.from_aermod_project(proj, dem_files=["dem.tif"], utm_zone=44, datum="WGS84", buffer=None)
    aermap_inp = aermap_proj.to_aermap_input()
    assert "651000" in aermap_inp and "649200" in aermap_inp

    # Excel round-trip preserves RECEPTOR sheet
    xl = tmp_path / "sources_with_receptors.xlsx"
    export_sources_to_excel(data, xl)
    reimported = import_sources_from_excel(xl, strict=True)
    assert len(reimported["RECEPTOR"]) == 2
    assert reimported["RECEPTOR"][0]["receptor_id"] == "REC1"
    assert abs(reimported["RECEPTOR"][0]["x"] - 651000.0) < 1e-6
    assert abs(reimported["RECEPTOR"][0]["z_flag"] - 1.5) < 1e-6

    # Missing receptor coordinate must fail validation
    bad_data = dict(data, RECEPTOR=[{"receptor_id": "BAD_R", "x": None, "y": 2670000.0}])
    ok_bad, errs_bad, _ = validate_aermod_pre_run(bad_data, pollutant="PM10")
    assert not ok_bad
    assert any("BAD_R" in e for e in errs_bad)


def test_rotated_openpit_fit_and_inp_angle(tmp_path: Path):
    """Feature 2: Rotated OPENPIT polygons fit exact AERMOD angle, corner, dimensions, and area."""
    import math
    from pyaermod.validator import Validator
    from aermod_qgis.core.terrain_prep import (
        check_non_rectangular_openpits,
        fit_rotated_openpit,
        openpit_corners_from_params,
    )
    from aermod_qgis.core.aermod_runner import build_aermod_project

    # Build a 400 x 200 m pit rotated 30 degrees clockwise from North
    x_sw_true, y_sw_true = 650000.0, 2670000.0
    x_dim_true, y_dim_true, angle_true = 400.0, 200.0, 30.0
    corners = openpit_corners_from_params(x_sw_true, y_sw_true, x_dim_true, y_dim_true, angle_true)

    fit = fit_rotated_openpit(corners)
    assert fit["is_rectangular"] is True
    assert fit["is_rotated"] is True
    assert abs(fit["angle"] - 30.0) < 0.05
    assert abs(fit["x_dimension"] - 400.0) < 0.05
    assert abs(fit["y_dimension"] - 200.0) < 0.05
    assert abs(fit["modeled_area"] - 80000.0) < 1.0
    assert fit["area_diff_pct"] < 0.01

    sources = {
        "crs": "EPSG:32644",
        "OPENPIT": [{
            "source_id": "RPIT1", "src_group": "MINE",
            "emis_pm10": 8.0, "release_h": 0.0, "pit_depth": 20.0, "base_elev": 300.0,
            "vertices": corners,
        }],
    }
    assert check_non_rectangular_openpits(sources) == []
    proj = build_aermod_project(sources, "site.sfc", "site.pfl", pollutant="PM10", start_year=2025)
    pit_src = proj.sources.sources[0]
    assert abs(pit_src.angle - 30.0) < 0.05
    assert abs(pit_src.emission_rate - (8.0 / 80000.0)) < 1e-8

    # Verify exact corner round-trip against pyaermod.Validator._openpit_vertices
    rebuilt = Validator._openpit_vertices(pit_src)
    for ox, oy in corners:
        assert min(math.hypot(ox - rx, oy - ry) for rx, ry in rebuilt) < 0.05

    inp = proj.to_aermod_input()
    assert "OPENPIT" in inp
    assert "30.00" in inp

    # Explicit angle with center coordinates (no vertices)
    center_sources = {
        "crs": "EPSG:32644",
        "OPENPIT": [{
            "source_id": "RPIT2", "x": 650200.0, "y": 2670100.0,
            "x_dimension": 300.0, "y_dimension": 150.0, "angle": -25.0,
            "emis_pm10": 4.5, "release_h": 0.0, "pit_depth": 15.0,
        }],
    }
    ok_c, errs_c, _ = validate_aermod_pre_run(center_sources, pollutant="PM10")
    assert ok_c, errs_c
    proj_c = build_aermod_project(center_sources, "site.sfc", "site.pfl", pollutant="PM10", start_year=2025)
    assert abs(proj_c.sources.sources[0].angle - (-25.0)) < 0.01


def test_volume_source_haul_road_and_parent_mapping():
    """Feature 3: LINE source with road_mode='VOLUME' generates spaced VolumeSource elements preserving total g/s."""
    from pyaermod import VolumeSource
    from aermod_qgis.core.aermod_runner import build_aermod_project
    from aermod_qgis.core.terrain_prep import apply_base_elev_choices, detect_base_elev_conflicts

    # L-shaped bent road: 300 m east + 200 m north = 500 m total
    road = {
        "crs": "EPSG:32644",
        "LINE": [{
            "source_id": "HAULRD", "src_group": "HAULAGE",
            "vertices": [(650000.0, 2670000.0), (650300.0, 2670000.0), (650300.0, 2670200.0)],
            "emis_pm10": 10.0, "release_h": 3.0, "init_sy": 6.0, "init_sz": 2.5,
            "width_m": 12.0, "base_elev": 310.0,
            "road_mode": "VOLUME", "vol_spacing": 100.0,
        }],
    }
    ok, errs, _ = validate_aermod_pre_run(road, pollutant="PM10")
    assert ok, errs

    proj = build_aermod_project(road, "site.sfc", "site.pfl", pollutant="PM10", start_year=2025)
    vols = proj.sources.sources
    assert len(vols) == 5
    assert all(isinstance(v, VolumeSource) for v in vols)
    assert all(len(v.source_id) <= 12 for v in vols)
    assert len({v.source_id for v in vols}) == 5
    assert abs(sum(v.emission_rate for v in vols) - 10.0) < 1e-9
    assert all(v._parent_source_id == "HAULRD" for v in vols)
    assert all(v.initial_lateral_dimension == 6.0 for v in vols)
    assert all(v.initial_vertical_dimension == 2.5 for v in vols)

    # SRCGROUP includes every generated volume ID
    grp_defs = {g.group_name: g.member_source_ids for g in proj.sources.group_definitions}
    assert "HAULAGE" in grp_defs
    assert set(grp_defs["HAULAGE"]) == {v.source_id for v in vols}

    # AERMAP base_elev conflict detection maps volumes back to parent HAULRD
    for v in vols:
        v.base_elevation = 335.0
    conflicts = detect_base_elev_conflicts(proj, {"HAULRD": 310.0})
    assert len(conflicts) == 5
    apply_base_elev_choices(proj, conflicts, "user")
    assert all(v.base_elevation == 310.0 for v in vols)

    # Missing vol_spacing must fail pre-run validation
    bad_road = {
        "crs": "EPSG:32644",
        "LINE": [{
            "source_id": "HAULRD", "vertices": [(650000.0, 2670000.0), (650200.0, 2670000.0)],
            "emis_pm10": 5.0, "release_h": 2.0, "init_sy": 5.0, "init_sz": 2.0,
            "road_mode": "VOLUME", "vol_spacing": None,
        }],
    }
    ok_b, errs_b, _ = validate_aermod_pre_run(bad_road, pollutant="PM10")
    assert not ok_b
    assert any("vol_spacing" in e for e in errs_b)


def test_particle_and_gas_deposition_and_run_record(tmp_path: Path):
    """Feature 4: Particle and gas deposition validation, deck emission, ALPHA switch, and run_record.json."""
    import json
    from aermod_qgis.core.aermod_runner import build_aermod_project, parse_deposition_config

    sources = {
        "crs": "EPSG:32644",
        "POINT": [{
            "source_id": "STK1", "x": 650000.0, "y": 2670000.0,
            "emis_pm10": 5.0, "emis_so2": 3.0,
            "release_h": 35.0, "temp_k": 410.0, "exit_vel": 14.0, "diam_m": 2.0, "base_elev": 300.0,
        }],
        "RECEPTOR": [{"receptor_id": "R1", "x": 650500.0, "y": 2670500.0}],
    }

    # 1. Particle deposition (DEPOS, DDEP, WDEP)
    p_cfg = {
        "mode": "PARTICLE",
        "deposition_outputs": ["DEPOS", "DDEP", "WDEP"],
        "diameters": "2.5, 10.0",
        "mass_fractions": "0.4, 0.6",
        "densities": "1.0, 1.0",
        "diameter_convention": "stokes",
    }
    ok_p, errs_p, _ = validate_aermod_pre_run(sources, pollutant="PM10", deposition_config=p_cfg)
    assert ok_p, errs_p
    proj_p = build_aermod_project(sources, "site.sfc", "site.pfl", pollutant="PM10", start_year=2025, deposition_config=p_cfg)
    inp_p = proj_p.to_aermod_input()
    assert "DEPOS" in inp_p and "DDEP" in inp_p and "WDEP" in inp_p
    assert "PARTDIAM" in inp_p and "MASSFRAX" in inp_p and "PARTDENS" in inp_p
    assert "DFAULT" in inp_p

    # Aerodynamic diameters with density != 1.0 trigger warning
    _, _, _, errs_a, warns_a = parse_deposition_config({
        "mode": "PARTICLE", "deposition_outputs": ["DDEP"],
        "diameters": [2.5, 10.0], "mass_fractions": [0.5, 0.5], "densities": [2.5, 2.5],
        "diameter_convention": "aerodynamic",
    })
    assert not errs_a
    assert any("aerodynamic" in w.lower() for w in warns_a)

    # Output flags with mode=NONE rejected
    _, _, _, errs_n, _ = parse_deposition_config({"mode": "NONE", "deposition_outputs": ["DEPOS"]})
    assert errs_n

    # 2. Gas deposition requires ALPHA (disables DFAULT)
    g_cfg = {
        "mode": "GAS",
        "deposition_outputs": ["DDEP"],
        "diffusivity": 0.12,
        "diffusivity_water": 1.5e-5,
        "cuticular_resistance": 200.0,
        "henry_constant": 1.2,
    }
    ok_g, errs_g, warns_g = validate_aermod_pre_run(sources, pollutant="SO2", deposition_config=g_cfg)
    assert ok_g, errs_g
    assert any("ALPHA" in w for w in warns_g)
    proj_g = build_aermod_project(sources, "site.sfc", "site.pfl", pollutant="SO2", start_year=2025, deposition_config=g_cfg)
    inp_g = proj_g.to_aermod_input()
    assert "GASDEPOS" in inp_g
    assert "ALPHA" in inp_g
    assert "DFAULT" not in inp_g

    # Missing gas parameters rejected
    _, _, _, errs_gm, _ = parse_deposition_config({"mode": "GAS", "deposition_outputs": ["DDEP"], "diffusivity": 0.1})
    assert len(errs_gm) == 3

    # 3. run_record.json records deposition_config and discrete_receptor_count
    sfc_file = _write_synthetic_sfc(tmp_path / "site.sfc", 2025)
    pfl_file = tmp_path / "site.pfl"
    pfl_file.write_text("DUMMY PFL\n")
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    fake_aermod = fake_bin / "aermod"
    fake_aermod.write_text(
        "#!/bin/sh\n"
        "echo '*** AERMOD Finishes Successfully ***' > aermod.out\n"
        "echo '   Total Number of Fatal Error Messages:         0' >> aermod.out\n"
        "echo '   Total Number of Warning Messages:             0' >> aermod.out\n"
        "echo '   Total Number of Informational Messages:       0' >> aermod.out\n"
        "exit 1\n"
    )
    fake_aermod.chmod(0o755)
    res = run_aermod_pipeline(
        sources_geojson_dict=sources, sfc_path=sfc_file, pfl_path=pfl_file,
        dem_path=None, output_dir=tmp_path / "dep_run", bin_dir=fake_bin,
        pollutant="SO2", terrain_type="FLAT", deposition_config=g_cfg,
    )
    assert "ALPHA enabled (required for GASDEPOS)" in res["non_default_options"]
    rec = json.loads(Path(res["run_record_path"]).read_text(encoding="utf-8"))
    assert rec["options"]["discrete_receptor_count"] == 1
    assert rec["options"]["deposition_config"]["mode"] == "GAS"

