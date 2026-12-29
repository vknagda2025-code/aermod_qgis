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
from aermod_qgis.core.met_converter import (
    excel_to_sfc_pfl,
    validate_met_excel,
    validate_and_clean_met_dataframe,
    _interpolate_wind_direction,
    MetValidationError,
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

    point_fields = get_schema_field_names("POINT")
    assert point_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "temp_k", "exit_vel", "diam_m", "base_elev"
    ]

    line_fields = get_schema_field_names("LINE")
    assert line_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "init_sy", "init_sz", "width_m", "base_elev"
    ]

    area_fields = get_schema_field_names("AREAPOLY")
    assert area_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "init_sz", "base_elev"
    ]

    pit_fields = get_schema_field_names("OPENPIT")
    assert pit_fields == [
        "source_id", "src_group", "emis_rate", "emis_pm10", "emis_pm25", "emis_so2", "emis_nox",
        "release_h", "pit_depth", "base_elev"
    ]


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
# 2. Meteorological Converter Tests
# =============================================================================
def test_excel_to_sfc_pfl_24hr_synthetic(tmp_path: Path):
    """Create a synthetic 24-hr Excel file, convert to .sfc/.pfl, and verify records."""
    dates = pd.date_range("2024-01-01 00:00:00", periods=24, freq="h")
    # Synthetic weather dataset with variations, calms, and missing cloud cover
    df = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0 + 10.0 * i for i in range(24)],
        "ws": [0.1 if i == 0 else 1.0 + 0.3 * i for i in range(24)],  # Row 0 tests calm wind speed clip
        "temp_c": [10.0 + 8.0 * np.sin(np.pi * i / 24) for i in range(24)],
        "rh": [85.0 - 15.0 * np.sin(np.pi * i / 24) for i in range(24)],
        "cloud": [np.nan if i == 0 else 2.0 + 0.3 * i for i in range(24)],  # Row 0 tests missing cloud
    })

    xlsx_path = tmp_path / "met.xlsx"
    df.to_excel(xlsx_path, index=False)

    out_dir = tmp_path / "met_out"
    sfc_path, pfl_path = excel_to_sfc_pfl(
        xlsx_path=xlsx_path,
        out_dir=out_dir,
        lat=37.7749,
        lon=-122.4194,
        site_name="TESTSITE",
    )

    # 1. Assert both files exist
    assert sfc_path.is_file(), f"Surface file was not created: {sfc_path}"
    assert pfl_path.is_file(), f"Profile file was not created: {pfl_path}"

    # 2. Read with pyaermod parser and verify exactly 24 data rows
    sfc_parsed = read_surface_file(sfc_path)
    pfl_parsed = read_profile_file(pfl_path)

    sfc_df = sfc_parsed["data"]
    pfl_df = pfl_parsed["data"]

    assert len(sfc_df) == 24, f"Expected 24 SFC rows, got {len(sfc_df)}"
    assert len(pfl_df) == 24, f"Expected 24 PFL rows, got {len(pfl_df)}"

    # 3. Assert NO NaN values in either parsed dataset
    assert sfc_df.isna().sum().sum() == 0, "SFC data contains unexpected NaN values"
    assert pfl_df.isna().sum().sum() == 0, "PFL data contains unexpected NaN values"

    # 4. Verify 1-24 hour convention
    assert sfc_df["hour"].min() == 1
    assert sfc_df["hour"].max() == 24
    assert pfl_df["hour"].min() == 1
    assert pfl_df["hour"].max() == 24

    # 5. Verify calm wind speed preservation for native AERMOD calm-hour handling
    assert pytest.approx(sfc_df.iloc[0]["wind_speed"], 0.01) == 0.1
    assert pytest.approx(pfl_df.iloc[0]["wind_speed"], 0.01) == 0.1

    # 6. Verify header coordinates
    hdr = sfc_parsed["header"]
    assert pytest.approx(hdr.latitude, 0.001) == 37.775
    assert pytest.approx(hdr.longitude, 0.001) == -122.419


