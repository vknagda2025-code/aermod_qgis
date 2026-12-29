# AERMOD EIA Helper (`aermod_qgis`)

An open-source Python QGIS plugin designed for air quality Environmental Impact Assessment (EIA) dispersion modeling on **Windows 11** using `pyaermod` and official US EPA regulatory binaries (`aermod.exe`, `aermap.exe`).

> 📖 **Comprehensive User & Installation Manual**: For complete step-by-step installation walkthroughs, QA/QC validation details, source apportionment instructions, and troubleshooting, see the [User & Installation Manual (MANUAL.md)](MANUAL.md).

---

## Architecture Overview

`aermod_qgis` employs a strict decoupling architecture:
- **`core/` package (Pure Python)**:
  - `schema.py`: Fixed source attribute schemas for `POINT`, `LINE`, `AREAPOLY`, and `OPENPIT` with source group tagging (`src_group`).
  - `met_converter.py`: Meteorological data conversion (`met.xlsx` -> `site.sfc` & `site.pfl`) with automated QA/QC audit, sentinel handling, and exact Excel row error pointers.
  - `source_excel.py`: AERMOD View style multi-sheet Excel import and export for bulk editing source inventories.
  - `aermod_runner.py`: 5-pathway input deck generation, pre-run parameter validation, source group (`SRCGROUP`) management, multi-pollutant batch execution, EPA binary invocation, readable error parsing, and contour generation via Matplotlib 3.8+ `cs.allsegs`.
  - **Zero dependencies on `qgis.core` or `PyQt`**, enabling automated headless CI/CD and unit testing without QGIS installed.
- **QGIS UI Layer (`plugin.py`, `dockwidget.py`, `source_layers.py`)**: A lightweight PyQt/QGIS interface providing a 3-tab dock widget for meteorological processing, layer digitizing, model execution, graduated contour styling, and Excel source template import/export.

```
aermod_qgis/
├── metadata.txt                # Standard QGIS plugin metadata (qgisMinimumVersion=3.28)
├── __init__.py                 # classFactory(iface) entry point
├── plugin.py                   # Toolbar icon + toggles DockWidget
├── dockwidget.py               # 3-tab PyQt5/QGIS DockWidget UI
├── source_layers.py            # Creates fixed-schema QGIS layers & triggers digitizing
├── icon.png                    # Plugin toolbar icon
├── core/
│   ├── __init__.py             # Exports pure Python tools
│   ├── met_converter.py        # met.xlsx -> site.sfc & site.pfl with QA/QC validation
│   ├── source_excel.py         # Multi-sheet Excel import/export for sources
│   ├── aermod_runner.py        # sources + met + DEM -> aermod.inp -> aermod.exe -> contours
│   └── schema.py               # Shared fixed attribute schema with src_group
├── bin/
│   └── README.md               # Instructions to place official EPA aermod.exe and aermap.exe here
├── tests/
│   └── test_core.py            # Pytest unit tests for all core modules (57 tests)
├── MANUAL.md                   # Complete Installation & User Manual
├── requirements.txt            # pyaermod, pandas, openpyxl, numpy, matplotlib, pyproj, pytest
└── README.md                   # Windows 11 installation and user guide
```

---

## Priority 1 Features Included

### 1. Pre-Run Validation & Readable Error Checks
- **Pre-Execution Linting**: Catches missing or zero stack release heights, temperatures, velocities, and diameters (no silent arbitrary defaults), duplicate source IDs (case-insensitive, before splitting bent roads), negative emission rates, non-projected/imperial CRSs, and invalid/empty `.sfc` or `.pfl` files *before* invoking `aermod.exe`.
- **AERMOD Output Parser**: Instead of forcing environmental consultants to hunt through thousands of lines in raw `aermod.out` files, the plugin extracts only `FATAL` and `WARNING` messages (including meteorological runtime errors such as `MX E450`) and surfaces them in a readable pop-up dialog and log panel.
- **Run Completion Check**: Requires the `AERMOD FINISHES SUCCESSFULLY` completion banner in `aermod.out`. Note: numerical comparison against published US EPA test-case concentrations is still pending.

