# AERMOD EIA Helper (`aermod_qgis`)

A QGIS plugin that acts as a **thin Python/PyQt interface** over official US EPA executables (**`aermet.exe`**, **`aermap.exe`**, **`aermod.exe`**) driven by **`pyaermod==2.3.0`**.

All atmospheric physics, boundary-layer calculations, terrain/hill-height processing, and dispersion modeling are executed exclusively by the official US EPA binaries. The plugin collects user inputs, validates them, calls `pyaermod` to write runstreams and run the binaries, parses outputs, records provenance (`run_record.json`), and loads contours into QGIS.

> **User & Installation Manual**: See [MANUAL.md](MANUAL.md) for step-by-step setup, the three meteorology routes, AERMAP terrain preparation, provenance records, testing, and current limitations.

---

## Status & Verification Disclaimer

- **Do not claim this plugin is "EPA verified", "regulatory compliant", or "guaranteed"** until the official EPA test-case parity suite ([`tests/test_epa_parity.py`](tests/test_epa_parity.py)) has been executed against official US EPA SCRAM executables and reference archives and the results are saved in this repository.
- Automated headless unit tests (`pytest -v tests/`) pass **68 tests** with **6 skipped** (all 6 skipped tests require `EPA_BIN_DIR` and/or official EPA SCRAM reference test-case bundles).
- **Not yet tested in this repo's CI/dev environment**: real `aermet.exe` / `aermap.exe` runs, real GDAL DEM translation on a live GeoTIFF, real EPA parity benchmarks, real QGIS 3.34+/3.44 GUI interaction with the refactored Tabs 1–3, and Windows 11 execution.

---

## Repository Structure

```text
aermod_qgis/
├── metadata.txt                # QGIS plugin metadata (experimental=True)
├── __init__.py                 # classFactory(iface) entry point
├── plugin.py                   # Toolbar icon, DockWidget toggle, calls stop_active_runs() on unload
├── dockwidget.py               # 3-tab DockWidget (AERMET A/B/C, Sources/Receptors, AERMAP & AERMOD Run)
├── source_layers.py            # Fixed-schema QGIS vector layers & digitizing helpers
├── icon.png                    # Plugin toolbar icon
├── core/                       # Pure Python package (NO qgis.core / PyQt / rasterio imports)
│   ├── __init__.py
│   ├── schema.py               # Fixed schema for POINT, LINE, AREAPOLY, OPENPIT, and RECEPTOR
│   ├── source_excel.py         # Multi-sheet Excel import/export for sources and discrete receptors
│   ├── aermet_workflow.py      # Routes A (existing), B (run AERMET), C (MMIF) + raw Excel QA
│   ├── terrain_prep.py         # UTM/datum check, QGIS GDAL DEM copy, rotated OPENPIT fit, AERMAP wrapper
│   ├── aermod_runner.py        # AERMODProject builder, deposition, AERMODRunner, .PLT -> CSV/GeoJSON
│   ├── process_control.py      # Cancellable pipe-safe subprocess registry (AERMAP / AERMET)
│   └── run_record.py           # run_record.json provenance, SHA-256 hashing, version mismatch warnings
├── bin/
│   └── README.md               # Instructions to place official EPA aermet.exe, aermap.exe, aermod.exe
├── tests/
│   ├── test_core.py            # 71 unit/integration tests (68 pass headless, 3 EPA_BIN_DIR-gated skips)
│   └── test_epa_parity.py      # 3 EPA SCRAM parity tests (strictly gated on EPA_BIN_DIR & test cases)
├── requirements.txt            # Pins pyaermod==2.3.0
├── README.md
└── MANUAL.md
```

---

## Core Architecture Rules

1. **No physics in Python**: No heat flux, friction velocity, Monin-Obukhov length, mixing height, stability, surface roughness, albedo, Bowen ratio, receptor elevation, or hill height is calculated in plugin code.
2. **No silent scientific defaults**: Missing required stack, station, height, threshold, surface-characteristic, or deposition inputs stop with a clear error. `AERMETStage3`'s built-in defaults (`albedo=0.15`, `bowen=1.0`, `roughness=0.1`) are never used silently.
3. **No silent fallbacks**: If `aermet.exe`, `aermap.exe`, or `aermod.exe` is missing or fails, the run stops. `ELEVATED` terrain never falls back silently to `FLAT`; `FLAT` is used only when explicitly selected by the user.
4. **No gap filling or calm alteration**: On-site Excel observations are QA-checked only; missing/sentinel values are written as `-999.00` and calms (`0.0 m/s`) are passed unchanged to AERMET.
5. **No fake AERMET headers**: The legacy synthetic `met_converter.py` (`excel_to_sfc_pfl`) has been deleted.
6. **Fresh subfolder per run**: Every AERMET and AERMOD run writes into a new empty subfolder (`aermet_YYYYMMDD_HHMMSS_<id>` or `run_YYYYMMDD_HHMMSS_<id>`) using short relative filenames and never deletes user files.
7. **Exit-code-0 failures caught**: Success is judged using `pyaermod`'s banner and message-summary checks (`AERMODRunResult` / `AERMETRunResult` / `AERMAPRunner`), never process exit code alone.

