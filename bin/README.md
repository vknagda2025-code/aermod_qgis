# US EPA Regulatory Binaries Directory

This directory is designated for the official US EPA compiled executable binaries:
- `aermod.exe`: US EPA AERMOD Dispersion Model executable (e.g., version 23132, 24142, or later)
- `aermap.exe`: US EPA AERMAP Terrain Preprocessor executable

---

## 1. Where to Obtain the Official Binaries

The official EPA binaries for Windows are freely provided by the US EPA Support Center for Regulatory Atmospheric Modeling (SCRAM):

1. **AERMOD Model Executable**:
   - Official EPA SCRAM Download Page:
     [EPA AERMOD Preferred and Recommended Models](https://www.epa.gov/scram/air-quality-dispersion-modeling-preferred-and-recommended-models#aermod)
   - Download the **AERMOD Executable (Windows)** zip archive.
   - Extract the archive and copy `aermod.exe` into this `bin/` folder.

2. **AERMAP Terrain Preprocessor Executable (Optional for Terrain)**:
   - Official EPA SCRAM Download Page:
     [EPA Related Models - AERMAP](https://www.epa.gov/scram/air-quality-dispersion-modeling-related-model-support-programs#aermap)
   - Download the **AERMAP Executable (Windows)** zip archive.
   - Extract the archive and copy `aermap.exe` into this `bin/` folder.

---

## 2. Directory Layout

Once downloaded, your `bin/` directory should look like this:

```
aermod_qgis/
└── bin/
    ├── README.md
    ├── aermod.exe        # Required for AERMOD dispersion execution
    └── aermap.exe        # Optional for DEM processing
```

---

## 3. Custom Binary Location

If your EPA executables are located in another directory (for example, `C:\EPA\AERMOD\`), you can select that folder directly in **Tab 3 (DEM & Run)** of the AERMOD EIA Helper plugin in QGIS under **EPA Bin Folder (bin/)**.