### 2. Source Groups (`SRCGROUP`) & Per-Group Contours
- **Source Apportionment**: Tag any source with a group tag (e.g., `MINING`, `HAUL_RD`, `CHP`, `ALL`). Group tags are automatically sanitized to EPA AERMOD's 8-character keyword limit.
- **Individual Plotfiles & Contours**: The model generates separate `PLOTFILE` cards for each group in a single AERMOD run. The output parser produces group-specific CSVs (`results_<GRP>.csv`) and GeoJSON contours (`contours_<GRP>.geojson`) that load automatically as separate colored layers onto the QGIS canvas.

### 3. Excel Import / Export for Emission Sources (AERMOD View Style)
- **Export Template**: Click **Export Sources to Excel** to export the entire digitised inventory into an `.xlsx` workbook with dedicated sheets for `PROJECT_INFO`, `POINT`, `LINE`, `AREAPOLY`, and `OPENPIT`.
- **Custom Polygon Storage & Move Support**: `OPENPIT` polygon shapes are recorded in the `vertices` column; shifting `x`/`y` in Excel translates the vertices while keeping shape (note: AERMOD itself models `OPENPIT` sources as axis-aligned bounding boxes).
- **Strict Coordinate Validation**: Coordinate typos (e.g., `65O500` with the letter O) halt import immediately, identifying the exact sheet name, row number, and source ID.
- **Import Back to QGIS**: Click **Import Sources from Excel** to populate native QGIS layers with full geometry and attributes intact, operating within an undoable edit session.

### 4. Multi-Pollutant Runs (Multi-Chem)
- **Batch Processing**: Run dispersion models for multiple pollutants (`PM10`, `PM2.5`, `SO2`, `NOx`) from the exact same geometry without duplicating QGIS projects or layers.
- **Clean Segregation**: Runs are executed in clean, dedicated subdirectories (`<output_dir>/PM10/`, `<output_dir>/PM2.5/`, etc.) with properly formatted AERMOD keywords (`PM10`, `PM25`, `SO2`, `NO2`).

### 5. Process Management & Instant Subprocess Cancellation
- **Asynchronous Execution**: AERMOD runs inside a background worker thread (`QThread`) using `subprocess.Popen` with `stdout`/`stderr` redirected to `subprocess.DEVNULL` so unread pipe buffers cannot hang multi-year runs.
- **Zero Orphaned Processes**: Clicking **Cancel**, closing the DockWidget, or unloading the plugin sends an immediate `proc.kill()` to terminate `aermod.exe`.

> **Known Limits for EIA Use**: Terrain is currently `FLAT` (`AERMAP` is not yet wired in), the built-in Excel met converter uses fixed screening guesses (use `AERMET` output for regulatory submissions), irregular `OPENPIT` polygons are converted to bounding boxes in `aermod.inp`, contour holes are filled, and numerical agreement with published EPA test-case concentrations has not yet been verified.

---

## Windows 11 Installation Guide