---

## What Each Tab Does

### Tab 1 — Meteorology (AERMET Routes A, B, and C)
- **Route A — Existing AERMET files**: Select `.sfc` and `.pfl` produced by AERMET; inspects header, period, complete years, calm %, and missing % (including missing PBL fields `H`, `u*`, `L`) via `pyaermod.aermet` without modifying the files.
- **Route B — Run EPA AERMET (`aermet.exe`)**:
  - Two-stage pipeline via `pyaermod.aermet_runner.run_aermet_pipeline(stage1, None, stage3, ...)` (Stage 1 + EPA Stage 2 `METPREP`; **no** legacy `MERGE` stage).
  - Requires upper-air soundings (`FSL`, `IGRA`, `6201FB`, `6201VB`) with station elevation (m).
  - Accepts an hourly surface file (`ISHD`, `CD144`, `CD144FB`, `SCRAM`, `SAMSON`, `HUSWO`, `GHCN`) with an **integer-only** WBAN/station ID and anemometer height, and/or raw on-site hourly Excel observations (`.xlsx`, paired with a `SURFACE` file for cloud/radiation data).
  - On-site Excel is exported as plain fixed-format ASCII (`OSYR OSMO OSDY OSHR WD01 WS01 TT01` + `OSHEIGHTS`, or `HT01`/`HT02` for separate wind/temp heights) with explicit `RANGE ... -999.` and `THRESHOLD`.
  - **India IST (`UTC+5:30`)**: AERMET `LOCATION` accepts whole-hour integer `tadjust` only (`LST = GMT - tadjust`). For GMT data, the user is forced to choose `-5` or `-6` explicitly (with a 30-minute offset warning); on-site local IST data uses `0`.
  - **Surface characteristics**: No AERSURFACE auto-run for India. Supply either an existing `aersurf_file` or an explicit `SITE_CHAR` table (sector, period, albedo, Bowen ratio, roughness `z0`) plus a required **Source of Values** description.
  - Optional `METHOD STABLEBL ADJ_U*` is **off** unless explicitly checked.
  - Runs in a cancellable background `QThread` and reports AERMET messages, message counts, calm %, missing %, and `run_record.json`.
- **Route C — EPA MMIF files**: Select `.sfc` and `.pfl` generated by EPA MMIF from WRF/MM5/RAMS using `pyaermod.met_ingest.MMIFConfig`, tagged with MMIF provenance warnings.

### Tab 2 — Emission Sources, Discrete Receptors & Excel Round-Trip
- Fixed-schema layers in the project CRS for `POINT`, `LINE`, `AREAPOLY`, `OPENPIT`, and optional `RECEPTOR` (`DISCCART`) with `src_group` (≤ 8 chars) and pollutant-specific rates (`emis_pm10`, `emis_pm25`, `emis_so2`, `emis_nox`).
- Emission normalization in `core/aermod_runner.py`: `POINT` in `g/s`; `LINE`, `AREAPOLY`, and `OPENPIT` divided by area to `g/(s·m²)`. Bent roads split into length-weighted `LINE` segments (default) or, when `road_mode='VOLUME'` with explicit `vol_spacing`, evenly spaced `VolumeSource` elements preserving total `g/s`.
- Rotated `OPENPIT` polygons are fitted to AERMOD's exact minimum-area rotated rectangle (`angle` clockwise from North, normalized to `(-45, 45]`); optional explicit `angle` is supported when providing center/dimensions.
- Multi-sheet Excel export/import (`source_excel.py`) preserving custom vertices, `RECEPTOR` sheet, `road_mode`/`vol_spacing`, and `angle`, detecting coordinate typos with sheet/row pointers, skipping omitted sheets, and importing inside an undoable edit session.