def test_excel_to_sfc_pfl_missing_columns(tmp_path: Path):
    """Verify that clear error messages are raised when required columns are missing."""
    df_incomplete = pd.DataFrame({
        "datetime": pd.date_range("2024-01-01", periods=5, freq="h"),
        "temp_c": [20.0] * 5,
    })
    xlsx_path = tmp_path / "bad_met.xlsx"
    df_incomplete.to_excel(xlsx_path, index=False)

    with pytest.raises(ValueError) as excinfo:
        excel_to_sfc_pfl(xlsx_path, tmp_path, 35.0, -120.0)
    assert "Missing required meteorological column" in str(excinfo.value)


def test_excel_to_sfc_pfl_absurd_data_points_to_exact_rows(tmp_path: Path):
    """Verify that absurd or corrupted meteorological data raises MetValidationError and points to exact Excel row numbers."""
    # Excel rows:
    # Row 1: Header
    # Row 2 (Index 0): Valid
    # Row 3 (Index 1): Unparseable date 'CORRUPT_DATE'
    # Row 4 (Index 2): Temperature 310 K (>180°C, Kelvin entered instead of Celsius)
    # Row 5 (Index 3): Negative wind speed -4.5 m/s
    df_absurd = pd.DataFrame({
        "datetime": ["2024-01-01 01:00", "CORRUPT_DATE", "2024-01-01 03:00", "2024-01-01 04:00"],
        "wd": [180.0, 200.0, 450.0, 90.0],
        "ws": [2.5, 3.0, 15.0, -4.5],
        "temp_c": [22.0, 24.0, 310.0, 20.0],
        "rh": [60.0, 65.0, 150.0, 50.0],
        "cloud": [2.0, 3.0, 1.0, 0.0],
    })

    xlsx_path = tmp_path / "absurd_met.xlsx"
    df_absurd.to_excel(xlsx_path, index=False)

    # 1. Test standalone audit function
    report = validate_met_excel(xlsx_path)
    assert report.is_valid is False
    assert len(report.fatal_errors) >= 3

    # Check exact Excel row pointers
    fatal_rows = [f.excel_row for f in report.fatal_errors]
    assert 3 in fatal_rows  # Row 3: CORRUPT_DATE
    assert 4 in fatal_rows  # Row 4: 310°C Kelvin
    assert 5 in fatal_rows  # Row 5: -4.5 m/s negative ws

    # Check that error descriptions are clear and informative
    summary = report.summary_text()
    assert "[Excel Row 3]" in summary
    assert "[Excel Row 4]" in summary
    assert "[Excel Row 5]" in summary
    assert "Kelvin" in summary
    assert "Negative wind speed" in summary

    # 2. Test excel_to_sfc_pfl raises MetValidationError
    with pytest.raises(MetValidationError) as excinfo:
        excel_to_sfc_pfl(xlsx_path, tmp_path, lat=28.6139, lon=77.2090)

    err = excinfo.value
    assert hasattr(err, "report")
    assert any(f.excel_row == 3 for f in err.errors)
    assert any(f.excel_row == 4 for f in err.errors)
    assert any(f.excel_row == 5 for f in err.errors)


def test_excel_to_sfc_pfl_recovers_sentinels_and_calms(tmp_path: Path):
    """Verify that isolated -999 sentinels and 'CALM' strings are auto-corrected with audit warnings."""
    dates = pd.date_range("2024-01-01 00:00:00", periods=24, freq="h")
    df_sentinels = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0 if i != 2 else -999.0 for i in range(24)],  # Row 4 has -999
        "ws": ["CALM" if i == 0 else (1.5 if i != 5 else -999.0) for i in range(24)],
        "temp_c": [20.0 if i != 3 else -999.0 for i in range(24)],
        "rh": [60.0 for _ in range(24)],
        "cloud": [3.0 for _ in range(24)],
    })

    xlsx_path = tmp_path / "sentinels_met.xlsx"
    df_sentinels.to_excel(xlsx_path, index=False)

    out_dir = tmp_path / "recovered_out"
    sfc_p, pfl_p = excel_to_sfc_pfl(xlsx_path, out_dir, lat=20.0, lon=78.0)

    assert sfc_p.is_file()
    assert pfl_p.is_file()

    # Verify no NaN values remained after interpolation
    parsed_sfc = read_surface_file(sfc_p)
    assert parsed_sfc["data"].isna().sum().sum() == 0
    # Calm was converted to 0.5
    assert parsed_sfc["data"].iloc[0]["wind_speed"] >= 0.5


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

    # Fallback to general emis_rate only when pollutant rate is missing/None
    attrs_fallback = {"emis_rate": 10.0, "emis_pm10": 2.5}
    assert get_effective_emission_rate(attrs_fallback, "SO2") == 10.0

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


