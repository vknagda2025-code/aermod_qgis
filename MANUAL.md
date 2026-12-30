# AERMOD EIA Helper (`aermod_qgis`) — User & Installation Manual

This manual covers installation, architecture, workflows, provenance records, testing, and known limitations for **`aermod_qgis`**. It describes only what is currently implemented and tested in this repository.

> **Important Status Notice**: Do **not** describe outputs of this plugin as "EPA verified", "regulatory compliant", or "guaranteed" until the official EPA SCRAM test-case parity suite ([`tests/test_epa_parity.py`](tests/test_epa_parity.py)) has been executed with official EPA binaries and reference archives and the results are saved in this repository.

---

## 1. System Architecture

`aermod_qgis` is a thin interface over EPA's own executables:

```text
raw met data --> aermet.exe --> .sfc + .pfl --+
                                              +--> aermod.exe --> .plt / .out --> QGIS map
DEM + sources + receptors --> aermap.exe -----+
```

- **`core/` (pure Python, zero `qgis.core` / `PyQt` / `rasterio` imports)**:
  - `schema.py`: Fixed attribute schemas (`POINT`, `LINE`, `AREAPOLY`, `OPENPIT`), blank/NULL validation, multi-pollutant emission rate resolution.
  - `source_excel.py`: Multi-sheet Excel export/import (`PROJECT_INFO`, `POINT`, `LINE`, `AREAPOLY`, `OPENPIT`) with strict coordinate/vertex checks and custom polygon vertex preservation.
  - `aermet_workflow.py`: AERMET Routes **A** (existing `.sfc`/`.pfl`), **B** (two-stage `AERMETStage1` + `AERMETStage3` via `pyaermod.aermet_runner.run_aermet_pipeline`), and **C** (EPA MMIF via `pyaermod.met_ingest.MMIFConfig`), plus strict raw on-site Excel QA (no gap filling, no calm alteration, no interpolation).
  - `terrain_prep.py`: Strict UTM zone/datum extraction via `pyproj.CRS`, QGIS GDAL DEM copy (`COMPRESS=NONE`, `TILED=NO`), DEM validation (extent, resolution, datum, vertical unit in metres, voids, SRTM/DSM and age warnings), non-rectangular `OPENPIT` detection, `base_elev` conflict resolution, and `AERMAPProject` / `AERMAPRunner` execution.
  - `aermod_runner.py`: Shared `AERMODProject` builder, area normalization (`g/(s·m²)` for `LINE`/`AREAPOLY`/`OPENPIT`), bent-road segmentation, `AERMODRunner.start()` / `AERMODRun.cancel()` / `stop_active_runs()`, `read_surface_period`, `read_plotfile`, and Matplotlib 3.8+ `cs.allsegs` GeoJSON contour export.
  - `run_record.py`: `run_record.json` provenance writer (git commit, `pyaermod` version, EPA binary versions & SHA-256, input SHA-256, CRS, options, `surface_char_source`, warnings, errors) and AERMET/AERMOD version mismatch warning.
- **QGIS UI layer**: `plugin.py`, `dockwidget.py`, `source_layers.py`.

The legacy custom `core/met_converter.py` (`excel_to_sfc_pfl` and custom boundary-layer estimates) has been deleted.

---

## 2. Requirements & Windows 11 Installation