### Tab 3 — Terrain (AERMAP), Deposition, Execution & Provenance
- Builds `AERMODProject` **once** and passes that same object to AERMAP and AERMOD (including Cartesian grid and any `RECEPTOR` discrete `DISCCART` points).
- **`ELEVATED` (default)**: Extracts UTM zone and datum strictly from the project CRS via `pyproj.CRS` (rejects geographic/feet/non-UTM/Southern Hemisphere/unmapped datums; never uses `utm_zone=16`/`NAD83` defaults). Uses QGIS's bundled GDAL (`osgeo.gdal.Translate` or `gdal_translate`, never `rasterio`) to copy the DEM as uncompressed striped GeoTIFF (`COMPRESS=NONE`, `TILED=NO`) into the run subfolder; never modifies the original DEM. Runs `AERMAPProject.from_aermod_project(..., dem_files=["dem_aermap.tif"], buffer=None)` via `AERMAPRunner` (supporting geographic/lat-lon DEM bounds transforms and undeclared void sentinel checks). Reports DEM extent, resolution, datum, vertical unit (metres required), voids, SRTM/DSM & DEM age warnings, and prompts on `base_elev` conflicts vs AERMAP (matching split road segments/volumes back to their parent road ID).
- **`FLAT`**: Allowed only when explicitly selected (automatically disables `DFAULT` so AERMOD does not ignore `FLAT` with `W206`); rejected if a DEM path is also filled in.
- **Deposition (Optional)**: Checkboxes for `DEPOS`, `DDEP`, `WDEP` with `PARTICLE` (`PARTDIAM`, `MASSFRAX`, `PARTDENS`, diameter convention check) or `GAS` (`GASDEPOS` `Da`/`Dw`/`rcl`/`Henry`, automatically enabling non-DFAULT `ALPHA` per AERMOD `E198`). No hidden defaults.
- **Non-rectangular `OPENPIT`**: Exact rotated rectangles pass directly; genuinely non-rectangular polygons prompt to confirm the fitted rotated rectangle (including `angle°` and area difference %).
- **`NOx` handling**: Per user requirement, `NOx` runs as `POLLUTID NO2` with an explicit warning noting the Tier 1 100%-conversion assumption (no `ARM2`/`OLM`/`PVMRM` method configured).
- **Defaults & Cancel**: Runs with EPA `DFAULT` enabled (except when `FLAT` or `ALPHA`/`GASDEPOS` requires disabling it). Executes asynchronously with live subprocess cancellation for AERMAP, AERMET, and AERMOD, keeping Run disabled until exit, and cancels all active processes on panel close or plugin unload.
- **Contours**: Parses `.PLT` via `pyaermod.aermod_outputs.read_plotfile` and exports `results.csv` and `contours.geojson` using Matplotlib 3.8+ `cs.allsegs`.
- **Provenance (`run_record.json`)**: Written on every AERMOD and AERMET Route B run with `plugin_commit`, `pyaermod_version`, EPA binary versions and SHA-256 digests, input file SHA-256 digests, CRS, options (including `deposition_config` and `discrete_receptor_count`), `surface_char_source`, warnings, and errors. Warns if AERMET and AERMOD versions differ.

---

## Windows 11 Requirements & Installation

1. **QGIS with Python 3.11+**: `pyaermod==2.3.0` requires **Python 3.11 or later**. Install **QGIS 3.34 LTR, 3.40, or 3.44+** (do **not** use QGIS 3.28 with Python 3.9).
2. **Install Python dependencies** in **OSGeo4W Shell** (run using QGIS's Python):
   ```cmd
   cd C:\path\to\aermod_qgis
   python-qgis -m pip install -r requirements.txt
   ```
   `requirements.txt` pins `pyaermod==2.3.0`.
3. **Copy or symlink plugin** to your QGIS plugins folder:
   ```cmd
   xcopy /E /I /Y "C:\path\to\aermod_qgis" "%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\aermod_qgis"
   ```
4. **Download official US EPA executables** from [EPA SCRAM](https://www.epa.gov/scram) (`aermod.exe`, `aermet.exe`, `aermap.exe` — plugin does not bundle or download them) and place them in `bin/` or any folder you select in Tab 3. See [bin/README.md](bin/README.md).
5. **Enable** **AERMOD EIA Helper** under **Plugins → Manage and Install Plugins → Installed**.

---

## Running Tests

### Headless Unit Tests (No QGIS or EPA Binaries Needed)
```bash
pytest -v tests/
```
Current result in this environment (without `EPA_BIN_DIR` or EPA reference archives):
- `68 passed, 6 skipped` (`tests/test_core.py` + `tests/test_epa_parity.py`)

### EPA Binary & Reference Parity Tests
Set `EPA_BIN_DIR` to the folder containing official `aermod`, `aermet`, and `aermap` executables, and set `PYAERMOD_EPA_TESTCASES` (or unpack EPA's reference archive into `./test_cases/`):
```bash
EPA_BIN_DIR=/path/to/epa_bin PYAERMOD_EPA_TESTCASES=/path/to/test_cases/aermet26135_aermod26135 pytest -v tests/test_epa_parity.py
```
If `EPA_BIN_DIR` or the test-case set is missing, those tests report **SKIPPED** (never passed).

---

## Known Limitations

- **EPA parity not yet run**: Official EPA AERMOD/AERMET/AERMAP test-case bundles have not yet been executed against this plugin's runner.
- **No QGIS GUI / Windows 11 run yet** for the refactored Phases 1–4 code (Qt dialogs, Tab 1 scroll/table widgets, live GDAL GeoTIFF translation).
- **AERMET `rh` / `cloud` Excel columns**: Validated for QA only; not written into `ONSITE` (cloud cover / sky cover come from the hourly `SURFACE` file unless solar radiation/delta-T is configured).
- **Southern Hemisphere UTM zones**: Currently rejected by `extract_utm_zone_and_datum`.
- **`base_elev` conflict re-run**: Choosing `AERMAP` vs user-typed `base_elev` in the UI re-runs the worker (including AERMAP) in a new subfolder.
- **Contour holes**: Generated `contourf` rings do not currently subtract inner hole polygons.
- **OPENPIT geometry**: Non-rectangular drawn pits are modeled by AERMOD as axis-aligned bounding rectangles (after user confirmation).
- **Tab 1 `bin/` folder**: Route B uses the `bin/` folder selected in Tab 3.
