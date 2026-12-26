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
│   └── test_core.py            # Pytest unit tests for all core modules (13 tests)
├── MANUAL.md                   # Complete Installation & User Manual
├── requirements.txt            # pyaermod, pandas, openpyxl, numpy, matplotlib, pyproj, pytest
└── README.md                   # Windows 11 installation and user guide
```

---

## Priority 1 Features Included

### 1. Pre-Run Validation & Readable Error Checks
- **Pre-Execution Linting**: Catches missing or zero stack release heights, negative emission rates, non-positive stack inside diameters, and invalid/empty `.sfc` or `.pfl` files *before* invoking `aermod.exe`.
- **AERMOD Output Parser**: Instead of forcing environmental consultants to hunt through thousands of lines in raw `aermod.out` files, the plugin extracts only `FATAL` and `WARNING` messages and surfaces them in a readable pop-up dialog and log panel.

### 2. Source Groups (`SRCGROUP`) & Per-Group Contours
- **Source Apportionment**: Tag any source with a group tag (e.g., `MINING`, `HAUL_RD`, `CHP`, `ALL`). Group tags are automatically sanitized to EPA AERMOD's 8-character keyword limit.
- **Individual Plotfiles & Contours**: The model generates separate `PLOTFILE` cards for each group in a single AERMOD run. The output parser produces group-specific CSVs (`results_<GRP>.csv`) and GeoJSON contours (`contours_<GRP>.geojson`) that load automatically as separate colored layers onto the QGIS canvas.

### 3. Excel Import / Export for Emission Sources (AERMOD View Style)
- **Export Template**: Click **Export Sources to Excel** to export the entire digitised inventory into an `.xlsx` workbook with dedicated sheets for `PROJECT_INFO`, `POINT`, `LINE`, `AREAPOLY`, and `OPENPIT`.
- **Bulk Editing**: Environmental engineers can edit emission rates, stack parameters, and coordinates in Excel.
- **Import Back to QGIS**: Click **Import Sources from Excel** to populate native QGIS layers with full geometry and attributes intact.

### 4. Multi-Pollutant Runs (Multi-Chem)
- **Batch Processing**: Run dispersion models for multiple pollutants (`PM10`, `PM2.5`, `SO2`, `NOx`) from the exact same geometry without duplicating QGIS projects or layers.
- **Clean Segregation**: Runs are executed in clean, dedicated subdirectories (`<output_dir>/PM10/`, `<output_dir>/PM2.5/`, etc.) with properly formatted AERMOD keywords (`PM10`, `PM25`, `SO2`, `NO2`).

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
| **`POINT`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`release_h`<br>`temp_k`<br>`exit_vel`<br>`diam_m`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>m<br>K<br>m/s<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `CHP`, `ALL`)<br>Emission rate<br>Stack release height<br>Gas exit temperature<br>Gas exit velocity<br>Stack inside diameter<br>Base elevation MSL |
| **`LINE`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`release_h`<br>`init_sy`<br>`init_sz`<br>`width_m`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>m<br>m<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `HAUL_RD`, `ALL`)<br>Total emission rate<br>Release height<br>Initial $\sigma_y$<br>Initial $\sigma_z$<br>Roadway width<br>Base elevation MSL |
| **`AREAPOLY`**| `source_id`<br>`src_group`<br>`emis_rate`<br>`release_h`<br>`init_sz`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `MINING`, `ALL`)<br>Total emission rate<br>Release height<br>Initial $\sigma_z$<br>Base elevation MSL |
| **`OPENPIT`** | `source_id`<br>`src_group`<br>`emis_rate`<br>`release_h`<br>`pit_depth`<br>`base_elev` | `str`<br>`str`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>-<br>g/s<br>m<br>m<br>m | Unique identifier<br>Source group tag ($\le 8$ chars, e.g. `MINING`, `ALL`)<br>Total emission rate<br>Release height<br>Average pit depth<br>Base elevation MSL |

---

## Step-by-Step Workflow

### Tab 1 — Meteorological Preprocessing & QA/QC
1. Open the plugin dock widget.
2. Under **Met Excel (.xlsx)**, select your hourly weather spreadsheet.
   - Expected columns (case-insensitive): `datetime`, `wd`, `ws`, `temp_c`, `rh`, `cloud`.
3. *(Optional)* Click **Check / Audit Met Data**:
   - Audits temperature physical bounds (e.g. detecting Kelvin temperatures mistakenly entered in Celsius), negative wind speeds, corrupt timestamps, and Sentinel `-999` codes.
   - Points directly to the **exact Excel row number** for rapid correction.
4. Enter site coordinates (**Latitude** and **Longitude**).
5. Select an output folder.
6. Click **Generate SFC & PFL**. The module converts calm winds, converts hours to AERMOD's 1-24 convention, computes screening boundary layer parameters, writes `site.sfc` and `site.pfl`, and auto-fills Tab 3 paths.

### Tab 2 — Sources Digitizing & Excel Import/Export
1. **Digitizing**: Click **Add Point**, **Add Line**, **Add Polygon**, or **Add OpenPit** to create fixed-schema layers and digitize features on the map.
2. **Assign Groups**: Set the `src_group` field (e.g., `MINING`, `HAUL_RD`, `CHP`) for EIA source apportionment.
3. **Excel Template Export/Import**:
   - Click **Export Sources to Excel** to save the layers into a multi-sheet spreadsheet.
   - Edit emission rates or source heights in bulk in Excel.
   - Click **Import Sources from Excel** to load the spreadsheet directly back into QGIS layers.

### Tab 3 — DEM & Multi-Pollutant Execution
1. Verify `.sfc` and `.pfl` files are populated.
2. *(Optional)* Select a DEM GeoTIFF if elevation processing is desired with `aermap.exe`. (If omitted, the model runs cleanly in `FLAT` terrain mode).
3. Ensure the **EPA Bin Folder** points to your directory containing `aermod.exe`.
4. Select one or more **Pollutants** (`PM10`, `PM2.5`, `SO2`, `NOx`) and an **Averaging Period** (`1`, `24`, `ANNUAL`).
5. Set receptor grid spacing and radius.
6. Click **Run AERMOD**:
   - Validates all input parameters before invocation.
   - Generates 5-pathway `.inp` files and separate `SRCGROUP` plotfile definitions.
   - Executes `aermod.exe`.
   - Parses results into CSVs and GeoJSON contours.
   - Renders graduated color ramps directly on the QGIS canvas.

---

## Headless Unit Testing

To run the automated headless test suite:

```bash
pytest tests/test_core.py -v
```

All 13 core test scenarios execute headlessly without QGIS or PyQt:
1. `test_schema_definitions`: Schema verification with `src_group`
2. `test_schema_attribute_validation`: Attribute coercion, sanitization, and defaults
3. `test_excel_to_sfc_pfl_24hr_synthetic`: 24-hr met conversion, 1-24 hour convention, calm handling
4. `test_excel_to_sfc_pfl_missing_columns`: Clear error reporting for missing headers
5. `test_excel_to_sfc_pfl_absurd_data_points_to_exact_rows`: Audit QA/QC pointing to exact Excel row numbers
6. `test_excel_to_sfc_pfl_recovers_sentinels_and_calms`: Sentinel recovery and calm clipping
7. `test_source_excel_export_and_import_roundtrip`: Full round-trip Excel source template import/export
8. `test_validate_aermod_pre_run_catches_invalid_inputs`: Pre-run validation for emissions and heights
9. `test_aermod_runner_generate_inp`: 5-pathway deck with `SRCGROUP` and per-group plotfiles
10. `test_extract_readable_aermod_errors`: Parsing `aermod.err`/`aermod.out` without raw dump
11. `test_aermod_runner_plotfile_parsing_to_csv_and_geojson`: Plotfile parsing and Matplotlib 3.8+ `cs.allsegs` contours
12. `test_run_multi_pollutant_pipeline_batch_directory_structure`: Multi-chem batch segregation
13. `test_run_aermod_pipeline_graceful_missing_binary`: Graceful missing binary error handling