### Step 1: Install QGIS (OSGeo4W or Standalone)
Ensure QGIS 3.28 LTR or later is installed on Windows 11.
- Recommended installer: [OSGeo4W Network Installer](https://trac.osgeo.org/osgeo4w/) or QGIS Standalone Installer (`C:\Program Files\QGIS 3.x\`).

### Step 2: Install Python Dependencies in OSGeo4W Shell
1. Press the Windows Key and search for **OSGeo4W Shell**.
2. Right-click and select **Run as Administrator** (or run as standard user if QGIS is installed in user profile).
3. Navigate to the repository directory and install requirements using QGIS's Python:
   ```cmd
   cd C:\path\to\aermod_qgis
   python-qgis -m pip install -r requirements.txt
   ```
   *(Alternatively, in standard Windows Command Prompt for QGIS Standalone)*:
   ```cmd
   "C:\Program Files\QGIS 3.28.x\apps\Python39\python.exe" -m pip install -r requirements.txt
   ```

### Step 3: Deploy the Plugin to QGIS Profile
Copy or symlink the `aermod_qgis` folder into your QGIS plugins directory:

```cmd
xcopy /E /I /Y "C:\path\to\aermod_qgis" "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis"
```

Or create a symbolic link (requires Administrator Command Prompt):
```cmd
mklink /D "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis" "C:\path\to\aermod_qgis"
```

### Step 4: Place Official US EPA Executables
1. Download the official EPA Windows binaries from the EPA SCRAM website:
   - [EPA AERMOD Model Windows Executable](https://www.epa.gov/scram/air-quality-dispersion-modeling-preferred-and-recommended-models#aermod) (`aermod.exe`)
   - [EPA AERMAP Preprocessor Windows Executable](https://www.epa.gov/scram/air-quality-dispersion-modeling-related-model-support-programs#aermap) (`aermap.exe`)
2. Extract and place `aermod.exe` (and optionally `aermap.exe`) into:
   ```
   %APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis\bin\
   ```
   *(You can also keep them in any folder such as `C:\EPA\bin` and select it in Tab 3 of the plugin).*

### Step 5: Enable Plugin in QGIS
1. Open **QGIS Desktop**.
2. Go to **Plugins -> Manage and Install Plugins...**
3. Select **Installed** on the left menu.
4. Check the box next to **AERMOD EIA Helper**.
5. The **AERMOD EIA Helper** toolbar icon and menu item under **AERMOD EIA** will appear.

---

## Fixed Attribute Schema

All source layers follow strict standardized schemas. All emission rates are in **g/s**, heights/distances in **meters**, and temperatures in **Kelvin**:

| Source Type | Fields | Types | Units | Description |
| :--- | :--- | :--- | :--- | :--- |
| **`POINT`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`emis_pm10`<br>`emis_pm25`<br>`emis_so2`<br>`emis_nox`<br>`release_h`<br>`temp_k`<br>`exit_vel`<br>`diam_m`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>g/s<br>g/s<br>g/s<br>g/s<br>m<br>K<br>m/s<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `CHP`, `ALL`)<br>General emission rate<br>PM10 rate ($\ge 0$ overrides general)<br>PM2.5 rate ($\ge 0$ overrides general)<br>SO2 rate ($\ge 0$ overrides general)<br>NOx rate ($\ge 0$ overrides general)<br>Stack release height<br>Gas exit temperature<br>Gas exit velocity<br>Stack inside diameter<br>Base elevation MSL |
| **`LINE`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`emis_pm10`<br>`emis_pm25`<br>`emis_so2`<br>`emis_nox`<br>`release_h`<br>`init_sy`<br>`init_sz`<br>`width_m`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>g/s<br>g/s<br>g/s<br>g/s<br>m<br>m<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `HAUL_RD`, `ALL`)<br>Total emission rate (g/s, normalized to g/(s·m²))<br>PM10 rate<br>PM2.5 rate<br>SO2 rate<br>NOx rate<br>Release height<br>Initial $\sigma_y$<br>Initial $\sigma_z$<br>Roadway width<br>Base elevation MSL |
| **`AREAPOLY`**| `source_id`<br>`src_group`<br>`emis_rate`<br>`emis_pm10`<br>`emis_pm25`<br>`emis_so2`<br>`emis_nox`<br>`release_h`<br>`init_sz`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>g/s<br>g/s<br>g/s<br>g/s<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `MINING`, `ALL`)<br>Total emission rate (g/s, normalized to g/(s·m²))<br>PM10 rate<br>PM2.5 rate<br>SO2 rate<br>NOx rate<br>Release height<br>Initial $\sigma_z$<br>Base elevation MSL |
| **`OPENPIT`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`emis_pm10`<br>`emis_pm25`<br>`emis_so2`<br>`emis_nox`<br>`release_h`<br>`pit_depth`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>g/s<br>g/s<br>g/s<br>g/s<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `MINING`, `ALL`)<br>Total emission rate (g/s, normalized to g/(s·m²))<br>PM10 rate<br>PM2.5 rate<br>SO2 rate<br>NOx rate<br>Release height<br>Average pit depth<br>Base elevation MSL (SW corner auto-computed) |

