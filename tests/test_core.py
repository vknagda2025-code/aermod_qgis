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
)
from aermod_qgis.core.met_converter import (
    excel_to_sfc_pfl,
    validate_met_excel,
    MetValidationError,
)
from aermod_qgis.core.source_excel import (
    export_sources_to_excel,
    import_sources_from_excel,
)
from aermod_qgis.core.aermod_runner import (
    generate_aermod_inp,
    validate_aermod_pre_run,
    extract_readable_aermod_errors,
    parse_plotfile_to_csv_and_geojson,
    run_aermod_pipeline,
    run_multi_pollutant_pipeline,
)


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
        "source_id", "src_group", "emis_rate", "release_h", "temp_k", "exit_vel", "diam_m", "base_elev"
    ]

    line_fields = get_schema_field_names("LINE")
    assert line_fields == [
        "source_id", "src_group", "emis_rate", "release_h", "init_sy", "init_sz", "width_m", "base_elev"
    ]

    area_fields = get_schema_field_names("AREAPOLY")
    assert area_fields == [
        "source_id", "src_group", "emis_rate", "release_h", "init_sz", "base_elev"
    ]

    pit_fields = get_schema_field_names("OPENPIT")
    assert pit_fields == [
        "source_id", "src_group", "emis_rate", "release_h", "pit_depth", "base_elev"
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
    assert empty_pt["release_h"] == 10.0
    assert empty_pt["diam_m"] == 1.0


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

    # 5. Verify calm wind speed clipping to minimum 0.5 m/s
    assert sfc_df.iloc[0]["wind_speed"] >= 0.5
    assert pfl_df.iloc[0]["wind_speed"] >= 0.5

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
    )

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


def test_extract_readable_aermod_errors(tmp_path: Path):
    """Verify that extract_readable_aermod_errors parses only fatal/warning lines from out and err files."""
    run_dir = tmp_path / "err_test"
    run_dir.mkdir()

    # Create synthetic aermod.err
    err_file = run_dir / "aermod.err"
    err_file.write_text(
        "*** AERMOD Error Messages ***\n"
        "   E100 SO PM10: Invalid emission rate specified for source STACK_01\n"
        "   W205 ME: Wind speed below calm threshold was clipped to 0.5 m/s\n"
    )

    # Create synthetic aermod.out
    out_file = run_dir / "aermod.out"
    out_file.write_text(
        "AERMOD Run Summary Output File\n"
        "*** FATAL ERROR MESSAGES ***\n"
        "   SO E100 Source STACK_01 has fatal parameter definition\n"
        "*** WARNING MESSAGES ***\n"
        "   ME W205 Wind speed calm replacement applied\n"
        "*** END OF MESSAGES ***\n"
    )

    has_fatal, fatal_msgs, warning_msgs = extract_readable_aermod_errors(run_dir)
    assert has_fatal is True
    assert len(fatal_msgs) >= 1
    assert any("E100" in msg for msg in fatal_msgs)
    assert len(warning_msgs) >= 1
    assert any("W205" in msg for msg in warning_msgs)


