# AERMOD EIA Helper (`aermod_qgis`)

An open-source Python QGIS plugin designed for air quality Environmental Impact Assessment (EIA) dispersion modeling on **Windows 11** using `pyaermod` and official US EPA regulatory binaries (`aermod.exe`, `aermap.exe`).

---

## Architecture Overview

`aermod_qgis` employs a strict decoupling architecture:
- **`core/` package (Pure Python)**: Meteorological data conversion (`met_converter.py`), 5-pathway input deck generation, EPA binary invocation, `.PLT`/`.OUT` parsing, and CSV/GeoJSON contour export (`aermod_runner.py`), and fixed source schemas (`schema.py`). **Zero dependencies on `qgis.core` or `PyQt`**, enabling automated headless CI/CD and unit testing without QGIS installed.
- **QGIS UI Layer (`plugin.py`, `dockwidget.py`, `source_layers.py`)**: A lightweight PyQt/QGIS interface providing a 3-tab dock widget for meteorological processing, layer digitizing, model execution, and graduated contour styling.

```
aermod_qgis/
├── metadata.txt                # Standard QGIS plugin metadata (qgisMinimumVersion=3.28)
├── __init__.py                 # classFactory(iface) entry point
├── plugin.py                   # Toolbar icon + toggles DockWidget
├── dockwidget.py               # 3-tab PyQt5/QGIS DockWidget UI
├── source_layers.py            # Creates fixed-schema QGIS layers & triggers digitizing
├── core/
│   ├── __init__.py
│   ├── met_converter.py        # Pure Python: met.xlsx -> site.sfc & site.pfl
│   ├── aermod_runner.py        # Pure Python: sources + met + DEM -> aermod.inp -> aermod.exe -> results.csv + contours.geojson
│   └── schema.py               # Shared fixed attribute schema for POINT, LINE, AREAPOLY, OPENPIT
├── bin/
│   └── README.md               # Instructions to place official EPA aermod.exe and aermap.exe here
├── tests/
│   └── test_core.py            # Pytest unit tests for met_converter and aermod_runner using synthetic data
├── requirements.txt            # pyaermod, pandas, openpyxl, numpy, matplotlib, pyproj, pytest
└── README.md                   # Windows 11 OSGeo4W installation and testing instructions
```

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
| **`POINT`** | `source_id`<br>`emis_rate`<br>`release_h`<br>`temp_k`<br>`exit_vel`<br>`diam_m`<br>`base_elev` | `str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>g/s<br>m<br>K<br>m/s<br>m<br>m | Unique identifier<br>Emission rate<br>Stack release height<br>Gas exit temperature<br>Gas exit velocity<br>Stack inside diameter<br>Base elevation MSL |
| **`LINE`** | `source_id`<br>`emis_rate`<br>`release_h`<br>`init_sy`<br>`init_sz`<br>`width_m`<br>`base_elev` | `str`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>g/s<br>m<br>m<br>m<br>m<br>m | Unique identifier<br>Total emission rate<br>Release height<br>Initial $\sigma_y$<br>Initial $\sigma_z$<br>Roadway width<br>Base elevation MSL |
| **`AREAPOLY`**| `source_id`<br>`emis_rate`<br>`release_h`<br>`init_sz`<br>`base_elev` | `str`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>g/s<br>m<br>m<br>m | Unique identifier<br>Total emission rate<br>Release height<br>Initial $\sigma_z$<br>Base elevation MSL |
| **`OPENPIT`** | `source_id`<br>`emis_rate`<br>`release_h`<br>`pit_depth`<br>`base_elev` | `str`<br>`float`<br>`float`<br>`float`<br>`float` | -<br>g/s<br>m<br>m<br>m | Unique identifier<br>Total emission rate<br>Release height<br>Average pit depth<br>Base elevation MSL |

---

## Step-by-Step Workflow

### Tab 1 — Meteorological Preprocessing
1. Open the plugin dock widget.
2. Under **Met Excel (.xlsx)**, select your hourly weather spreadsheet.
   - Expected columns (case-insensitive): `datetime`, `wd`, `ws`, `temp_c`, `rh`, `cloud`.
3. Enter site coordinates (**Latitude** and **Longitude**).
4. Select an output folder.
5. Click **Generate SFC & PFL**. The module converts calm winds, converts hours to AERMOD's 1-24 convention, computes screening boundary layer parameters, writes `site.sfc` and `site.pfl`, and auto-fills Tab 3 paths.

### Tab 2 — Sources Digitizing
1. Click **Add Point**, **Add Line**, **Add Polygon**, or **Add OpenPit**.
2. A fixed-schema layer in your project CRS is created and edit mode starts immediately.
3. Click on the map canvas to digitize emission sources.
4. Fill in the attribute values in the feature form (e.g. stack height, exit temperature, velocity).

### Tab 3 — DEM & AERMOD Execution
1. Verify `.sfc` and `.pfl` files are populated.
2. *(Optional)* Select a DEM GeoTIFF if elevation processing is desired with `aermap.exe`. (If omitted, the model runs cleanly in `FLAT` terrain mode).
3. Ensure the **EPA Bin Folder** points to your `bin/` directory containing `aermod.exe`.
4. Choose **Pollutant** (`PM10`, `PM2.5`, `SO2`, `NOx`) and **Averaging Period** (`1`, `24`, `ANNUAL`).
5. Set receptor grid spacing and radius.
6. Click **Run AERMOD**.
7. The plugin:
   - Builds a validated 5-pathway `aermod.inp` via `pyaermod`.
   - Executes `aermod.exe` with real-time log monitoring.
   - Checks `aermod.out` for errors.
   - Parses `aermod.plt` into `results.csv` and `contours.geojson`.
   - Loads and renders the dispersion contours with a graduated color ramp directly on the QGIS canvas.

---

## Headless Unit Testing

To run the automated headless test suite:

```bash
pytest tests/test_core.py -v
```

All 7 core test scenarios (schema validation, synthetic 24-hr Excel conversion, 5-pathway deck generation, `.plt` parsing to CSV and GeoJSON contour extraction, and binary fallback) execute headlessly without QGIS.
