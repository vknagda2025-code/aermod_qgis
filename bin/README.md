# US EPA Regulatory Binaries Directory

Place the official US EPA compiled executable binaries in this folder (or select another folder directly in **Tab 3 → EPA Bin Folder**):

- **`aermod.exe`**: US EPA AERMOD Dispersion Model executable (current SCRAM release: `26135`)
- **`aermet.exe`**: US EPA AERMET Meteorological Preprocessor executable (current SCRAM release: `26135`; recommended to match `aermod.exe`)
- **`aermap.exe`**: US EPA AERMAP Terrain Preprocessor executable (required for `ELEVATED` terrain mode)

This plugin does **not** bundle or download EPA binaries, and it never searches `PATH` silently.

## Official Download Pages (EPA SCRAM)

- **AERMOD**: https://www.epa.gov/scram/air-quality-dispersion-modeling-preferred-and-recommended-models
- **AERMET**: https://gaftp.epa.gov/Air/aqmg/SCRAM/models/met/aermet/aermet_userguide.pdf (and AERMET executable download on EPA SCRAM)
- **AERMAP / MMIF / AERSURFACE**: https://www.epa.gov/scram/air-quality-dispersion-modeling-related-model-support-programs

## Expected Layout

```text
aermod_qgis/
└── bin/
    ├── README.md
    ├── aermod.exe    # Required for dispersion runs
    ├── aermet.exe    # Required for Tab 1 Route B (running AERMET)
    └── aermap.exe    # Required for Tab 3 ELEVATED terrain mode
```

Each run records the detected binary version and SHA-256 checksum inside `run_record.json` and emits a warning if the AERMET `.sfc` version differs from the `aermod.exe` version.