### Software Requirements
| Component | Requirement | Notes |
| --- | --- | --- |
| **OS** | Windows 11 (target) | Linux used for headless unit testing only |
| **QGIS** | **3.34 LTR, 3.40, or 3.44+ (Python 3.11+)** | `pyaermod==2.3.0` requires Python **3.11+**. QGIS 3.28 with Python 3.9 is **not** compatible. |
| **Python packages** | `requirements.txt` | Pins `pyaermod==2.3.0`, `pandas`, `openpyxl`, `numpy`, `matplotlib>=3.8.0`, `pyproj`, `pytest` |
| **GDAL** | Bundled with QGIS (`osgeo.gdal` / `gdal_translate` / `gdalinfo`) | Required for `ELEVATED` DEM preparation. `rasterio` is not used. |
| **EPA Executables** | `aermod.exe`, `aermet.exe`, `aermap.exe` from [EPA SCRAM](https://www.epa.gov/scram) | Not bundled or downloaded by the plugin. |

### Installation Steps (OSGeo4W)
1. Install **QGIS 3.34 LTR or newer** (with Python 3.11+) via OSGeo4W or the standalone installer.
2. Open **OSGeo4W Shell** and install dependencies into QGIS's Python:
   ```cmd
   cd C:\path\to\aermod_qgis
   python-qgis -m pip install -r requirements.txt
   ```
3. Copy (or symlink) the repository into the QGIS plugins directory:
   ```cmd
   xcopy /E /I /Y "C:\path\to\aermod_qgis" "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis"
   ```
4. Place official EPA Windows executables (`aermod.exe`, `aermet.exe`, `aermap.exe`) into `bin\` or another folder (e.g., `C:\EPA\bin`). See [bin/README.md](bin/README.md).
5. Launch QGIS → **Plugins → Manage and Install Plugins → Installed** → enable **AERMOD EIA Helper**.

---

## 3. Tab 1 — Meteorology (AERMET Routes A, B, and C)

### Route A: Existing AERMET Files (`.sfc` + `.pfl`)
1. Select your AERMET-generated `.sfc` and `.pfl` files.
2. Click **Validate & Load AERMET Files into Tab 3**.
3. The plugin inspects the files via `pyaermod.aermet` (`parse_sfc_header`, `read_surface_period`, `read_surface_file`, `read_profile_file`) and displays:
   - Header (`VERSION`, `SF_ID`, `UA_ID`, `OS_ID`)
   - Period and `complete_years` (warns if `< 1` complete year for `ANNUAL` runs)
   - Calm hours (`ws == 0.0 m/s`) and missing hours (`%`) without modifying the files.

### Route B: Run EPA AERMET (`aermet.exe`)
Select Route **B** to run EPA AERMET in a fresh subfolder (`aermet_YYYYMMDD_HHMMSS_<id>`). It uses the **EPA Bin Folder** selected in Tab 3.

AERMET 11+ (including 24142 and 26135) runs in **two stages**:
- Stage 1 (`stage1.inp`): extracts and quality-assures upper-air, surface, and/or on-site data.
- Stage 2 / `METPREP` (`stage3.inp`, `pyaermod`'s `AERMETStage3` class): merges Stage 1 `QAOUT` files and writes `aermod.sfc` and `aermod.pfl`. There is **no** legacy `MERGE` stage.

Required inputs:
- **Upper-air sounding file** (`FSL`, `IGRA`, `6201FB`, `6201VB`), station ID, latitude, longitude, and **elevation (m)** (AERMET 24142+ stops with `E05` without elevation).
- **GMT-to-LST adjustment** (explicit whole-hour integer dropdown; no auto-rounding):
  - AERMET uses `LST = GMT - tadjust` (negative east of Greenwich).
  - For **India Standard Time (`UTC+5:30`)**, you must explicitly choose **`-5` (`UTC+5:00`)** or **`-6` (`UTC+6:00`)**. The plugin logs a 30-minute offset warning and records your choice in `run_record.json`.
  - On-site local data uses `0`.
- **At least one of**:
  - **Hourly surface file** (`ISHD`, `CD144`, `CD144FB`, `SCRAM`, `SAMSON`, `HUSWO`, `GHCN`) with an **integer-only** station ID (WBAN — non-integer IDs like `KATL` are rejected because `METPREP` reads it as an integer), lat/lon, elevation, anemometer height (`NWS_HGT`), and explicit `tadjust` for `SCRAM`/`GHCN`.
  - **On-site hourly Excel (`.xlsx`)**:
    - Required columns: `datetime`, `wd`, `ws`, `temp_c`. Optional QA-only columns: `rh`, `cloud` (validated with exact row pointers, **not** written to `ONSITE`; cloud/sky cover come from the hourly `SURFACE` file).
    - Missing values and sentinels (`-999`, `N/A`, `missing`, blanks, NumPy scalars) are **never filled or interpolated**; they are written as `-999.00` with explicit `RANGE ... -999.` statements.
    - Calm winds (`0.0 m/s`) are preserved untouched for AERMET.
    - Unreadable text (e.g. `"3.5 m/s"`) and out-of-range values stop with exact Excel row numbers.
    - Explicit **Hour Convention** (`End of Hour`: `00:00` → previous day Hour `24`; `Start of Hour`: `00:00` → same day Hour `1`).
    - Required on-site station ID, lat/lon, elevation (m), wind measurement height (m), temperature measurement height (m), and anemometer threshold (m/s, `THRESHOLD`).
- **Surface characteristics** (AERSURFACE is **not** auto-run for India; no silent defaults):
  - Option 1: Select an existing `AERSURF` file.
  - Option 2: Fill the `SITE_CHAR` table (`Period`, `Sector`, `Start°`, `End°`, `Albedo`, `Bowen`, `z0 (m)`). The table starts blank — `AERMETStage3`'s built-in defaults (`0.15`, `1.0`, `0.1`) are never used silently.
  - **Source of Values** text box is **required** and saved to `run_record.json`.
- **Optional `ADJ_U*`**: Unchecked by default. Only emitted (`METHOD STABLEBL ADJ_U*`) if you explicitly check the box.
- **Success check**: Judged by AERMET's exit code, `AERMET FINISHED SUCCESSFULLY` banner (and absence of `UN-SUCCESSFULLY`), and zero error messages in the `REPORT`/`MESSAGES` summary — catching exit-code-0 failures.
- **Outputs shown**: AERMET messages and counts (`E`, `W`, `I`, `Q`), calm %, missing %, `run_record.json` path, and auto-population of Tab 3 `.sfc` / `.pfl`.

### Route C: EPA MMIF Files (`.sfc` + `.pfl` from WRF/MM5/RAMS)
1. Select the MMIF-generated `.sfc` and `.pfl` files and enter station IDs (default `MMIF`).
2. Click **Validate & Load MMIF Files into Tab 3**.
3. Validated via `pyaermod.met_ingest.MMIFConfig` and `inspect_existing_met_files`, tagged with provenance warnings to document the MMIF version, WRF run, and grid cell in your EIA report.

---

## 4. Tab 2 — Sources & Excel Bulk Editing

### Fixed Attribute Schema
All emission rates are in **g/s**, heights/distances in **m**, temperatures in **K**.

| Source Type | Key Fields | AERMOD Units | Notes |
| --- | --- | --- | --- |
| `POINT` | `source_id`, `src_group`, `emis_rate`, `emis_pm10`, `emis_pm25`, `emis_so2`, `emis_nox`, `release_h`, `temp_k`, `exit_vel`, `diam_m`, `base_elev` | `g/s` | `release_h`, `temp_k`, `exit_vel`, `diam_m` are required (no silent defaults) |
| `LINE` | `source_id`, `src_group`, `emis_rate`, `emis_*`, `release_h`, `init_sy`, `init_sz`, `width_m`, `base_elev` | `g/(s·m²)` | Divided by `length × width_m`; bent polylines split into length-weighted segments with collision-free ≤ 12-char IDs |
| `AREAPOLY` | `source_id`, `src_group`, `emis_rate`, `emis_*`, `release_h`, `init_sz`, `base_elev` | `g/(s·m²)` | Divided by polygon area (Shoelace formula) |
| `OPENPIT` | `source_id`, `src_group`, `emis_rate`, `emis_*`, `release_h`, `pit_depth`, `base_elev` | `g/(s·m²)` | Divided by bounding rectangle area; SW corner passed to AERMOD; non-rectangular pits require user confirmation |

- Pollutant-specific fields (`emis_pm10`, `emis_pm25`, `emis_so2`, `emis_nox`) override `emis_rate` when set; negative values fail pre-run checks; blank QGIS `NULL` values are treated cleanly as blank.
- Source group tags (`src_group`) are sanitized to ≤ 8 chars with collision avoidance.
- **Excel round-trip (`source_excel.py`)**: Export creates sheets with headers only for empty layers (no sample dummy rows). Import validates coordinates and vertex text strictly (e.g. rejects `65O500` with sheet/row pointers), skips missing sheets without deleting existing layers, translates `OPENPIT` vertices when `x`/`y` are moved, transforms CRS from workbook to layer CRS, and leaves edits inside an undoable QGIS edit session.

---

## 5. Tab 3 — Terrain (AERMAP), Execution & Provenance

### Terrain Mode
- **`ELEVATED` (default)**:
  - Requires a DEM GeoTIFF, a **projected UTM Northern-Hemisphere CRS in metres** with a mapped datum (`WGS84`, `WGS72`, `NAD83`, `NAD27`), and `aermap.exe` in the selected `bin/` folder. Never falls back silently to `FLAT` and never uses `pyaermod`'s `utm_zone=16` / `NAD83` defaults.
  - Copies the DEM using QGIS's bundled GDAL (`COMPRESS=NONE`, `TILED=NO`) into the run subfolder as `dem_aermap.tif` without modifying the original DEM.
  - Validates extent/coverage, resolution, datum, vertical unit (must be metres), and NoData voids; always emits SRTM/DSM (top-of-canopy/building), DEM age (pits/dumps), and full-DEM hill-search warnings.
  - Builds `AERMODProject` **once** and passes that same object to `AERMAPProject.from_aermod_project(..., dem_files=["dem_aermap.tif"], buffer=None)` and `AERMAPRunner.run()`.
  - If user-typed `base_elev` differs from AERMAP's elevation, the UI lists both values and asks whether to use `AERMAP` or `user` values.
- **`FLAT`**: Allowed only when explicitly selected in the dropdown. Rejected if a DEM path is also selected.

### AERMOD Run & Output Handling
- Runs with **EPA `DFAULT`** enabled by default.
- **`NOx` option**: Runs as `POLLUTID NO2` (per project decision) with an explicit warning noting the Tier 1 100%-conversion assumption since no EPA NO2 method (`ARM2`/`OLM`/`PVMRM`) is selected.
- **Non-rectangular `OPENPIT`**: Prompts with the modeled SW corner and dimensions before launching.
- **Background execution & cancellation**: Uses `pyaermod.runner.AERMODRunner.start()` (temp-file stream capture, no unread pipe deadlock) and `AERMODRun.cancel()` on **Cancel** / panel close, plus `pyaermod.runner.stop_active_runs()` in `plugin.unload()`.
- **Output verification**: Uses `AERMODRunResult` (exit code + `*** AERMOD Finishes Successfully ***` banner + zero fatal messages, catching exit-code-0 fatals including `MX` met errors).
- **Contours**: Parses `.PLT` files with `pyaermod.aermod_outputs.read_plotfile` and writes `results.csv` / `contours.geojson` (and per-`SRCGROUP` files) using Matplotlib 3.8+ `cs.allsegs`.
- **Fresh subfolder per run**: Every run executes in `<output_dir>/run_YYYYMMDD_HHMMSS_<id>/` using relative filenames and keeps all `.inp`, `.out`, `.sfc`, `.pfl`, and AERMAP files so a reviewer can rerun directly without the plugin.

### Provenance (`run_record.json`)
Every AERMOD run and AERMET Route B run writes `run_record.json` inside its run subfolder containing:
- `schema_version`, `timestamp_utc`, `run_type`, `ok`
- `plugin_commit` (git HEAD) and `pyaermod_version`
- `epa_binaries`: path, detected version, and SHA-256 of `aermod`, `aermet`, and `aermap`
- `input_files`: SHA-256 of every input file (`.sfc`, `.pfl`, DEM, raw met files, `.inp` decks)
- `crs`, `options`, `surface_char_source`, `warnings`, `errors`
- Automatic **version mismatch warning** whenever the AERMET `.sfc` 5-digit version differs from the `aermod.exe` 5-digit version.

---

## 6. Testing & Verification Status

### Headless Test Suite
```bash
pytest -v tests/
```
Latest run in this repository (without `EPA_BIN_DIR` or EPA reference test-case bundles):
- **`68 passed, 6 skipped`** across `tests/test_core.py` (71 tests) and `tests/test_epa_parity.py` (3 tests).

### Skipped Tests (Require Official EPA Binaries / Reference Archives)
All 6 skipped tests read `EPA_BIN_DIR` (never hardcoded paths like `/usr/local/bin`) and skip honestly when absent:
1. `tests/test_core.py::test_real_epa_aermod_end_to_end_run`
2. `tests/test_core.py::test_real_epa_aermap_run_skipped_without_epa_bin_dir`
3. `tests/test_core.py::test_real_epa_aermet_run_skipped_without_epa_bin_dir`
4. `tests/test_epa_parity.py::test_epa_aermod_reference_postfile_parity`
5. `tests/test_epa_parity.py::test_epa_aermet_testcase_parity`
6. `tests/test_epa_parity.py::test_epa_aermap_testcase_parity`

To run parity checks on Windows or Linux with official EPA SCRAM downloads:
```cmd
set EPA_BIN_DIR=C:\EPA\bin
set PYAERMOD_EPA_TESTCASES=C:\EPA\test_cases\aermet26135_aermod26135
pytest -v tests\test_epa_parity.py
```
`test_epa_aermod_reference_postfile_parity` uses `pyaermod.regulatory_parity.score_postfile_pair` against EPA's `DEFAULT_SLOPE_TOLERANCE` (`±0.001`).

---

## 7. Known Limitations

- **EPA parity not yet executed**: Official EPA AERMOD, AERMET, and AERMAP reference test-case suites have not yet been run against this plugin. Hand tests in Windows Command Prompt using saved `.inp` files are also still pending.
- **No live QGIS GUI / Windows 11 test yet** on the refactored Tabs 1–3 code.
- **Optional `rh` / `cloud` columns in Excel**: QA-checked only; not exported into `ONSITE`. On-site Excel alone without a `SURFACE` file is rejected because it provides no cloud/radiation source.
- **Southern Hemisphere UTM zones**: Rejected by `extract_utm_zone_and_datum`.
- **`base_elev` conflict re-run**: Selecting `AERMAP` vs user-typed `base_elev` in Tab 3 re-runs the worker (including AERMAP) inside a new subfolder.
- **Contour holes**: `contourf` export does not currently subtract inner rings (holes) from outer polygon bands.
- **Non-rectangular `OPENPIT` geometry**: Exact rotated rectangles are modeled directly using AERMOD's `angle` field; genuinely non-rectangular polygons (trapezoids, L-shapes, irregular pits) are approximated by their minimum-area fitted rotated rectangle after user confirmation.
- **Discrete receptors**: Exported as `DISCCART` alongside the Cartesian grid (not yet contoured separately from grid output).
- **Deposition**: Particle (`PARTDIAM`/`MASSFRAX`/`PARTDENS`) and gas (`GASDEPOS` with non-DFAULT `ALPHA`) apply globally across sources in a run; per-source PSD overrides are not yet exposed in the panel.
- **Tab 1 `bin/` path**: Route B reads the `bin/` folder selected in Tab 3.
- **Real AERMET/AERMAP binary tests**: Route B and AERMAP unit tests in this repo use synthetic fake executables; real `aermet.exe`, `aermap.exe`, and GDAL translation must still be verified on your machine.

---

## 8. Troubleshooting

| Symptom | Cause / Action |
| --- | --- |
| `pyaermod` fails to install or import in QGIS | QGIS 3.28 ships Python 3.9; upgrade to **QGIS 3.34 LTR+ (Python 3.11+)**. |
| `No AERMET/AERMOD/AERMAP executable found` | Place `aermod.exe`, `aermet.exe`, `aermap.exe` in the exact `bin/` folder selected in Tab 3 (plugin does not search `PATH`). |
| `SURFACE station ID must be a number` | Enter the integer WBAN/station ID (not an ICAO code like `KATL`). |
| `UpperAirStation.elevation is required` | Enter station elevation in metres (AERMET error `E05` otherwise). |
| `Explicit integer GMT-to-LST adjustment is required` | For India (`UTC+5:30`), explicitly select `-5` or `-6` in Tab 1. |
| `Required field missing: Source of surface values` | Document the basis/reference for albedo, Bowen ratio, and `z0` (or your `AERSURF` file). |
| `Geographic/non-UTM/feet/Southern Hemisphere CRS blocked` | Reproject your QGIS project and layers to a metric Northern-Hemisphere UTM CRS (e.g., `EPSG:32644`). |
| `GDAL not available` | Run inside QGIS's environment where `osgeo.gdal` / `gdal_translate` is installed. `rasterio` is never used. |
| `EPA version mismatch` warning | The `.sfc` header version (e.g., `24142`) differs from `aermod.exe` (e.g., `26135`). Match versions when required by your reviewer. |
| `AERMOD failed` despite exit code 0 | Normal EPA Fortran behavior. Check the parsed FATAL messages and `aermod.out` inside the run subfolder. |

---

## 9. Reference Documents (US EPA SCRAM)

- **AERMOD**: https://www.epa.gov/scram/air-quality-dispersion-modeling-preferred-and-recommended-models
- **AERMET User's Guide**: https://gaftp.epa.gov/Air/aqmg/SCRAM/models/met/aermet/aermet_userguide.pdf
- **AERMAP User's Guide**: https://gaftp.epa.gov/Air/aqmg/SCRAM/models/related/aermap/aermap_userguide.pdf
- **AERMAP, AERSURFACE, MMIF**: https://www.epa.gov/scram/air-quality-dispersion-modeling-related-model-support-programs