---

## Emission Units & Geometry Normalization

AERMOD requires different physical units depending on source type:
- **`POINT` Sources**: Total mass rate in **g/s**.
- **`LINE` Sources**: Area-normalized rate in **g/(s·m²)**. The runner automatically calculates road surface area ($\text{Length} \times \text{width\_m}$) and divides total g/s by the area. `width_m` is written as the road width / initial lateral dimension.
- **`AREAPOLY` Sources**: Area-normalized rate in **g/(s·m²)**. The runner computes the polygon area via the Shoelace formula and divides total g/s by polygon area.
- **`OPENPIT` Sources**: Area-normalized rate in **g/(s·m²)**. The runner computes pit surface area ($X_{dim} \times Y_{dim}$) and normalizes total rate. Furthermore, AERMOD requires the coordinates of the **South-West (SW) corner**; the runner automatically translates centroid or bounding-box coordinates to the SW corner.

---

## Step-by-Step Workflow

### Tab 1 — Meteorological Preprocessing & QA/QC
1. Open the plugin dock widget.
2. Under **Met Excel (.xlsx)**, select your hourly weather spreadsheet.
   - Expected columns (case-insensitive): `datetime`, `wd`, `ws`, `temp_c`, `rh`, `cloud`.
   - Supports **DD/MM/YYYY** international dates via `dayfirst=True`.
3. *(Optional)* Click **Check / Audit Met Data**:
   - Audits temperature bounds, negative wind speeds, corrupt timestamps, and Sentinel `-999` codes.
   - Detects prolonged gaps ($\ge 4$ consecutive missing hours).
   - Points directly to the **exact Excel row number** for rapid correction.
4. Enter site coordinates (**Latitude** and **Longitude**).
5. Select an output folder.
6. Click **Generate SFC & PFL**:
   - Preserves native calm wind hours ($0.0\text{ m/s}$) for AERMOD calm handling.
   - Vector wind direction interpolation wraps properly across North ($360^\circ/0^\circ$).
   - Automatically converts cloud cover from oktas ($0-8$) to tenths ($0-10$, where $8\text{ oktas} = 10\text{ tenths}$).
   - Writes `site.sfc` and `site.pfl` files and auto-fills Tab 3 paths.

### Tab 2 — Sources Digitizing & Excel Import/Export
1. **Digitizing**: Click **Add Point**, **Add Line**, **Add Polygon**, or **Add OpenPit** to create fixed-schema layers and digitize features on the map.
2. **Assign Groups & Multi-Chem**: Set `src_group` (e.g. `MINING`, `HAUL_RD`, `CHP`) and pollutant-specific emission rates (`emis_pm10`, `emis_so2`, etc.).
3. **Excel Template Export/Import**:
   - Click **Export Sources to Excel** to save the layers into a multi-sheet spreadsheet (empty layers write clean headers with zero dummy rows).
   - Edit emission rates or source heights in bulk in Excel.
   - Click **Import Sources from Excel** to load the spreadsheet directly back into QGIS layers (automatically filters out sample rows).

### Tab 3 — DEM & Multi-Pollutant Execution
1. Verify `.sfc` and `.pfl` files are populated.
2. *(Optional)* Select a DEM GeoTIFF if elevation processing is desired with `aermap.exe`. If `aermap.exe` is absent, the model executes safely in `FLAT` terrain mode with a clear advisory warning rather than running `ELEV DFAULT` with 0 receptor heights.
3. Ensure the **EPA Bin Folder** points to your directory containing `aermod.exe`.
4. Select one or more **Pollutants** (`PM10`, `PM2.5`, `SO2`, `NOx`) and an **Averaging Period** (`1`, `24`, `ANNUAL`).
5. Set receptor grid spacing and radius.
6. Click **Run AERMOD**:
   - Validates all input parameters before invocation (blocks geographic degree CRSs like EPSG:4326 and non-positive stack dimensions).
   - Cleans old plot files, CSVs, and GeoJSONs before running to prevent false successes.
   - Generates 5-pathway `.inp` files and separate `SRCGROUP` plotfile definitions.
   - Checks binary execution return codes (`proc.returncode != 0`).
   - Parses results into CSVs and GeoJSON contours via Matplotlib 3.8+ `cs.allsegs`.
   - Renders graduated color ramps directly on the QGIS canvas.