def test_vector_wind_direction_interpolation():
    """Verify that vector wind direction interpolation wraps properly across 360/0 deg."""
    # 350 deg and 10 deg midpoint across north must be 360/0 deg, NOT 180 deg
    s = pd.Series([350.0, np.nan, 10.0])
    interp = _interpolate_wind_direction(s, limit=1)
    assert pytest.approx(interp.iloc[1], 0.1) == 360.0


def test_cloud_cover_oktas_to_tenths(tmp_path: Path):
    """Verify that cloud cover in oktas (0-8) scales so 8 oktas becomes 10 tenths,
    and tenths (e.g. 7 tenths) are preserved as 7 tenths without false scaling."""
    dates = pd.date_range("2024-01-01 00:00:00", periods=24, freq="h")

    # 1. Column with explicit oktas header
    df_oktas = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0] * 24,
        "ws": [3.0] * 24,
        "temp_c": [20.0] * 24,
        "rh": [60.0] * 24,
        "cloud (oktas)": [8.0] * 24,  # 8 oktas = overcast
    })
    xlsx_oktas = tmp_path / "met_oktas.xlsx"
    df_oktas.to_excel(xlsx_oktas, index=False)
    sfc_path, _ = excel_to_sfc_pfl(xlsx_oktas, tmp_path / "met_out_oktas", lat=20.0, lon=78.0)
    sfc_parsed = read_surface_file(sfc_path)
    assert (sfc_parsed["data"]["ccvr"] == 10).all()

    # 2. Column with 'cloud cover (tenths)' having value 7 tenths: must STAY 7 (not become 9!)
    df_tenths = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0] * 24,
        "ws": [3.0] * 24,
        "temp_c": [20.0] * 24,
        "rh": [60.0] * 24,
        "cloud cover (tenths)": [7.0] * 24,
    })
    xlsx_tenths = tmp_path / "met_tenths.xlsx"
    df_tenths.to_excel(xlsx_tenths, index=False)
    sfc_path_t, _ = excel_to_sfc_pfl(xlsx_tenths, tmp_path / "met_out_tenths", lat=20.0, lon=78.0)
    sfc_parsed_t = read_surface_file(sfc_path_t)
    assert (sfc_parsed_t["data"]["ccvr"] == 7).all()


def test_dayfirst_date_parsing():
    """Verify DD/MM/YYYY timestamps parse dayfirst correctly without confusion."""
    df = pd.DataFrame({
        "datetime": ["01/12/2025 01:00", "01/12/2025 02:00"],
        "wd": [180.0, 190.0],
        "ws": [3.0, 3.5],
        "temp_c": [22.0, 21.5],
        "rh": [60.0, 65.0],
        "cloud": [5.0, 5.0],
    })
    clean_df, report = validate_and_clean_met_dataframe(
        df,
        matched_cols={"datetime": "datetime", "wd": "wd", "ws": "ws", "temp_c": "temp_c", "rh": "rh", "cloud": "cloud"},
        dayfirst=True,
    )
    assert report.is_valid
    d0 = clean_df["_clean_dt"][0]
    assert d0.day == 1
    assert d0.month == 12
    assert d0.year == 2025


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


def test_iso_date_parsing_january_not_february():
    """Verify ISO format 2025-01-02 parses as Jan 2, 2025 (not Feb 1) even with dayfirst=True."""
    df = pd.DataFrame({
        "datetime": ["2025-01-02 01:00", "2025-01-02 02:00"],
        "wd": [180.0, 190.0],
        "ws": [3.0, 3.5],
        "temp_c": [22.0, 21.5],
        "rh": [60.0, 65.0],
        "cloud": [5.0, 5.0],
    })
    clean_df, report = validate_and_clean_met_dataframe(
        df,
        matched_cols={"datetime": "datetime", "wd": "wd", "ws": "ws", "temp_c": "temp_c", "rh": "rh", "cloud": "cloud"},
        dayfirst=True,  # Default dayfirst=True must be overridden for ISO 4-digit year format
    )
    assert report.is_valid
    d0 = clean_df["_clean_dt"][0]
    assert d0.year == 2025
    assert d0.month == 1, f"Expected January (month 1), got month {d0.month}"
    assert d0.day == 2, f"Expected Day 2, got day {d0.day}"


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
    assert any("missing/blank" in e.lower() and "so2" in e.lower() for e in errs_so2)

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


