"""Unit tests for aermod_qgis core modules (Pure Python - No QGIS / PyQt).

Tests:
1. Schema verification for POINT, LINE, AREAPOLY, OPENPIT
2. Meteorological conversion of synthetic 24-hr Excel to .sfc and .pfl
3. AERMOD 5-pathway input (.inp) generation via pyaermod
4. Plotfile parsing into results.csv and contours.geojson (Matplotlib cs.allsegs)
5. Pipeline execution fallback when binary is absent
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
from aermod_qgis.core.met_converter import excel_to_sfc_pfl
from aermod_qgis.core.aermod_runner import (
    generate_aermod_inp,
    parse_plotfile_to_csv_and_geojson,
    run_aermod_pipeline,
)


# =============================================================================
# 1. Schema Tests
# =============================================================================
def test_schema_definitions():
    """Verify fixed attribute schemas for all 4 emission source types."""
    assert "POINT" in SCHEMAS
    assert "LINE" in SCHEMAS
    assert "AREAPOLY" in SCHEMAS
    assert "OPENPIT" in SCHEMAS

    point_fields = get_schema_field_names("POINT")
    assert point_fields == [
        "source_id", "emis_rate", "release_h", "temp_k", "exit_vel", "diam_m", "base_elev"
    ]

    line_fields = get_schema_field_names("LINE")
    assert line_fields == [
        "source_id", "emis_rate", "release_h", "init_sy", "init_sz", "width_m", "base_elev"
    ]

    area_fields = get_schema_field_names("AREAPOLY")
    assert area_fields == [
        "source_id", "emis_rate", "release_h", "init_sz", "base_elev"
    ]

    pit_fields = get_schema_field_names("OPENPIT")
    assert pit_fields == [
        "source_id", "emis_rate", "release_h", "pit_depth", "base_elev"
    ]


def test_schema_attribute_validation():
    """Verify attribute validation and default filling."""
    # Test valid point attributes
    raw_pt = {
        "SOURCE_ID": "STACK_01",
        "emis_rate": "12.5",
        "release_h": 45.0,
        "temp_k": 410.0,
        "exit_vel": 15.0,
        "diam_m": 2.0,
        "base_elev": 100.0,
    }
    validated = validate_attributes("POINT", raw_pt)
    assert validated["source_id"] == "STACK_01"
    assert validated["emis_rate"] == 12.5
    assert validated["release_h"] == 45.0
    assert validated["temp_k"] == 410.0

    # Test defaults for missing attributes
    empty_pt = validate_attributes("POINT", {}, prefix_id="AUTO_1")
    assert empty_pt["source_id"] == "AUTO_1"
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
    from aermod_qgis.core.met_converter import MetValidationError, validate_met_excel

    # Excel rows:
    # Row 1: Header
    # Row 2 (Index 0): Valid
    # Row 3 (Index 1): Unparseable date 'CORRUPT_DATE'
    # Row 4 (Index 2): Temperature 310 K (>180°C, Kelvin entered instead of Celsius)
    # Row 5 (Index 3): Negative wind speed -4.5 m/s
    df_absurd = pd.DataFrame({
        "datetime": ["2024-01-01 01:00", "CORRUPT_DATE", "2024-01-01 03:00", "2024-01-01 04:00"],
        "wd": [180.0, 200.0, 450.0, 90.0],  # Row 4 has wd > 360
        "ws": [2.5, 3.0, 15.0, -4.5],       # Row 5 has negative ws
        "temp_c": [22.0, 24.0, 310.0, 20.0],# Row 4 has Kelvin temp
        "rh": [60.0, 65.0, 150.0, 50.0],    # Row 4 has RH > 100%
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
        "wd": [180.0 if i != 2 else -999.0 for i in range(24)],  # Row 4 (index 2) has -999 sentinel
        "ws": ["CALM" if i == 0 else (1.5 if i != 5 else -999.0) for i in range(24)], # Row 2 has CALM, Row 7 has -999
        "temp_c": [20.0 if i != 3 else -999.0 for i in range(24)], # Row 5 has -999 sentinel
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
# 3. AERMOD Runner & Input Deck Tests
# =============================================================================
def test_aermod_runner_generate_inp():
    """Verify that pyaermod generates a valid 5-pathway .inp deck without aermod.exe."""
    sources_dict = {
        "crs": "EPSG:32633",
        "POINT": [
            {
                "source_id": "P_BOILER",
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

    # 3. Assert Meteorology and Output pathways
    assert "SURFFILE  site.sfc" in inp_text
    assert "PROFFILE  site.pfl" in inp_text
    assert "PLOTFILE  24  ALL  FIRST  aermod.plt" in inp_text


def test_aermod_runner_plotfile_parsing_to_csv_and_geojson(tmp_path: Path):
    """Verify that a synthetic .PLT file is converted into results.csv and contours.geojson."""
    # Synthetic AERMOD plotfile output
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
    plt_file = tmp_path / "aermod.plt"
    plt_file.write_text(plt_content)

    csv_file = tmp_path / "results.csv"
    geojson_file = tmp_path / "contours.geojson"

    parse_plotfile_to_csv_and_geojson(
        plt_path=plt_file,
        csv_out_path=csv_file,
        geojson_out_path=geojson_file,
        crs_name="EPSG:32633",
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