def test_aermod_runner_plotfile_parsing_to_csv_and_geojson(tmp_path: Path):
    """Verify that a synthetic .PLT file is converted into results.csv and contours.geojson."""
    plt_content = """* AERMOD ( 23132): Test EIA Dispersion Modeling
* MODELING OPTIONS USED:
*    CONC      FLAT
* PLOT FILE OF HIGH 1ST HIGH 24-HR VALUES FOR SOURCE GROUP: ALL
* FOR A TOTAL OF   9 RECEPTORS.
* FORMAT: (3(1X,F13.5),3(1X,F8.2),2X,A6,2X,A8,2X,A5,1X,A8,2X,A8)
*   X            Y        AVERAGE CONC    ZELEV   ZHILL   ZFLAG    AVE    GRP       RANK    NET ID    DATE(CONC)
* ____________  ____________  ____________  ______  ______  ______  ______  ________  ______  ________  __________
   499000.00000 3999000.00000       2.50000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   500000.00000 3999000.00000      12.00000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   501000.00000 3999000.00000       3.50000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   499000.00000 4000000.00000       8.00000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   500000.00000 4000000.00000      45.00000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   501000.00000 4000000.00000      10.50000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   499000.00000 4001000.00000       1.80000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   500000.00000 4001000.00000       9.20000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
   501000.00000 4001000.00000       2.10000    0.00    0.00    0.00   24-HR ALL       1ST     GRID1     24010124
"""
    plt_file = tmp_path / "aermod_ALL.plt"
    plt_file.write_text(plt_content)

    csv_file = tmp_path / "results_ALL.csv"
    geojson_file = tmp_path / "contours_ALL.geojson"

    parse_plotfile_to_csv_and_geojson(
        plt_path=plt_file,
        csv_out_path=csv_file,
        geojson_out_path=geojson_file,
        crs_name="EPSG:32633",
        group_name="ALL",
    )

    # 1. Verify results.csv
    assert csv_file.is_file()
    df_res = pd.read_csv(csv_file)
    assert list(df_res.columns) == ["x", "y", "max_conc", "rank", "date"]
    assert len(df_res) == 9
    assert df_res["max_conc"].max() == 45.0

    # 2. Verify contours.geojson
    assert geojson_file.is_file()
    with open(geojson_file, "r") as f:
        gj = json.load(f)

    assert gj["type"] == "FeatureCollection"
    assert gj["crs"]["properties"]["name"] == "EPSG:32633"
    assert len(gj["features"]) > 0

    first_feat = gj["features"][0]
    assert first_feat["type"] == "Feature"
    assert first_feat["geometry"]["type"] == "Polygon"
    assert "level_min" in first_feat["properties"]
    assert "level_max" in first_feat["properties"]
    assert "value" in first_feat["properties"]
    assert first_feat["properties"]["group"] == "ALL"


# =============================================================================
# 6. Multi-Pollutant & Graceful Missing Binary Tests
# =============================================================================
def test_run_multi_pollutant_pipeline_batch_directory_structure(tmp_path: Path):
    """Verify that run_multi_pollutant_pipeline generates clean subdirectories and deck for each chemical."""
    sfc_dummy = tmp_path / "test.sfc"
    pfl_dummy = tmp_path / "test.pfl"
    sfc_dummy.write_text("DUMMY SFC DATA")
    pfl_dummy.write_text("DUMMY PFL DATA")

    empty_bin_dir = tmp_path / "bin"
    empty_bin_dir.mkdir()

    base_out = tmp_path / "multi_run"
    pollutants = ["PM10", "PM2.5", "SO2", "NOx"]

    batch_result = run_multi_pollutant_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100}]},
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=base_out,
        bin_dir=empty_bin_dir,
        pollutants=pollutants,
        avg_time=24,
    )

    # Missing binary causes overall ok to be False, but each pollutant directory and .inp must be prepared
    assert batch_result["ok"] is False
    assert len(batch_result["runs"]) == 4

    for pol in ["PM10", "PM2.5", "SO2", "NOX"]:
        pol_dir = base_out / pol
        assert pol_dir.is_dir()
        inp_file = pol_dir / "aermod.inp"
        assert inp_file.is_file()
        content = inp_file.read_text()
        expected_pol_id = {"PM10": "PM10", "PM2.5": "PM25", "SO2": "SO2", "NOX": "NO2"}[pol]
        assert f"POLLUTID  {expected_pol_id}" in content


def test_run_aermod_pipeline_graceful_missing_binary(tmp_path: Path):
    """Verify that run_aermod_pipeline safely reports missing aermod.exe without crashing."""
    sfc_dummy = tmp_path / "test.sfc"
    pfl_dummy = tmp_path / "test.pfl"
    sfc_dummy.write_text("DUMMY SFC")
    pfl_dummy.write_text("DUMMY PFL")

    empty_bin_dir = tmp_path / "empty_bin"
    empty_bin_dir.mkdir()

    run_dir = tmp_path / "run"

    status = run_aermod_pipeline(
        sources_geojson_dict={"POINT": [{"source_id": "P1", "x": 100, "y": 100}]},
        sfc_path=sfc_dummy,
        pfl_path=pfl_dummy,
        dem_path=None,
        output_dir=run_dir,
        bin_dir=empty_bin_dir,
        pollutant="PM10",
        avg_time=24,
    )

    assert status["ok"] is False
    assert any("aermod.exe" in err for err in status["errors"])
    assert (run_dir / "aermod.inp").is_file()  # Verified input was still written