def test_iso_and_dot_date_formats():
    """Verify 2025.01.02 and 20250102 parse as Jan 2, 2025 (not Feb 1) with dayfirst=True."""
    df = pd.DataFrame({
        "datetime": ["2025.01.02 01:00", "20250102 02:00"],
        "wd": [180.0, 190.0],
        "ws": [3.0, 3.5],
        "temp_c": [22.0, 21.5],
        "rh": [60.0, 65.0],
        "cloud": [5.0, 5.0],
    })
    clean_df, report = validate_and_clean_met_dataframe(
        df,
        matched_cols={"datetime": "datetime", "wd": "wd", "ws": "ws", "temp_c": "temp_c", "rh": "rh", "cloud": "cloud"},
        dayfirst=True,
    )
    assert report.is_valid
    d0 = clean_df["_clean_dt"][0]
    d1 = clean_df["_clean_dt"][1]
    assert d0.year == 2025 and d0.month == 1 and d0.day == 2
    assert d1.year == 2025 and d1.month == 1 and d1.day == 2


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


def test_hour_24_date_shift_end_of_hour(tmp_path: Path):
    """Verify that under 'end_of_hour' convention, midnight 00:00:00 is written as Hour 24 of the preceding day.

    For example, 2025-12-02 00:00:00 becomes 2025-12-01 Hour 24, followed by 2025-12-02 01:00:00 as Day 2 Hour 1,
    maintaining strict chronological 1..24 sequence for every day in AERMOD surface/profile files.
    """
    df = pd.DataFrame({
        "datetime": ["2025-12-01 23:00:00", "2025-12-02 00:00:00", "2025-12-02 01:00:00"],
        "wd": [180.0, 190.0, 200.0],
        "ws": [3.0, 2.5, 3.2],
        "temp_c": [20.0, 19.5, 19.0],
        "rh": [60.0, 65.0, 70.0],
        "cloud": [3.0, 4.0, 2.0],
    })
    xlsx_path = tmp_path / "midnight_shift.xlsx"
    df.to_excel(xlsx_path, index=False)
    out_dir = tmp_path / "met_out"
    sfc_p, pfl_p = excel_to_sfc_pfl(
        xlsx_path, out_dir, lat=20.0, lon=78.0, hour_convention="end_of_hour"
    )
    sfc_parsed = read_surface_file(sfc_p)
    sfc_df = sfc_parsed["data"]
    assert len(sfc_df) == 3

    # Row 0: 2025-12-01 23:00 -> Year 25, Month 12, Day 1, Hour 23
    r0 = sfc_df.iloc[0]
    assert int(r0["year"]) == 25 and int(r0["month"]) == 12 and int(r0["day"]) == 1 and int(r0["hour"]) == 23

    # Row 1: 2025-12-02 00:00 -> Year 25, Month 12, Day 1, Hour 24 (shifted back 1 day!)
    r1 = sfc_df.iloc[1]
    assert int(r1["year"]) == 25 and int(r1["month"]) == 12 and int(r1["day"]) == 1 and int(r1["hour"]) == 24

    # Row 2: 2025-12-02 01:00 -> Year 25, Month 12, Day 2, Hour 1
    r2 = sfc_df.iloc[2]
    assert int(r2["year"]) == 25 and int(r2["month"]) == 12 and int(r2["day"]) == 2 and int(r2["hour"]) == 1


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


