# AERMOD EIA Helper (`aermod_qgis`): Installation & User Manual

Welcome to the **AERMOD EIA Helper** manual. This document provides a complete guide for environmental engineers, air quality consultants, and GIS analysts to install, configure, and use the `aermod_qgis` plugin on **Windows 11** for regulatory and screening air dispersion modeling.

---

## Table of Contents

1. [System Overview & Architecture](#1-system-overview--architecture)
2. [Prerequisites & Requirements](#2-prerequisites--requirements)
3. [Step-by-Step Installation on Windows 11](#3-step-by-step-installation-on-windows-11)
   - [3.1 Install Python Dependencies in QGIS](#31-install-python-dependencies-in-qgis)
   - [3.2 Deploy Plugin to QGIS Profile](#32-deploy-plugin-to-qgis-profile)
   - [3.3 Install US EPA Binaries (AERMOD & AERMAP)](#33-install-us-epa-binaries-aermod--aermap)
   - [3.4 Enable Plugin in QGIS](#34-enable-plugin-in-qgis)
4. [Quickstart Tutorial (15-Minute EIA Run)](#4-quickstart-tutorial-15-minute-eia-run)
5. [Detailed Module Workflows](#5-detailed-module-workflows)
   - [5.1 Tab 1 — Meteorological Preprocessing & QA/QC](#51-tab-1--meteorological-preprocessing--qaqc)
   - [5.2 Tab 2 — Emission Sources Digitizing & Excel Import/Export](#52-tab-2--emission-sources-digitizing--excel-importexport)
   - [5.3 Source Groups (`SRCGROUP`) & Source Apportionment](#53-source-groups-srcgroup--source-apportionment)
   - [5.4 Tab 3 — DEM & Multi-Pollutant Dispersion Execution](#54-tab-3--dem--multi-pollutant-dispersion-execution)
   - [5.5 Pre-Run Validation & Error Extraction](#55-pre-run-validation--error-extraction)
6. [Results Interpretation & GIS Visualization](#6-results-interpretation--gis-visualization)
7. [Headless Unit Testing & Automation](#7-headless-unit-testing--automation)
8. [Troubleshooting & Frequently Asked Questions](#8-troubleshooting--frequently-asked-questions)

---

## 1. System Overview & Architecture

`aermod_qgis` couples the spatial capabilities of **QGIS** with the regulatory dispersion physics of the **US EPA AERMOD** model and **`pyaermod`**.

### Decoupled Pure Python Architecture

To ensure stability, testability, and automated verification, `aermod_qgis` is architecturally decoupled into two layers:

```mermaid
flowchart TD
    subgraph QGIS_UI["QGIS User Interface (Thin Wrapper)"]
        UI_Tab1["Tab 1: Met Prep & QA/QC"]
        UI_Tab2["Tab 2: Source Layers & Excel I/O"]
        UI_Tab3["Tab 3: DEM & AERMOD Execution"]
        QGIS_Canvas["QGIS Map Canvas (Graduated Contours)"]
    end

    subgraph Core_Engine["Pure Python Core Engine (No QGIS/PyQt Dependencies)"]
        MetConv["met_converter.py<br/>(Excel -> SFC/PFL + QA/QC)"]
        SourceXL["source_excel.py<br/>(Multi-Sheet Template I/O)"]
        Schemas["schema.py<br/>(POINT, LINE, AREAPOLY, OPENPIT)"]
        Validator["validate_aermod_pre_run()<br/>(Pre-Run Linting)"]
        Runner["aermod_runner.py<br/>(pyaermod 5-Pathway Generator)"]
        ErrParse["extract_readable_aermod_errors()<br/>(AERMOD Output Parser)"]
        ContourGen["parse_plotfile_to_csv_and_geojson()<br/>(Matplotlib 3.8+ cs.allsegs)"]
    end

    subgraph EPA_Binaries["US EPA Executables"]
        AERMAP["aermap.exe (Terrain Elevation Preprocessor)"]
        AERMOD["aermod.exe (Dispersion Model)"]
    end

    UI_Tab1 --> MetConv
    UI_Tab2 --> SourceXL
    UI_Tab2 --> Schemas
    UI_Tab3 --> Validator
    Validator --> Runner
    Runner --> AERMAP
    Runner --> AERMOD
    AERMOD --> ErrParse
    AERMOD --> ContourGen
    ContourGen --> QGIS_Canvas
```

- **`core/` Package (Pure Python)**: Contains all meteorological conversion algorithms, QA/QC sanity checks, fixed source schemas, Excel template serialization, `pyaermod` deck creation, subprocess execution, error filtering, and contour geometry extraction. **It does not import `qgis.core` or `PyQt`**, enabling automated headless unit testing with standard `pytest`.
- **QGIS GUI Layer (`plugin.py`, `dockwidget.py`, `source_layers.py`)**: Thin GUI layer managing the dock widget tabs, native digitizing tools, memory layer creation, and graduated symbology styling on the QGIS canvas.

---

## 2. Prerequisites & Requirements

| Component | Minimum Version | Recommended Version | Purpose |
| :--- | :--- | :--- | :--- |
| **Operating System** | Windows 10 (64-bit) | **Windows 11 (64-bit)** | Native execution of EPA Windows binaries |
| **QGIS** | 3.28 LTR ("Firenze") | **3.34 LTR or later** | Spatial digitizing, GIS canvas, and plugin host |
| **Python** | 3.9+ | **3.12** | Bundled automatically with modern QGIS installations |
| **EPA AERMOD** | 22112 | **23132 (or latest SCRAM release)** | Regulatory atmospheric dispersion solver |
| **EPA AERMAP** | 18081 | **Latest SCRAM release** | Optional DEM elevation preprocessor |

> [!IMPORTANT]
> **Coordinate Reference System (CRS) Requirement:**
> AERMOD expects coordinates in **meters** (Cartesian grid). Always set your QGIS Project CRS to a projected coordinate system such as **Universal Transverse Mercator (UTM)** (e.g., `WGS 84 / UTM Zone 33N`, `EPSG:32633` or your local UTM zone). **Do NOT use geographic degrees (`EPSG:4326`)** for AERMOD modeling.

---

## 3. Step-by-Step Installation on Windows 11

### 3.1 Install Python Dependencies in QGIS

QGIS on Windows uses its own bundled Python environment. Python packages must be installed into QGIS's Python, not your global system Python.

#### Option A: Via OSGeo4W Shell (Recommended for OSGeo4W QGIS)
1. In the Windows Start Menu, search for **OSGeo4W Shell**.
2. Right-click and choose **Run as Administrator** (or run as current user if installed in user space).
3. Run the following command:
   ```cmd
   python-qgis -m pip install pyaermod pandas openpyxl numpy matplotlib pyproj pytest
   ```

#### Option B: Via Windows Command Prompt (For QGIS Standalone)
1. Open Windows Command Prompt (`cmd.exe`).
2. Run pip using the standalone QGIS Python binary:
   ```cmd
   "C:\Program Files\QGIS 3.28.x\apps\Python39\python.exe" -m pip install pyaermod pandas openpyxl numpy matplotlib pyproj pytest
   ```
   *(Adjust path to match your QGIS version, e.g. `Python312` in QGIS 3.34+).*

---

### 3.2 Deploy Plugin to QGIS Profile

Clone or copy the `aermod_qgis` repository into your QGIS plugin directory.

1. Open File Explorer or Command Prompt on Windows 11.
2. The standard QGIS plugins path is:
   ```cmd
   %APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\
   ```
3. Copy the `aermod_qgis` directory into this folder:
   ```cmd
   xcopy /E /I /Y "C:\path\to\aermod_qgis" "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis"
   ```
   *Tip: For active developers, create a directory junction instead of copying:*
   ```cmd
   mklink /J "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis" "C:\path\to\aermod_qgis"
   ```

Verify the structure matches:
```text
%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis\
├── metadata.txt
├── __init__.py
├── plugin.py
├── dockwidget.py
├── source_layers.py
├── core\
└── bin\
```

---

### 3.3 Install US EPA Binaries (AERMOD & AERMAP)

Official EPA binaries are distributed freely on the EPA SCRAM portal:
1. Visit the **EPA SCRAM Dispersion Models** page:
   - [EPA AERMOD Model Executable](https://www.epa.gov/scram/air-quality-dispersion-modeling-preferred-and-recommended-models#aermod)
   - Download the Windows 64-bit executable zip (e.g. `aermod_exe.zip`).
2. *(Optional for elevated terrain)* Visit the **EPA AERMAP** page:
   - [EPA AERMAP Preprocessor](https://www.epa.gov/scram/air-quality-dispersion-modeling-related-model-support-programs#aermap)
   - Download the Windows executable zip.
3. Extract `aermod.exe` and `aermap.exe`.
4. Place both `.exe` files in the plugin's `bin/` directory:
   ```text
   %APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis\bin\aermod.exe
   %APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis\bin\aermap.exe
   ```
   *(Alternatively, you can place them in any folder on your PC, such as `C:\EPA\bin\`, and select that directory in Tab 3 of the plugin).*

---

### 3.4 Enable Plugin in QGIS

1. Start **QGIS Desktop**.
2. From the main menu, navigate to **Plugins** -> **Manage and Install Plugins...**
3. In the left panel, click **Installed**.
4. Find **AERMOD EIA Helper** in the list and check its box.
5. Close the dialog.
6. You will see:
   - A new toolbar button showing the AERMOD smoke stack icon.
   - A menu item under **Plugins** -> **AERMOD EIA** -> **AERMOD EIA Helper**.
7. Click the icon or menu item to toggle the 3-tab **AERMOD EIA Helper Dock Widget**.

---

## 4. Quickstart Tutorial (15-Minute EIA Run)

Follow these steps for a complete run from raw met data to styled concentration contours:

```
[Step 1: Set UTM CRS] ──> [Step 2: Generate Met Files] ──> [Step 3: Add Sources] ──> [Step 4: Run AERMOD] ──> [Step 5: View Contours]
```

1. **Set Project CRS**: Open a new QGIS project, go to **Project -> Properties -> CRS**, and choose your projected UTM CRS (e.g., `EPSG:32633` or `EPSG:32643`).
2. **Process Weather Data (Tab 1)**:
   - Select your hourly Excel file (e.g., `met.xlsx`).
   - Click **Check / Audit Met Data** to verify clean physical ranges.
   - Enter your site's Latitude and Longitude.
   - Click **Generate SFC & PFL**.
3. **Digitize Sources (Tab 2)**:
   - Click **Add Point**. Click on the map to place an industrial stack.
   - In the popup attribute form, set `source_id` = `STACK_01`, `src_group` = `CHP`, `emis_rate` = `15.0 g/s`, `release_h` = `45 m`, `temp_k` = `420 K`, `exit_vel` = `18 m/s`, `diam_m` = `2.5 m`.
   - Click **Add Line**. Draw a haul road line, right-click to finish, set `src_group` = `HAUL_RD`, `emis_rate` = `3.0 g/s`, `width_m` = `12 m`.
4. **Execute Model (Tab 3)**:
   - Select pollutant checkboxes: `PM10` and `PM2.5`.
   - Set averaging time to `24-HR`.
   - Set receptor grid: spacing = `100 m`, radius = `1500 m`.
   - Click **Run AERMOD**.
5. **Analyze Dispersion Results**:
   - The plugin verifies inputs, runs `aermod.exe`, parses plotfiles, and loads vector contours directly into the QGIS canvas grouped by source apportionment tags (`CHP`, `HAUL_RD`, `ALL`).

---

## 5. Detailed Module Workflows

### 5.1 Tab 1 — Meteorological Preprocessing & QA/QC

AERMOD requires surface (`.sfc`) and profile (`.pfl`) meteorological files. Tab 1 converts standard consultant spreadsheets into AERMOD formats.

#### Input Spreadsheet Requirements
The spreadsheet (`.xlsx` or `.xls`) must contain an hourly time series with the following column headers (case-insensitive matching):

| Expected Header | Accepted Aliases | Format / Unit | Description |
| :--- | :--- | :--- | :--- |
| `datetime` | `date`, `timestamp`, `time` | `YYYY-MM-DD HH:MM` or Excel datetime | Hourly timestamp |
| `wd` | `wind_dir`, `direction`, `wdir` | Degrees ($0^\circ - 360^\circ$) | Wind direction (from where wind blows) |
| `ws` | `wind_speed`, `wspd`, `speed` | Meters per second ($\text{m/s}$) | Wind speed |
| `temp_c` | `temperature`, `temp`, `t2m` | Degrees Celsius ($^\circ\text{C}$) | Ambient dry bulb temperature |
| `rh` | `relative_humidity`, `humidity` | Percentage ($0 - 100\%$) | Relative humidity |
| `cloud` | `cloud_cover`, `cc`, `total_cloud` | Tenths ($0 - 10$) or Oktas ($0 - 8$) | Total cloud cover |

#### Built-in QA/QC Auditor (`validate_met_excel`)
Clicking **Check / Audit Met Data** runs an automated audit before file generation:
- **Temperature Validation**: Flags values outside $[-60^\circ\text{C}, +60^\circ\text{C}]$. Automatically catches Kelvin temperatures (e.g. $300\text{ K}$) accidentally entered in Celsius columns and points to the exact Excel row.
- **Negative Wind Speeds**: Flags physical impossibilities ($ws < 0$) with exact row pointers.
- **Calm Wind Processing**: Preserves true calm wind records (0.0 m/s) so that AERMOD's regulatory calm-hour routine applies native calm-hour treatment without artificial wind direction bias.
- **Sentinel Replacement**: Auto-interpolates isolated `-999` or `NaN` values with clear warning logs.
- **Hour Convention**: Automatically shifts standard `00:00 - 23:00` timestamps into AERMOD's required `01:00 - 24:00` convention.
  - *Midnight 00:00 Warning*: When using the standard "End of Hour" convention, a record starting at `00:00` shifts to Hour 24 of the preceding day. The auditor emits an explicit advisory warning suggesting "Start of Hour" if your meteorological dataset starts at midnight on Day 1.
- **AERMET Header Format Compliance**: The surface file (`.sfc`) header is generated strictly conforming to US EPA AERMET v23132 Fortran fixed-format read specifications (`VERSION: 23132` with single space). This guarantees compatibility with EPA AERMOD Fortran read routines (`BUFFER(K+8:K+13)` in `meset.f`) preventing version mismatch fatal errors (`ME E395`).

---

### 5.2 Tab 2 — Emission Sources Digitizing & Excel Import/Export

Tab 2 provides 4 fixed-schema source types conforming strictly to EPA AERMOD definitions:

| Source Type | Geometry | Key Parameters & Default Units | Typical Real-World Applications |
| :--- | :--- | :--- | :--- |
| **`POINT`** | Point | `source_id` (str), `src_group` (str), `emis_rate` ($\text{g/s}$), `release_h` ($\text{m}$), `temp_k` ($\text{K}$), `exit_vel` ($\text{m/s}$), `diam_m` ($\text{m}$), `base_elev` ($\text{m}$) | Power plant stacks, boiler flues, emergency diesel generators, flares |
| **`LINE`** | LineString | `source_id` (str), `src_group` (str), `emis_rate` ($\text{g/s}$), `release_h` ($\text{m}$), `init_sy` ($\text{m}$), `init_sz` ($\text{m}$), `width_m` ($\text{m}$), `base_elev` ($\text{m}$) | Mine haul roads, public roadways, overland conveyor belts |
| **`AREAPOLY`**| Polygon | `source_id` (str), `src_group` (str), `emis_rate` ($\text{g/s}$), `release_h` ($\text{m}$), `init_sz` ($\text{m}$), `base_elev` ($\text{m}$) | Coal stockpiles, fugitive dust tailings, wastewater treatment lagoons |
| **`OPENPIT`** | Polygon | `source_id` (str), `src_group` (str), `emis_rate` ($\text{g/s}$), `release_h` ($\text{m}$), `pit_depth` ($\text{m}$), `base_elev` ($\text{m}$) | Open-cast coal/iron mines, granite quarries, aggregate excavations |

#### Source Attribute Specifications & Validation Rules
- **Mandatory Point Stack Parameters**: `release_h`, `temp_k`, `exit_vel`, and `diam_m` have **no arbitrary defaults** (`None` by default). Leaving any of these fields blank or non-positive halts pre-run validation with an explicit error specifying the source ID and invalid parameter.
- **Line Sources (Haul Roads)**: Multi-vertex polyline roads are automatically decomposed into length-proportional linear segments. Consecutive duplicate vertices (e.g., from double-clicking during digitizing, distance $< 0.01\text{ m}$) are automatically pruned. Multi-segment roads generate collision-free, $\le 12$-character source IDs (e.g., `HAUL_RD_N01`, `HAUL_RD_S01`) ensuring distinct identifiers in `SRCGROUP` cards.
- **Open Pit Polygon Geometry**: QGIS and Excel templates store full polygon shapes (such as trapezoids, diamonds, or irregular quarry boundaries) in the `vertices` column. Moving `x` or `y` in Excel translates the polygon vertices by that offset while keeping its shape; editing `x_dimension`/`y_dimension` rebuilds the rectangle. **Known limit**: AERMOD's `OPENPIT` source expects a rectangular pit, so the plugin converts each pit to its axis-aligned bounding box when generating `aermod.inp`.
- **Emission Rates & Area Normalization**: Field inputs are entered as total mass rates ($\text{g/s}$). The engine automatically normalizes `LINE`, `AREAPOLY`, and `OPENPIT` emissions into area-based rates ($\text{g}/(\text{s}\cdot\text{m}^2)$) required by AERMOD's dispersion solver.

#### Bulk Editing via Excel Templates (AERMOD View Style)
For large inventories with dozens of sources:
1. Click **Export Sources to Excel**:
   - Creates a multi-sheet `.xlsx` file containing `PROJECT_INFO`, `POINT`, `LINE`, `AREAPOLY`, and `OPENPIT`.
   - Populates coordinates ($x, y$ or vertex list) and all physical emission parameters.
2. Edit numbers in Excel (e.g. apply emission reductions or new stack heights).
   - *Strict Coordinate Validation*: The importer strictly checks coordinate numbers. Any typos (such as `65O500` with the letter O) immediately halt the import, identifying the exact sheet name, row number, and source ID.
3. Click **Import Sources from Excel**:
   - Prompts user to confirm replacement or append.
   - Re-imports geometry and attributes cleanly into QGIS vector layers inside an edit session. A popup confirms import and reminds the user to save edits or use `Ctrl+Z` to undo.

---

### 5.3 Source Groups (`SRCGROUP`) & Source Apportionment

In Environmental Impact Assessments (EIAs), consultants must frequently quantify the contribution of specific facility activities (e.g. mining pit vs. haul roads vs. power plant).

1. In the source attribute table, assign any tag to the `src_group` field:
   - e.g. `MINING`, `HAUL_RD`, `CHP`, `BOILER`, `FUGITIVE`.
2. **EPA 8-Character Rule**: Source group names must not exceed 8 characters. The plugin automatically cleans, capitalizes, and truncates tags to $\le 8$ characters (e.g., `HAUL_ROAD` -> `HAUL_RD`).
3. During execution, the plugin writes:
   ```text
   SO SRCGROUP CHP STACK_01 STACK_02
   SO SRCGROUP HAUL_RD ROAD_01 ROAD_02
   OU PLOTFILE 24 CHP FIRST aermod_CHP.plt
   OU PLOTFILE 24 HAUL_RD FIRST aermod_HAUL_RD.plt
   OU PLOTFILE 24 ALL FIRST aermod_ALL.plt
   ```
4. One single AERMOD run produces individual concentration outputs for each group, saving hours of repeated simulations.

---

### 5.4 Tab 3 — DEM & Multi-Pollutant Dispersion Execution

Tab 3 configures simulation physics, receptor grids, and binary paths.

#### Multi-Pollutant Runs (Multi-Chem)
Instead of creating duplicate QGIS projects for different chemicals:
1. Check the desired pollutants: `PM10`, `PM2.5`, `SO2`, `NOx`.
2. Select Averaging Period: `1-HR`, `24-HR`, or `ANNUAL`.
3. The plugin generates individual run batches in dedicated subdirectories:
   ```text
   run_output/
   ├── PM10/
   │   ├── aermod.inp
   │   ├── aermod_ALL.plt
   │   ├── results_ALL.csv
   │   └── contours_ALL.geojson
   ├── PM2.5/
   ├── SO2/
   └── NOx/
   ```

#### Terrain Handling (`FLAT` Only — `AERMAP` Not Yet Integrated)
- **Current Behavior (`FLAT`)**: Runs currently use `FLAT` terrain (`ELEV` is not populated from a DEM).
- **DEM Picker (`ELEVATED` — Planned)**: Selecting a GeoTIFF DEM file does **not** run `aermap.exe` yet; the runner logs a warning and falls back to `FLAT` terrain. Prepare elevated receptor terrain externally with EPA `AERMAP` before relying on results for complex terrain.

---

### 5.5 Pre-Run Validation, Subprocess Cancellation & Error Extraction

To catch common input errors before running AERMOD and prevent model crashes:

1. **Pre-Run Linting & Input Verification**:
   - **Stack Parameters**: Ensures point sources specify $H > 0\text{ m}$, $T > 0\text{ K}$, $V \ge 0\text{ m/s}$, and $D > 0\text{ m}$. Missing parameters or blanks halt immediately before binary invocation.
   - **Duplicate & Invalid IDs**: Rejects duplicate `source_id` values (case-insensitive) across all sources before splitting bent roads. Verifies source IDs do not exceed 12 characters and source group names do not exceed 8 characters (EPA AERMOD keyword limits).
   - **Emission Rates**: Ensures all selected pollutant rates are strictly non-negative and non-blank.
   - **CRS Projection**: Rejects geographic coordinate systems (`EPSG:4326`, `EPSG:4269`) and imperial foot units (`EPSG:2263`), enforcing projected metric grids (UTM).
   - **Meteorological Files**: Verifies read permissions, non-empty files, and sequential dates in `.sfc` and `.pfl`.

2. **Clean Subprocess Execution & Cancellation**:
   - Model execution runs inside a background worker thread (`QThread`) utilizing `subprocess.Popen` with `stdout`/`stderr` redirected to `subprocess.DEVNULL` so unread pipe buffers cannot stall multi-year runs.
   - **Immediate Process Termination**: Clicking the **Cancel** button, closing the DockWidget, or unloading the plugin immediately calls `proc.kill()` on the running `aermod.exe` process. This prevents orphaned background processes and avoids multiple runs writing to the same directory.

3. **Run Completion Check & Error Extraction**:
   - An optional integration test (`test_real_epa_aermod_end_to_end_run`) checks input file acceptance, successful run completion, and non-zero output generation when a compiled AERMOD binary is installed at `/usr/local/bin/aermod` (it is skipped when absent). **It does not yet validate concentrations against published US EPA test-case outputs.**
   - Requires the official `AERMOD FINISHES SUCCESSFULLY` completion banner in `aermod.out`. If the banner is missing, the run is flagged as a failure even if an incomplete plotfile was written.
   - If AERMOD halts, the plugin intercepts `aermod.err` and `aermod.out`, extracting only `FATAL` and `WARNING` messages (including meteorological runtime errors such as `MX E450`) and presenting them in a structured dialog:
   ```text
   [AERMOD FATAL ERROR]
   SO E100 Source STACK_01: Stack exit velocity cannot be negative.
   ME E450 Met data error: Incompatible surface file record format.
   ```

> [!WARNING]
> **Known Limits for EIA / Regulatory Use**
> - **Terrain is flat**: `AERMAP` is not yet wired into the plugin.
> - **Screening met converter**: The built-in Excel converter uses fixed screening guesses for heat flux, roughness, and mixing height — replace its output with official `AERMET` files for regulatory/EIA submissions.
> - **Rectangular open pits**: Irregular `OPENPIT` polygons are converted to axis-aligned bounding boxes in `aermod.inp`.
> - **Contour holes**: Inner polygon holes are currently filled when generating contour GeoJSON bands.
> - **Numerical benchmark pending**: Predicted concentrations have not yet been benchmarked against published US EPA test-case outputs (target agreement within ~1%).

---

## 6. Results Interpretation & GIS Visualization

When execution finishes, the plugin automatically:
1. Generates `results_<GRP>.csv`: A tabular table with columns `x`, `y`, `max_conc`, `rank`, `date`, `group`.
2. Generates `contours_<GRP>.geojson`: Smooth vector contour polygons generated using Matplotlib 3.8+ `cs.allsegs`.
3. Loads contours into the QGIS map with a graduated color ramp (Blue $\rightarrow$ Green $\rightarrow$ Yellow $\rightarrow$ Red) classified by concentration levels.

```
+-----------------------------------------------------------+
| QGIS Map Canvas                                           |
|                                                           |
|       (Contours: PM10 24-HR High 1st Max)                 |
|                                                           |
|            [ 10.0 - 25.0 µg/m³ ]  (Green)                 |
|            [ 25.0 - 50.0 µg/m³ ]  (Yellow)                |
|            [ 50.0 - 100.0 µg/m³]  (Orange)                |
|            [ > 100.0 µg/m³     ]  (Red Exceedance Zone)   |
|                                                           |
|       * STACK_01 (Point)                                  |
|       === HAUL_RD (Line)                                  |
+-----------------------------------------------------------+
```

---

## 7. Headless Unit Testing & Automation

Because the `core/` package has zero QGIS dependencies, developers and CI/CD pipelines can run tests headlessly:

```bash
# In your terminal or command prompt:
cd aermod_qgis
pytest tests/test_core.py -v
```

### Included Test Suite (57 Scenarios)
The headless unit test suite (`tests/test_core.py`) covers 57 scenarios:
1. `test_schema_definitions`: Validates schema fields and `src_group` tags.
2. `test_schema_attribute_validation`: Tests data coercion and default values.
3. `test_excel_to_sfc_pfl_24hr_synthetic`: 24-hour met conversion without NaNs.
4. `test_excel_to_sfc_pfl_missing_columns`: Proper exception raising on missing met columns.
5. `test_excel_to_sfc_pfl_absurd_data_points_to_exact_rows`: QA/QC audit pointing to exact Excel row numbers.
6. `test_excel_to_sfc_pfl_recovers_sentinels_and_calms`: Sentinel interpolation and calm preservation.
7. `test_source_excel_export_and_import_roundtrip`: Full round-trip Excel template export/import.
8. `test_validate_aermod_pre_run_catches_invalid_inputs`: Catches negative rates, zero heights/diameters.
9. `test_aermod_runner_generate_inp`: Validates 5-pathway input deck with `SRCGROUP` and `PLOTFILE` lines.
10. `test_extract_readable_aermod_errors`: Tests error extraction from `.err` and `.out`.
11. `test_aermod_runner_plotfile_parsing_to_csv_and_geojson`: Parses `.plt` to CSV and GeoJSON polygon rings.
12. `test_run_multi_pollutant_pipeline_batch_directory_structure`: Tests multi-pollutant folder and deck creation.
13. `test_run_aermod_pipeline_graceful_missing_binary`: Ensures clean error reporting if `aermod.exe` is absent.
14. `test_dockwidget_import_with_stubbed_qgis`: Validates UI import without PyQt5/QGIS dependencies.
15. `test_emission_units_area_normalization`: Verifies area-based rate normalization $\text{g}/(\text{s}\cdot\text{m}^2)$ for LINE, AREAPOLY, and OPENPIT.
16. `test_pollutant_specific_emission_rates`: Multi-pollutant specific rate field parsing and verification.
17. `test_dem_fallback_to_flat_when_aermap_absent`: Flat terrain fallback logging when AERMAP is unconfigured.
18. `test_false_success_prevention`: Ensures failed binary runs never return `ok: True`.
19. `test_no_invented_sources_and_sample_rows_not_reimported`: Guards against phantom dummy stacks or sample rows.
20. `test_vector_wind_direction_interpolation`: Circular vector decomposition for wind direction gaps across north ($350^\circ \leftrightarrow 10^\circ$).
21. `test_error_parser_does_not_flag_w481_as_fatal`: Distinguishes benign regulatory warnings from fatal errors.
22. `test_cloud_cover_oktas_to_tenths`: Explicit cloud cover unit scaling between oktas and tenths.
23. `test_dayfirst_date_parsing`: Ambiguous day-first date format handling.
24. `test_pipeline_does_not_delete_user_files`: Verifies user files are never wiped during pipeline setup.
25. `test_iso_date_parsing_january_not_february`: Ensures ISO dates `YYYY-MM-DD` never have day/month swapped.
26. `test_blank_and_negative_emission_rates_fail_pre_run`: Strict validation of blank and negative rates.
27. `test_geographic_crs_blocked_epsg4269_and_crs84`: Blocks non-projected geographic coordinate systems.
28. `test_source_named_e101_not_flagged_as_fatal_error`: Regex precision guarding against false error codes.
29. `test_excel_import_warns_on_blank_source_id`: Enforces non-blank source IDs and strict mode handling.
30. `test_sfc_start_year_detection_from_full_path`: Year detection from full file paths.
31. `test_roundtrip_all_geometries_and_attributes`: Multi-vertex bent road and polygon pit Excel round-trip fidelity.
32. `test_synthetic_aermod_output_parser_branches`: Parsing of synthetic completion banners, met error `MX E450`, and aborted run indicators in `aermod.out`.
33. `test_plotfile_format_and_contour_generation`: Plotfile format parsing to CSV and GeoJSON contours using synthetic sample output.
34. `test_unreadable_values_raise_error`: Blocks unit strings (`'35 m'`, `'150 C'`, `'18 m/s'`) with clear error messages.
35. `test_feet_crs_blocked_epsg2263`: Rejects non-metric coordinate systems in feet (e.g. `EPSG:2263`).
36. `test_iso_and_dot_date_formats`: Handles `YYYY.MM.DD` and `YYYYMMDD` date formats without month/day swap.
37. `test_exact_file_cleanup_preserves_user_files`: Exact target file cleanup protecting `results_baseline_aaq.csv` and `contours_dem_5m.geojson`.
38. `test_pre_run_check_validates_all_pollutants`: Validates all selected pollutants across the entire source inventory.
39. `test_hour_24_date_shift_end_of_hour`: In "End of Hour" mode, shifts midnight 00:00 to previous day Hour 24 for sequential 1..24 hourly records.
40. `test_qgis_null_handled_as_blank`: Treats QGIS NULL strings (`'NULL'`, `'<NULL>'`) and empty variants as blank, applying schema defaults.
41. `test_missing_sheets_skipped_in_excel_import`: Tracks present sheets so importing workbooks with omitted source types never clears existing layers.
42. `test_bad_coordinates_stop_with_sheet_and_row`: Strict validation reporting exact sheet and row for missing or invalid coordinates.
43. `test_bent_roads_modeled_as_multi_segment_lines`: Divides polyline bent roads into multi-segment LineSource elements with length-proportional emissions and segment IDs in `SRCGROUP`.
44. `test_missing_aermod_out_flagged_as_fatal`: Flags missing `aermod.out` as fatal execution error.
45. `test_group_names_no_collision`: Truncates source groups to $\le 8$ characters with suffix preservation to prevent group name collisions.
46. `test_vertex_typo_raises_error`: Catches non-numeric coordinate tokens (e.g. `65O500` with letter O) with exact sheet name, row number, and source ID.
47. `test_openpit_custom_polygon_preserved_roundtrip`: Verifies custom non-rectangular pit polygon geometries (e.g. diamond/trapezoid) are strictly preserved during Excel round-trip.
48. `test_first_timestamp_midnight_warning`: Emits an advisory warning when meteorological data starts at `00:00` under "End of Hour" convention.
49. `test_long_road_names_no_collision`: Generates distinct, collision-free $\le 12$-character segment IDs for multi-segment lines with similar long names.
50. `test_duplicate_road_vertices_filtered`: Automatically filters out accidental consecutive duplicate/double-click vertices ($< 0.01\text{ m}$) in road alignments.
51. `test_point_source_missing_stack_params_fail_pre_run`: Halts pre-run validation when point stack release height, temperature, velocity, or diameter are omitted.
52. `test_subprocess_cancel_kills_process`: Launches a fake sleeping subprocess, waits until it is running, cancels it, and confirms the child PID is killed.
53. `test_real_epa_aermod_end_to_end_run`: Optional integration test (skipped if `/usr/local/bin/aermod` is absent) checking input acceptance, run completion banner, and non-zero output generation — not yet a numerical benchmark against published EPA test-case concentrations.
54. `test_large_stdout_stderr_does_not_hang`: Emits ~150 KB each to stdout and stderr from a fake binary to confirm `DEVNULL` redirection prevents pipe deadlock.
55. `test_openpit_move_xy_in_excel_translates_vertices`: Confirms shifting `x`/`y` of an `OPENPIT` in Excel translates its polygon vertices while preserving its shape.
56. `test_duplicate_bent_road_names_blocked`: Blocks duplicate source IDs (case-insensitive) across bent roads before segment splitting.
57. `test_midnight_warning_suppressed_for_start_of_hour`: Confirms the midnight `00:00` warning only fires under `end_of_hour`, not `start_of_hour`.

---

## 8. Troubleshooting & Frequently Asked Questions

### Q: Why do my contours appear distorted or in the wrong place?
**A:** Ensure your QGIS Project CRS is set to a **Projected Coordinate System (such as UTM, in meters)**, NOT `WGS 84 (EPSG:4326, in degrees)`. AERMOD is a Cartesian model and requires metric coordinates.

### Q: I receive a message: "Official US EPA aermod.exe executable not found".
**A:** Download the EPA AERMOD binary from EPA SCRAM and place it in `%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis\bin\aermod.exe`, or select the folder containing `aermod.exe` in **Tab 3** under **EPA Bin Folder**.

### Q: My weather Excel produces an error: "Temperature value 305.0 exceeds physical limit".
**A:** Your spreadsheet contains temperatures in **Kelvin** (e.g. $305\text{ K} \approx 32^\circ\text{C}$). AERMOD EIA Helper expects temperatures in **Degrees Celsius** ($^\circ\text{C}$). Correct the column or convert $K - 273.15 \rightarrow ^\circ\text{C}$. The audit tool indicates the exact Excel row number.

### Q: How does AERMOD EIA Helper handle calm wind hours?
**A:** True calms ($ws = 0.0\text{ m/s}$) are preserved in the surface (`.sfc`) file rather than artificially clipped to 0.5 m/s, allowing AERMOD's built-in regulatory calm-hour routine to process them properly without imposing arbitrary wind directions.

### Q: How do I share my model with colleagues who don't have QGIS?
**A:** The output folder contains standard `results.csv` files (which open directly in Microsoft Excel) and `contours.geojson` (which can be viewed in Google Earth Pro, Web GIS, or ArcGIS).

---

*Authored for the `aermod_qgis` project. Compatible with US EPA AERMOD Model 23132 and QGIS 3.28 LTR+.*