---

## Headless Unit Testing

To run the automated headless test suite:

```bash
pytest tests/test_core.py -v
```

All 57 core test scenarios execute headlessly without QGIS or PyQt:
1. `test_schema_definitions`: Schema verification with `src_group` and multi-pollutant fields
2. `test_schema_attribute_validation`: Attribute coercion, sanitization, and defaults
3. `test_excel_to_sfc_pfl_24hr_synthetic`: 24-hr met conversion, 1-24 hour convention, calm handling
4. `test_excel_to_sfc_pfl_missing_columns`: Clear error reporting for missing headers
5. `test_excel_to_sfc_pfl_absurd_data_points_to_exact_rows`: Audit QA/QC pointing to exact Excel row numbers
6. `test_excel_to_sfc_pfl_recovers_sentinels_and_calms`: Sentinel recovery and calm handling
7. `test_source_excel_export_and_import_roundtrip`: Full round-trip Excel source template import/export
8. `test_validate_aermod_pre_run_catches_invalid_inputs`: Pre-run validation for emissions and heights
9. `test_aermod_runner_generate_inp`: 5-pathway deck with `SRCGROUP` and per-group plotfiles
10. `test_extract_readable_aermod_errors`: Parsing `aermod.err`/`aermod.out` without raw dump
11. `test_aermod_runner_plotfile_parsing_to_csv_and_geojson`: Plotfile parsing and Matplotlib 3.8+ `cs.allsegs` contours
12. `test_run_multi_pollutant_pipeline_batch_directory_structure`: Multi-chem batch segregation
13. `test_run_aermod_pipeline_graceful_missing_binary`: Graceful missing binary error handling
14. `test_dockwidget_import_with_stubbed_qgis`: UI imports cleanly without crash or NameError
15. `test_emission_units_area_normalization`: AREAPOLY, LINE, and OPENPIT area normalization ($g/(s\cdot m^2)$), road width, and SW pit coordinates
16. `test_pollutant_specific_emission_rates`: Multi-pollutant specific rates override general rate
17. `test_dem_fallback_to_flat_when_aermap_absent`: DEM without AERMAP falls back cleanly to FLAT terrain mode
18. `test_false_success_prevention`: Stale plotfiles wiped and non-zero exit code fails execution
19. `test_no_invented_sources_and_sample_rows_not_reimported`: Empty inventory blocked and sample rows not re-imported
20. `test_vector_wind_direction_interpolation`: Vector interpolation across North ($350^\circ$ and $10^\circ \to 360^\circ$)
21. `test_error_parser_does_not_flag_w481_as_fatal`: Regex error parser classifies `ME W481` as WARNING, not FATAL
22. `test_cloud_cover_oktas_to_tenths`: Okta-to-tenth scaling ($8\text{ oktas} = 10\text{ tenths}$)
23. `test_dayfirst_date_parsing`: International DD/MM/YYYY date parsing
24. `test_pipeline_does_not_delete_user_files`: Verifies user files are never wiped during pipeline setup
25. `test_iso_date_parsing_january_not_february`: Ensures ISO dates `YYYY-MM-DD` never have day/month swapped
26. `test_blank_and_negative_emission_rates_fail_pre_run`: Strict validation of blank and negative rates
27. `test_geographic_crs_blocked_epsg4269_and_crs84`: Blocks non-projected geographic coordinate systems
28. `test_source_named_e101_not_flagged_as_fatal_error`: Regex precision guarding against false error codes
29. `test_excel_import_warns_on_blank_source_id`: Enforces non-blank source IDs and strict mode handling
30. `test_sfc_start_year_detection_from_full_path`: Year detection from full file paths
31. `test_roundtrip_all_geometries_and_attributes`: Multi-vertex bent road and polygon pit Excel round-trip fidelity
32. `test_synthetic_aermod_output_parser_branches`: Parsing synthetic completion banners, met error `MX E450`, and aborted run indicators
33. `test_plotfile_format_and_contour_generation`: Plotfile format parsing to CSV and GeoJSON contours using synthetic sample output
34. `test_unreadable_values_raise_error`: Blocks unit strings (`'35 m'`, `'150 C'`, `'18 m/s'`) with clear error messages
35. `test_feet_crs_blocked_epsg2263`: Rejects non-metric coordinate systems in feet (e.g. `EPSG:2263`)
36. `test_iso_and_dot_date_formats`: Handles `YYYY.MM.DD` and `YYYYMMDD` date formats without month/day swap
37. `test_exact_file_cleanup_preserves_user_files`: Exact target file cleanup protecting user CSV and GeoJSON files
38. `test_pre_run_check_validates_all_pollutants`: Validates all selected pollutants across the entire source inventory
39. `test_hour_24_date_shift_end_of_hour`: In "End of Hour" mode, shifts midnight 00:00 to previous day Hour 24
40. `test_qgis_null_handled_as_blank`: Treats QGIS NULL strings (`'NULL'`, `'<NULL>'`) as blank, applying schema defaults
41. `test_missing_sheets_skipped_in_excel_import`: Tracks present sheets so importing workbooks with omitted types never clears existing layers
42. `test_bad_coordinates_stop_with_sheet_and_row`: Strict validation reporting exact sheet and row for missing coordinates
43. `test_bent_roads_modeled_as_multi_segment_lines`: Divides polyline bent roads into multi-segment LineSource elements with length-proportional emissions
44. `test_missing_aermod_out_flagged_as_fatal`: Flags missing `aermod.out` as fatal execution error
45. `test_group_names_no_collision`: Truncates source groups to $\le 8$ characters with suffix preservation to prevent collisions
46. `test_vertex_typo_raises_error`: Validates coordinate numbers and catches letter typos (`65O500`) with sheet/row context
47. `test_openpit_custom_polygon_preserved_roundtrip`: Preserves custom polygon shape on round-trip Excel export/import
48. `test_first_timestamp_midnight_warning`: Emits advisory QA/QC warning when first record begins at 00:00 under End of Hour
49. `test_long_road_names_no_collision`: Generates collision-free $\le 12$-character IDs for multi-segment lines with similar names
50. `test_duplicate_road_vertices_filtered`: Filters consecutive duplicate/double-click vertices in polyline road geometries
51. `test_point_source_missing_stack_params_fail_pre_run`: Halts pre-run validation if stack height, temperature, velocity, or diameter are omitted
52. `test_subprocess_cancel_kills_process`: Launches a fake sleeping subprocess, waits until running, cancels it, and confirms child PID is killed
53. `test_real_epa_aermod_end_to_end_run`: Optional integration test (skipped if `/usr/local/bin/aermod` is absent) checking input acceptance, run completion banner, and non-zero output — not yet a numerical EPA benchmark
54. `test_large_stdout_stderr_does_not_hang`: Emits ~150 KB each to stdout/stderr from a fake binary to confirm `DEVNULL` prevents pipe deadlock
55. `test_openpit_move_xy_in_excel_translates_vertices`: Confirms moving `x`/`y` of an `OPENPIT` in Excel translates its polygon vertices while preserving shape
56. `test_duplicate_bent_road_names_blocked`: Blocks duplicate source IDs (case-insensitive) across bent roads before splitting
57. `test_midnight_warning_suppressed_for_start_of_hour`: Confirms midnight `00:00` warning only appears under `end_of_hour`, not `start_of_hour`