def test_first_timestamp_midnight_warning():
    """High 5: Verify QA/QC audit report warns when first record starts at 00:00."""
    from aermod_qgis.core.met_converter import validate_and_clean_met_dataframe

    dates = pd.date_range("2025-01-01 00:00:00", periods=5, freq="h")
    df = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0] * 5,
        "ws": [3.0] * 5,
        "temp_c": [20.0] * 5,
        "rh": [60.0] * 5,
        "cloud": [3.0] * 5,
    })
    matched = {"datetime": "datetime", "wd": "wd", "ws": "ws", "temp_c": "temp_c", "rh": "rh", "cloud": "cloud"}
    _, report = validate_and_clean_met_dataframe(df, matched)
    warn_msgs = [f.message for f in report.warnings]
    assert any("First record starts at 00:00" in msg and "Start of Hour" in msg for msg in warn_msgs)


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

    met_out = tmp_path / "met_out"
    sfc_path, pfl_path = excel_to_sfc_pfl(
        xlsx_path=xlsx_path,
        out_dir=met_out,
        lat=21.15,
        lon=79.08,
        hour_convention="start_of_hour",
    )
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


def test_midnight_warning_suppressed_for_start_of_hour(tmp_path: Path):
    """Medium: Midnight 00:00 warning must only appear under end_of_hour, not start_of_hour."""
    import warnings
    from aermod_qgis.core.met_converter import (
        validate_and_clean_met_dataframe,
        validate_met_excel,
        excel_to_sfc_pfl,
    )

    dates = pd.date_range("2025-01-01 00:00:00", periods=24, freq="h")
    df = pd.DataFrame({
        "datetime": dates,
        "wd": [180.0] * 24,
        "ws": [3.0] * 24,
        "temp_c": [20.0] * 24,
        "rh": [60.0] * 24,
        "cloud": [3.0] * 24,
    })
    matched = {"datetime": "datetime", "wd": "wd", "ws": "ws", "temp_c": "temp_c", "rh": "rh", "cloud": "cloud"}

    # 1. Direct dataframe QA/QC check
    _, rep_start = validate_and_clean_met_dataframe(df, matched, hour_convention="start_of_hour")
    assert not any("First record starts at 00:00" in f.message for f in rep_start.warnings)

    _, rep_end = validate_and_clean_met_dataframe(df, matched, hour_convention="end_of_hour")
    assert any("First record starts at 00:00" in f.message for f in rep_end.warnings)

    # 2. Excel wrapper check (validate_met_excel + excel_to_sfc_pfl)
    xlsx_path = tmp_path / "midnight.xlsx"
    df.to_excel(xlsx_path, index=False)

    rep_xl_start = validate_met_excel(xlsx_path, hour_convention="start_of_hour")
    assert not any("First record starts at 00:00" in f.message for f in rep_xl_start.warnings)

    rep_xl_end = validate_met_excel(xlsx_path, hour_convention="end_of_hour")
    assert any("First record starts at 00:00" in f.message for f in rep_xl_end.warnings)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        excel_to_sfc_pfl(xlsx_path, tmp_path / "met_start", lat=20.0, lon=78.0, hour_convention="start_of_hour")
    assert not any("First met record starts at 00:00" in str(w.message) for w in caught)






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
    """Section 6: Detect non-rectangular OPENPIT polygons and require confirmation."""
    from aermod_qgis.core.terrain_prep import check_non_rectangular_openpits

    rect_sources = {
        "OPENPIT": [{
            "source_id": "RECT_PIT",
            "vertices": [(0.0, 0.0), (100.0, 0.0), (100.0, 50.0), (0.0, 50.0)],
        }]
    }
    assert check_non_rectangular_openpits(rect_sources) == []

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
    non_rect = check_non_rectangular_openpits(diamond_sources)
    assert len(non_rect) == 1
    assert non_rect[0]["source_id"] == "DIAM_PIT"
    assert non_rect[0]["modeled_x_sw"] == 499900.0
    assert non_rect[0]["modeled_x_dimension"] == 200.0

    sfc_dummy = _write_synthetic_sfc(tmp_path / "site.sfc", 2024)
    pfl_dummy = tmp_path / "site.pfl"
    pfl_dummy.write_text("DUMMY PFL")
    res = run_aermod_pipeline(
        sources_geojson_dict=diamond_sources, sfc_path=sfc_dummy, pfl_path=pfl_dummy,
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

    def fake_inspect(dem_p, bounds, margin_m=0.0, expected_datum=None):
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
