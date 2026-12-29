"""AERMOD EIA Helper - 3-Tab QGIS DockWidget.

Tab 1: Met Data conversion (Excel -> .sfc & .pfl)
Tab 2: Source Layer creation & digitizing triggers (POINT, LINE, AREAPOLY, OPENPIT)
Tab 3: DEM configuration, AERMOD execution & contour visualization
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

try:
    from qgis.PyQt.QtCore import Qt, QThread, pyqtSignal
    from qgis.PyQt.QtGui import QColor, QFont
    from qgis.PyQt.QtWidgets import (
        QCheckBox,
        QComboBox,
        QDockWidget,
        QDoubleSpinBox,
        QFileDialog,
        QFormLayout,
        QFrame,
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QMessageBox,
        QPushButton,
        QScrollArea,
        QSpinBox,
        QTabWidget,
        QTextEdit,
        QVBoxLayout,
        QWidget,
    )
    from qgis.core import (
        QgsClassificationQuantile,
        QgsGraduatedSymbolRenderer,
        QgsProject,
        QgsRendererRange,
        QgsStyle,
        QgsSymbol,
        QgsVectorLayer,
    )
    from qgis.gui import QgsFileWidget
    HAS_GUI = True
except ImportError:
    try:
        from PyQt5.QtCore import Qt, QThread, pyqtSignal
        from PyQt5.QtGui import QColor, QFont
        from PyQt5.QtWidgets import (
            QCheckBox,
            QComboBox,
            QDockWidget,
            QDoubleSpinBox,
            QFileDialog,
            QFormLayout,
            QFrame,
            QGroupBox,
            QHBoxLayout,
            QLabel,
            QMessageBox,
            QPushButton,
            QScrollArea,
            QSpinBox,
            QTabWidget,
            QTextEdit,
            QVBoxLayout,
            QWidget,
        )
        HAS_GUI = False
    except ImportError:
        HAS_GUI = False
        class QDockWidget:  # type: ignore
            def __init__(self, *args, **kwargs):
                pass
        class QThread:  # type: ignore
            def __init__(self, *args, **kwargs): pass
            def start(self): pass
        def pyqtSignal(*args, **kwargs):  # type: ignore
            class _DummySignal:
                def connect(self, *a, **k): pass
                def emit(self, *a, **k): pass
            return _DummySignal()

from .core.met_converter import excel_to_sfc_pfl
from .core.aermod_runner import run_aermod_pipeline
from .source_layers import create_or_activate_source_layer, export_qgis_layers_to_dict


class AermodExecutionThread(QThread):
    """Background worker thread running AERMOD via pyaermod.runner.AERMODRunner."""
    finished_signal = pyqtSignal(dict)
    error_signal = pyqtSignal(str)

    def __init__(self, run_kwargs: Dict[str, Any]):
        super().__init__()
        import threading
        self.run_kwargs = dict(run_kwargs)
        self.cancel_event = threading.Event()
        self._active_run: Optional[Any] = None
        self.run_kwargs["cancel_event"] = self.cancel_event
        self.run_kwargs["on_run_started"] = self._set_active_run

    def _set_active_run(self, run_handle: Any):
        self._active_run = run_handle
        if self.cancel_event.is_set():
            run_handle.cancel()

    def cancel(self):
        """Signal cancellation and stop the active pyaermod AERMODRun cleanly."""
        self.cancel_event.set()
        run_handle = self._active_run
        if run_handle is not None:
            run_handle.cancel()

    def run(self):
        try:
            from .core.aermod_runner import run_aermod_pipeline
            res = run_aermod_pipeline(**self.run_kwargs)
            self.finished_signal.emit(res)
        except Exception as exc:
            self.error_signal.emit(str(exc))


class AermodDockWidget(QDockWidget):
    """Main dock widget for AERMOD EIA dispersion modeling."""

    def __init__(self, iface: Any, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.iface = iface
        self.setWindowTitle("AERMOD EIA Helper")
        self.setObjectName("AermodDockWidget")
        self._worker: Optional[AermodExecutionThread] = None

        if not HAS_GUI:
            return

        # Main container with tabs
        self.main_widget = QWidget()
        self.main_layout = QVBoxLayout(self.main_widget)
        self.tabs = QTabWidget()
        self.main_layout.addWidget(self.tabs)
        self.setWidget(self.main_widget)

        # Tab 1: Met Data
        self.tab_met = QWidget()
        self._setup_tab_met()
        self.tabs.addTab(self.tab_met, "1. Met Data")

        # Tab 2: Sources
        self.tab_sources = QWidget()
        self._setup_tab_sources()
        self.tabs.addTab(self.tab_sources, "2. Sources")

        # Tab 3: DEM & Run
        self.tab_run = QWidget()
        self._setup_tab_run()
        self.tabs.addTab(self.tab_run, "3. DEM & Run")

    # =========================================================================
    # Tab 1: Meteorological Data Preprocessing
    # =========================================================================
    def _setup_tab_met(self):
        layout = QVBoxLayout(self.tab_met)

        grp_input = QGroupBox("Meteorological Excel Input")
        form_layout = QFormLayout(grp_input)

        self.fw_excel = QgsFileWidget()
        self.fw_excel.setStorageMode(QgsFileWidget.GetFile)
        self.fw_excel.setFilter("Excel Files (*.xlsx *.xls);;All Files (*.*)")
        form_layout.addRow("Met Excel (.xlsx):", self.fw_excel)

        self.spin_lat = QDoubleSpinBox()
        self.spin_lat.setRange(-90.0, 90.0)
        self.spin_lat.setDecimals(4)
        self.spin_lat.setValue(34.0500)
        form_layout.addRow("Latitude (°N):", self.spin_lat)

        self.spin_lon = QDoubleSpinBox()
        self.spin_lon.setRange(-180.0, 180.0)
        self.spin_lon.setDecimals(4)
        self.spin_lon.setValue(-118.2500)
        form_layout.addRow("Longitude (°E):", self.spin_lon)

        self.combo_cloud_unit = QComboBox()
        self.combo_cloud_unit.addItems(["Auto-detect", "Tenths (0-10)", "Oktas (0-8)", "Percent (0-100%)"])
        self.combo_cloud_unit.setToolTip("Select the unit system for cloud cover. Auto-detect parses column header names.")
        form_layout.addRow("Cloud Cover Units:", self.combo_cloud_unit)

        self.combo_hour_conv = QComboBox()
        self.combo_hour_conv.addItems(["End of Hour (01:00 = Hour 1, standard)", "Start of Hour (00:00 = Hour 1)"])
        self.combo_hour_conv.setToolTip("Timestamp convention: standard meteorological monitoring stamps ending hour (01:00 represents 00:00-01:00).")
        form_layout.addRow("Hour Convention:", self.combo_hour_conv)

        self.fw_met_out = QgsFileWidget()
        self.fw_met_out.setStorageMode(QgsFileWidget.GetDirectory)
        default_met_out = str(Path.home() / "aermod_projects" / "met")
        self.fw_met_out.setFilePath(default_met_out)
        form_layout.addRow("Output Folder:", self.fw_met_out)

        layout.addWidget(grp_input)

        lbl_disclaimer = QLabel(
            "<span style='color: #b25900; font-size: 11px;'>"
            "<b>Note:</b> Built-in met converter generates screening estimates (fixed sensible heat flux, "
            "neutral boundary layer guesses). For regulatory compliance and official EC submissions, "
            "use official US EPA AERMET preprocessor output.</span>"
        )
        lbl_disclaimer.setWordWrap(True)
        layout.addWidget(lbl_disclaimer)

        h_btn_layout = QHBoxLayout()
        self.btn_validate_met = QPushButton("Audit / Validate Excel")
        self.btn_validate_met.setStyleSheet("padding: 6px;")
        self.btn_validate_met.setToolTip("Inspect Excel for missing values, sentinels (-999), and physical bounds before running.")
        self.btn_validate_met.clicked.connect(self._on_validate_met_clicked)
        h_btn_layout.addWidget(self.btn_validate_met)

        self.btn_gen_met = QPushButton("Generate SFC & PFL")
        self.btn_gen_met.setStyleSheet("font-weight: bold; padding: 6px; background-color: #2e7d32; color: white;")
        self.btn_gen_met.clicked.connect(self._on_generate_met_clicked)
        h_btn_layout.addWidget(self.btn_gen_met)

        layout.addLayout(h_btn_layout)

        self.txt_met_log = QTextEdit()
        self.txt_met_log.setReadOnly(True)
        self.txt_met_log.setFontFamily("Consolas")
        self.txt_met_log.setPlaceholderText("Meteorological QA/QC audit logs and error pointers will appear here...")
        layout.addWidget(self.txt_met_log)

    def _get_selected_cloud_unit(self) -> str:
        idx = self.combo_cloud_unit.currentIndex()
        mapping = {0: "auto", 1: "tenths", 2: "oktas", 3: "percent"}
        return mapping.get(idx, "auto")

    def _get_selected_hour_convention(self) -> str:
        idx = self.combo_hour_conv.currentIndex()
        return "start_of_hour" if idx == 1 else "end_of_hour"

    def _on_validate_met_clicked(self):
        """Run standalone QA/QC audit on meteorological Excel file and display findings."""
        from .core.met_converter import validate_met_excel
        xlsx_path = self.fw_excel.filePath().strip()
        if not xlsx_path or not os.path.isfile(xlsx_path):
            QMessageBox.warning(self, "Invalid Input", "Please select a valid meteorological Excel file (.xlsx).")
            return

        c_unit = self._get_selected_cloud_unit()
        h_conv = self._get_selected_hour_convention()
        self.txt_met_log.clear()
        self.txt_met_log.append(f"Running Meteorological QA/QC Audit: {Path(xlsx_path).name} (Cloud Units: {c_unit}, Hour Convention: {h_conv})...\n")
        try:
            report = validate_met_excel(xlsx_path, cloud_unit=c_unit, hour_convention=h_conv)
            self.txt_met_log.append(report.summary_text())

            if not report.is_valid:
                QMessageBox.warning(
                    self,
                    "Met Data Issues Detected",
                    f"Found {len(report.fatal_errors)} fatal error(s) and {len(report.warnings)} warning(s).\n\n"
                    f"Check the log panel below for exact Excel row numbers and recommendations.",
                )
            elif report.warnings:
                QMessageBox.information(
                    self,
                    "Met Data Audit Complete",
                    f"Data is physically valid for AERMOD with {len(report.warnings)} warning(s) or auto-corrections.\n"
                    f"See log panel for details.",
                )
            else:
                QMessageBox.information(
                    self,
                    "Met Data Audit Passed",
                    f"Clean dataset! All {report.total_rows} hourly records passed physical validity checks.",
                )
        except Exception as exc:
            self.txt_met_log.append(f"ERROR: {exc}")
            QMessageBox.critical(self, "Audit Error", str(exc))

    def _on_generate_met_clicked(self):
        from .core.met_converter import MetValidationError
        xlsx_path = self.fw_excel.filePath().strip()
        out_folder = self.fw_met_out.filePath().strip()
        lat = self.spin_lat.value()
        lon = self.spin_lon.value()
        c_unit = self._get_selected_cloud_unit()
        h_conv = self._get_selected_hour_convention()

        if not xlsx_path or not os.path.isfile(xlsx_path):
            QMessageBox.warning(self, "Invalid Input", "Please select a valid meteorological Excel file (.xlsx).")
            return
        if not out_folder:
            QMessageBox.warning(self, "Invalid Folder", "Please choose an output folder for .sfc and .pfl files.")
            return

        self.txt_met_log.clear()
        try:
            self.txt_met_log.append(f"Starting met conversion: {Path(xlsx_path).name} (Cloud Units: {c_unit}, Hour Convention: {h_conv})...")
            result = excel_to_sfc_pfl(
                xlsx_path=xlsx_path,
                out_dir=out_folder,
                lat=lat,
                lon=lon,
                site_name="SITE",
                cloud_unit=c_unit,
                hour_convention=h_conv,
            )
            sfc_file = result[0]
            pfl_file = result[1]
            report = getattr(result, "report", None)

            if report:
                self.txt_met_log.append(report.summary_text() + "\n")

            msg = (
                f"✅ Conversion Complete!\n"
                f"- Surface file (.sfc): {sfc_file}\n"
                f"- Profile file (.pfl): {pfl_file}\n"
                f"Auto-populated paths into Tab 3 (DEM & Run)."
            )
            self.txt_met_log.append(msg)
            # Auto-fill Tab 3 pickers
            self.fw_sfc.setFilePath(str(sfc_file))
            self.fw_pfl.setFilePath(str(pfl_file))
            self.tabs.setCurrentIndex(1)  # Advance to Sources tab

        except MetValidationError as mve:
            self.txt_met_log.append(mve.report.summary_text())
            QMessageBox.critical(
                self,
                "Meteorological Data Error",
                f"AERMOD conversion halted: Found {len(mve.errors)} fatal error(s) in Excel.\n\n"
                f"The log panel below highlights the EXACT Excel row numbers, invalid values, "
                f"and instructions to resolve them.",
            )
        except Exception as exc:
            self.txt_met_log.append(f"\nERROR: {exc}")
            QMessageBox.critical(self, "Met Conversion Error", str(exc))

    # =========================================================================
    # Tab 2: Emission Sources Layer Management
    # =========================================================================
    def _setup_tab_sources(self):
        layout = QVBoxLayout(self.tab_sources)

        info_lbl = QLabel(
            "<b>Digitize Emission Sources:</b><br>"
            "Click a button below to create or activate a layer with fixed schema "
            "attributes (all emission rates in g/s, heights/distances in meters). "
            "The native QGIS Add Feature tool will activate automatically."
        )
        info_lbl.setWordWrap(True)
        layout.addWidget(info_lbl)

        btn_grid = QVBoxLayout()

        self.btn_add_point = QPushButton("Add Point (Stacks, Vents, Flares)")
        self.btn_add_point.clicked.connect(lambda: self._on_add_source_clicked("POINT"))
        btn_grid.addWidget(self.btn_add_point)

        self.btn_add_line = QPushButton("Add Line (Roadways, Conveyors)")
        self.btn_add_line.clicked.connect(lambda: self._on_add_source_clicked("LINE"))
        btn_grid.addWidget(self.btn_add_line)

        self.btn_add_poly = QPushButton("Add Polygon (Area / Storage Piles)")
        self.btn_add_poly.clicked.connect(lambda: self._on_add_source_clicked("AREAPOLY"))
        btn_grid.addWidget(self.btn_add_poly)

        self.btn_add_pit = QPushButton("Add OpenPit (Surface Mines, Quarries)")
        self.btn_add_pit.clicked.connect(lambda: self._on_add_source_clicked("OPENPIT"))
        btn_grid.addWidget(self.btn_add_pit)

        layout.addLayout(btn_grid)

        # Excel Import/Export for Sources (AERMOD View style)
        grp_excel = QGroupBox("Excel Source Bulk Editing (AERMOD View Style)")
        excel_layout = QHBoxLayout(grp_excel)
        self.btn_export_sources = QPushButton("Export Sources to Excel (.xlsx)")
        self.btn_export_sources.setToolTip("Export all source layers to an Excel template for bulk editing.")
        self.btn_export_sources.clicked.connect(self._on_export_sources_clicked)
        excel_layout.addWidget(self.btn_export_sources)

        self.btn_import_sources = QPushButton("Import Sources from Excel (.xlsx)")
        self.btn_import_sources.setToolTip("Bulk update QGIS source layers from an edited Excel file.")
        self.btn_import_sources.clicked.connect(self._on_import_sources_clicked)
        excel_layout.addWidget(self.btn_import_sources)
        layout.addWidget(grp_excel)

        # Status text showing active sources
        self.lbl_src_status = QLabel("Ready to digitize sources or import from Excel.")
        self.lbl_src_status.setWordWrap(True)
        self.lbl_src_status.setStyleSheet("color: #444; font-style: italic;")
        layout.addWidget(self.lbl_src_status)

        layout.addStretch()

    def _on_add_source_clicked(self, source_type: str):
        try:
            layer = create_or_activate_source_layer(source_type, iface=self.iface)
            if layer:
                count = layer.featureCount()
                self.lbl_src_status.setText(
                    f"Active Layer: <b>{layer.name()}</b> | Feature Count: <b>{count}</b><br>"
                    f"Edit mode enabled. Digitize features on the map canvas and set attributes."
                )
        except Exception as exc:
            QMessageBox.critical(self, "Layer Error", f"Failed to activate source layer: {exc}")

    def _on_export_sources_clicked(self):
        """Export all source layers to an Excel file with POINT, LINE, AREAPOLY, OPENPIT sheets."""
        from .core.source_excel import export_sources_to_excel
        file_path, _ = QFileDialog.getSaveFileName(
            self, "Export Sources Template / Data", "aermod_sources.xlsx", "Excel Files (*.xlsx)"
        )
        if not file_path:
            return
        try:
            sources_dict = export_qgis_layers_to_dict()
            exported = export_sources_to_excel(sources_dict, file_path)
            QMessageBox.information(
                self,
                "Export Complete",
                f"Exported emission sources to:\n{exported}\n\n"
                f"You can bulk-edit emission rates, source groups, and coordinates in Excel, "
                f"then re-import them directly into QGIS.",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Export Error", f"Failed to export sources to Excel: {exc}")

    def _on_import_sources_clicked(self):
        """Import bulk-edited emission sources from Excel into QGIS layers."""
        from .core.source_excel import import_sources_from_excel
        from .source_layers import import_sources_to_qgis_layers
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Import Sources from Excel", "", "Excel Files (*.xlsx)"
        )
        if not file_path:
            return
        try:
            sources_dict = import_sources_from_excel(file_path, strict=True)

            reply = QMessageBox.question(
                self,
                "Replace Existing Features?",
                "Do you want to overwrite / replace existing source features in the QGIS layers?\n\n"
                "• Click 'Yes' to overwrite existing sources (all layers will be updated inside an edit session).\n"
                "• Click 'No' to append newly imported features alongside existing ones.",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.No,
            )
            if reply == QMessageBox.Cancel:
                return

            clear_existing = (reply == QMessageBox.Yes)
            counts = import_sources_to_qgis_layers(sources_dict, iface=self.iface, clear_existing=clear_existing)
            total_loaded = sum(counts.values())
            summary = ", ".join(f"{k}: {v}" for k, v in counts.items()) or "0 features"
            self.lbl_src_status.setText(f"Imported {total_loaded} source features from Excel ({summary}).")

            warn_msg = ""
            if getattr(sources_dict, "warnings", []):
                warn_msg = "\n\nWarnings:\n" + "\n".join(f"• {w}" for w in sources_dict.warnings[:5])

            QMessageBox.information(
                self,
                "Import Complete",
                f"Successfully imported {total_loaded} source feature(s) from Excel:\n{summary}{warn_msg}\n\n"
                "Note: Layer edit sessions remain active. Remember to save your layer edits in QGIS "
                "(or use Edit > Undo / Ctrl+Z if you wish to revert).",
            )
        except Exception as exc:
            QMessageBox.critical(self, "Import Error", f"Failed to import sources from Excel: {exc}")

    # =========================================================================
    # Tab 3: DEM & AERMOD Execution (Pre-run checks, Multi-Chem & Source Groups)
    # =========================================================================
    def _setup_tab_run(self):
        layout = QVBoxLayout(self.tab_run)

        grp_files = QGroupBox("Meteorology & Terrain Files")
        form_files = QFormLayout(grp_files)

        self.fw_sfc = QgsFileWidget()
        self.fw_sfc.setStorageMode(QgsFileWidget.GetFile)
        self.fw_sfc.setFilter("AERMOD Surface Files (*.sfc);;All Files (*.*)")
        form_files.addRow("Surface Met (.sfc):", self.fw_sfc)

        self.fw_pfl = QgsFileWidget()
        self.fw_pfl.setStorageMode(QgsFileWidget.GetFile)
        self.fw_pfl.setFilter("AERMOD Profile Files (*.pfl);;All Files (*.*)")
        form_files.addRow("Profile Met (.pfl):", self.fw_pfl)

        self.fw_dem = QgsFileWidget()
        self.fw_dem.setStorageMode(QgsFileWidget.GetFile)
        self.fw_dem.setFilter("DEM GeoTIFF (*.tif *.tiff *.dem);;All Files (*.*)")
        form_files.addRow("Optional DEM GeoTIFF:", self.fw_dem)

        self.fw_bin = QgsFileWidget()
        self.fw_bin.setStorageMode(QgsFileWidget.GetDirectory)
        default_bin = str(Path(__file__).parent / "bin")
        self.fw_bin.setFilePath(default_bin)
        form_files.addRow("EPA Bin Folder (bin/):", self.fw_bin)

        self.fw_run_out = QgsFileWidget()
        self.fw_run_out.setStorageMode(QgsFileWidget.GetDirectory)
        default_run_out = str(Path.home() / "aermod_projects" / "run")
        self.fw_run_out.setFilePath(default_run_out)
        form_files.addRow("Run Working Folder:", self.fw_run_out)

        layout.addWidget(grp_files)

        grp_params = QGroupBox("Model Simulation Parameters")
        form_params = QFormLayout(grp_params)

        # Multi-pollutant (Multi-Chem) Selection Checkboxes
        pol_container = QWidget()
        pol_layout = QHBoxLayout(pol_container)
        pol_layout.setContentsMargins(0, 0, 0, 0)
        self.chk_pm10 = QCheckBox("PM10")
        self.chk_pm10.setChecked(True)
        self.chk_pm25 = QCheckBox("PM2.5")
        self.chk_pm25.setChecked(True)
        self.chk_so2 = QCheckBox("SO2")
        self.chk_nox = QCheckBox("NOx")
        pol_layout.addWidget(self.chk_pm10)
        pol_layout.addWidget(self.chk_pm25)
        pol_layout.addWidget(self.chk_so2)
        pol_layout.addWidget(self.chk_nox)
        form_params.addRow("Pollutant(s) to Model:", pol_container)

        self.cmb_avg_time = QComboBox()
        self.cmb_avg_time.addItems(["24", "1", "ANNUAL"])
        form_params.addRow("Averaging Period (hrs):", self.cmb_avg_time)

        self.spin_grid_spacing = QSpinBox()
        self.spin_grid_spacing.setRange(10, 5000)
        self.spin_grid_spacing.setSingleStep(50)
        self.spin_grid_spacing.setValue(100)
        self.spin_grid_spacing.setSuffix(" m")
        form_params.addRow("Receptor Grid Spacing:", self.spin_grid_spacing)

        self.spin_grid_radius = QSpinBox()
        self.spin_grid_radius.setRange(200, 50000)
        self.spin_grid_radius.setSingleStep(500)
        self.spin_grid_radius.setValue(1000)
        self.spin_grid_radius.setSuffix(" m")
        form_params.addRow("Receptor Grid Radius:", self.spin_grid_radius)

        self.cmb_terrain_mode = QComboBox()
        self.cmb_terrain_mode.addItems(["ELEVATED", "FLAT"])
        self.cmb_terrain_mode.setToolTip(
            "ELEVATED runs AERMAP using your DEM GeoTIFF (prepared as uncompressed striped copy via QGIS GDAL). "
            "Select FLAT only when flat terrain is intended."
        )
        form_params.addRow("Terrain Mode:", self.cmb_terrain_mode)

        layout.addWidget(grp_params)

        btn_run_box = QHBoxLayout()
        self.btn_pre_check = QPushButton("Pre-Run Check")
        self.btn_pre_check.setToolTip("Verify stack heights, emission rates, and met data before running.")
        self.btn_pre_check.clicked.connect(self._on_pre_run_check_clicked)
        btn_run_box.addWidget(self.btn_pre_check)

        self.btn_run = QPushButton("Run AERMOD")
        self.btn_run.setStyleSheet("font-weight: bold; background-color: #2b78e4; color: white; padding: 8px;")
        self.btn_run.clicked.connect(self._on_run_aermod_clicked)
        self.btn_run_aermod = self.btn_run  # Alias for compatibility
        btn_run_box.addWidget(self.btn_run)

        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setStyleSheet("padding: 8px;")
        self.btn_cancel.setToolTip("Cancel running AERMOD simulation")
        self.btn_cancel.clicked.connect(self._on_cancel_clicked)
        btn_run_box.addWidget(self.btn_cancel)
        layout.addLayout(btn_run_box)

        self.txt_run_log = QTextEdit()
        self.txt_run_log.setReadOnly(True)
        self.txt_run_log.setFontFamily("Consolas")
        self.txt_run_log.setPlaceholderText("Execution log, QA/QC messages, and results summary...")
        layout.addWidget(self.txt_run_log)

    def _get_selected_pollutants(self) -> List[str]:
        pols = []
        if self.chk_pm10.isChecked():
            pols.append("PM10")
        if self.chk_pm25.isChecked():
            pols.append("PM2.5")
        if self.chk_so2.isChecked():
            pols.append("SO2")
        if self.chk_nox.isChecked():
            pols.append("NOx")
        return pols

    def _on_pre_run_check_clicked(self):
        """Execute pre-run validator to check parameters before calling binary."""
        from .core.aermod_runner import validate_aermod_pre_run
        sfc_path = self.fw_sfc.filePath().strip()
        pfl_path = self.fw_pfl.filePath().strip()
        avg_time = self.cmb_avg_time.currentText()
        selected_pols = self._get_selected_pollutants() or ["PM10"]

        self.txt_run_log.clear()
        self.txt_run_log.append("=== Running AERMOD Pre-Run Validation ===\n")

        try:
            sources_dict = export_qgis_layers_to_dict()
        except Exception:
            sources_dict = {}

        all_valid = True
        errors: List[str] = []
        warnings: List[str] = []

        # Validate across ALL selected pollutants
        for pol in selected_pols:
            is_v, errs, warns = validate_aermod_pre_run(
                sources_data=sources_dict,
                sfc_path=sfc_path if os.path.isfile(sfc_path) else None,
                pfl_path=pfl_path if os.path.isfile(pfl_path) else None,
                pollutant=pol,
                avg_time=avg_time,
            )
            if not is_v:
                all_valid = False
            for e in errs:
                prefix = f"[{pol}] " if len(selected_pols) > 1 else ""
                msg = f"{prefix}{e}"
                if msg not in errors:
                    errors.append(msg)
            for w in warns:
                prefix = f"[{pol}] " if len(selected_pols) > 1 else ""
                msg = f"{prefix}{w}"
                if msg not in warnings:
                    warnings.append(msg)

        for w in warnings:
            self.txt_run_log.append(f"[WARNING] {w}")

        if not all_valid:
            self.txt_run_log.append("\n❌ PRE-RUN VALIDATION FAILED:")
            for err in errors:
                self.txt_run_log.append(f"  • {err}")
            QMessageBox.critical(
                self,
                "Pre-Run Validation Issues",
                f"Found {len(errors)} model configuration issue(s) before running.\n\n"
                f"See the log panel for detailed error descriptions and fixes.",
            )
        else:
            self.txt_run_log.append("\n✅ PRE-RUN VALIDATION PASSED! Inputs are valid for AERMOD execution.")
            QMessageBox.information(
                self,
                "Pre-Run Check Passed",
                "All source parameters, stack heights, emission rates, and meteorological inputs passed validation!",
            )

    def _on_run_aermod_clicked(self):
        sfc_path = self.fw_sfc.filePath().strip()
        pfl_path = self.fw_pfl.filePath().strip()
        dem_path = self.fw_dem.filePath().strip() or None
        bin_dir = self.fw_bin.filePath().strip()
        out_dir = self.fw_run_out.filePath().strip()

        selected_pollutants = self._get_selected_pollutants()
        if not selected_pollutants:
            QMessageBox.warning(self, "No Pollutant Selected", "Please check at least one pollutant to model.")
            return

        avg_time = self.cmb_avg_time.currentText()
        grid_spacing = self.spin_grid_spacing.value()
        grid_radius = self.spin_grid_radius.value()

        if not sfc_path or not os.path.isfile(sfc_path):
            QMessageBox.warning(self, "Missing Met", "Please select a valid .sfc surface meteorology file.")
            return
        if not pfl_path or not os.path.isfile(pfl_path):
            QMessageBox.warning(self, "Missing Met", "Please select a valid .pfl profile meteorology file.")
            return
        if not out_dir:
            QMessageBox.warning(self, "Missing Directory", "Please select a run working directory.")
            return

        self.txt_run_log.clear()
        self.txt_run_log.append("=== Starting AERMOD Simulation Pipeline ===")
        self.txt_run_log.append(f"Selected Pollutant(s): {', '.join(selected_pollutants)}")
        self.txt_run_log.append(f"Averaging Period: {avg_time}h | Grid: {grid_spacing}m spacing, {grid_radius}m radius\n")

        # 1. Export digitized QGIS source layers
        try:
            sources_dict = export_qgis_layers_to_dict()
            total_srcs = (
                len(sources_dict.get("POINT", []))
                + len(sources_dict.get("LINE", []))
                + len(sources_dict.get("AREAPOLY", []))
                + len(sources_dict.get("OPENPIT", []))
            )
            self.txt_run_log.append(f"Exported {total_srcs} source feature(s) from active project layers.")
        except Exception as exc:
            self.txt_run_log.append(f"Failed to export source layers: {exc}")
            sources_dict = {}

        # Confirm modeled rectangle for any non-rectangular OPENPIT
        from .core.terrain_prep import check_non_rectangular_openpits
        non_rect_pits = check_non_rectangular_openpits(sources_dict)
        if non_rect_pits:
            details = "\n".join(
                f"  - {p['source_id']}: SW=({p['modeled_x_sw']:.1f}, {p['modeled_y_sw']:.1f}), "
                f"{p['modeled_x_dimension']:.1f} x {p['modeled_y_dimension']:.1f} m"
                for p in non_rect_pits
            )
            reply = QMessageBox.question(
                self,
                "Confirm OPENPIT Rectangle(s)",
                "AERMOD models OPENPIT sources as axis-aligned rectangles.\n"
                "The following non-rectangular pit(s) will be modeled as:\n\n"
                f"{details}\n\nProceed with these rectangles?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                self.txt_run_log.append("Run cancelled: OPENPIT bounding rectangle(s) not confirmed.")
                return

        # 2. Invoke core runner in background worker thread to prevent freezing QGIS
        terrain_mode = self.cmb_terrain_mode.currentText().strip().upper()
        run_kwargs = {
            "sources_geojson_dict": sources_dict,
            "sfc_path": sfc_path,
            "pfl_path": pfl_path,
            "dem_path": dem_path,
            "output_dir": out_dir,
            "bin_dir": bin_dir,
            "pollutant": selected_pollutants,
            "avg_time": avg_time,
            "grid_spacing": grid_spacing,
            "grid_radius": grid_radius,
            "terrain_type": terrain_mode,
            "regulatory_default": True,
            "confirm_openpit_rectangles": True,
            "timeout_seconds": 3600,
        }
        self._last_run_kwargs = dict(run_kwargs)
        self._last_selected_pollutants = list(selected_pollutants)
        self._last_avg_time = avg_time

        self._launch_worker(run_kwargs, selected_pollutants, avg_time)

    def _launch_worker(self, run_kwargs: Dict[str, Any], selected_pollutants: List[str], avg_time: str):
        terrain_mode = run_kwargs.get("terrain_type", "ELEVATED")
        self.btn_run.setEnabled(False)
        self.btn_run.setText("Running AERMOD...")
        self.btn_cancel.setEnabled(True)
        self.txt_run_log.append(f"Terrain Mode: {terrain_mode} | DFAULT: enabled")
        self.txt_run_log.append("Executing pipeline in background worker...\n")

        if HAS_GUI and hasattr(QThread, "start"):
            self._worker = AermodExecutionThread(run_kwargs)
            self._worker.finished_signal.connect(
                lambda res: self._handle_pipeline_result(res, selected_pollutants, avg_time)
            )
            self._worker.error_signal.connect(self._handle_pipeline_error)
            self._worker.start()
        else:
            try:
                res = run_aermod_pipeline(**run_kwargs)
                self._handle_pipeline_result(res, selected_pollutants, avg_time)
            except Exception as exc:
                self._handle_pipeline_error(str(exc))

    def _on_cancel_clicked(self):
        if self._worker:
            self.txt_run_log.append("\nCanceling AERMOD run via pyaermod AERMODRun.cancel()...")
            try:
                self._worker.cancel()
            except Exception:
                pass
            self.btn_run.setEnabled(True)
            self.btn_run.setText("Run AERMOD")
            self.btn_cancel.setEnabled(False)
            self.txt_run_log.append("Cancel requested; waiting for process exit.")

    def closeEvent(self, event):
        if self._worker:
            try:
                self._worker.cancel()
            except Exception:
                pass
        super().closeEvent(event)

    def _handle_pipeline_error(self, err_msg: str):
        self.btn_run.setEnabled(True)
        self.btn_run.setText("Run AERMOD")
        self.btn_cancel.setEnabled(False)
        self.txt_run_log.append(f"\nExecution Error: {err_msg}")
        QMessageBox.critical(self, "Pipeline Error", f"AERMOD pipeline failed:\n{err_msg}")

    def _log_run_metadata(self, res: Dict[str, Any], indent: str = ""):
        if res.get("run_dir"):
            self.txt_run_log.append(f"{indent}Run folder: {res['run_dir']}")
        self.txt_run_log.append(
            f"{indent}Terrain: {res.get('terrain_type', 'UNKNOWN')} | "
            f"DFAULT: {res.get('regulatory_default', True)}"
        )
        non_def = res.get("non_default_options") or []
        if non_def:
            self.txt_run_log.append(f"{indent}Non-default options: {', '.join(non_def)}")
        dem_info = res.get("dem_info")
        if dem_info:
            self.txt_run_log.append(
                f"{indent}DEM: extent={dem_info.get('extent')}, res={dem_info.get('resolution')}, "
                f"datum={dem_info.get('datum')}, vertical_unit={dem_info.get('vertical_unit')}, "
                f"voids={dem_info.get('void_count')}"
            )
        aermap_sum = res.get("aermap_result")
        if aermap_sum:
            self.txt_run_log.append(
                f"{indent}AERMAP verdict: success={aermap_sum.get('success')}, "
                f"banner={aermap_sum.get('finished_successfully')}, "
                f"fatal={aermap_sum.get('fatal_count')}, warn={aermap_sum.get('warning_count')}"
            )
        summary = res.get("aermod_result")
        if summary:
            self.txt_run_log.append(
                f"{indent}AERMOD verdict: success={summary.get('success')}, "
                f"banner={summary.get('finished_successfully')}, "
                f"fatal={summary.get('fatal_count')}, "
                f"warn={summary.get('warning_count')}, "
                f"info={summary.get('informational_count')}"
            )

    def _prompt_base_elev_conflicts(self, conflicts: List[Dict[str, Any]]) -> bool:
        lines = "\n".join(
            f"  - {c['source_id']}: typed={c['user_base_elev']:.2f} m, "
            f"AERMAP={c['aermap_base_elev']:.2f} m (diff={c['diff_m']:+.2f} m)"
            for c in conflicts
        )
        reply = QMessageBox.question(
            self,
            "Base Elevation Conflict (User vs AERMAP)",
            "Some sources have user-typed base_elev values that differ from AERMAP:\n\n"
            f"{lines}\n\nClick YES to use AERMAP elevations, or NO to keep your typed base_elev values.",
            QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Cancel or not hasattr(self, "_last_run_kwargs"):
            return False
        choice = "aermap" if reply == QMessageBox.Yes else "user"
        rerun_kwargs = dict(self._last_run_kwargs)
        rerun_kwargs["base_elev_choices"] = choice
        self.txt_run_log.append(f"\nRe-running with base_elev choice: {choice.upper()}")
        self._launch_worker(rerun_kwargs, self._last_selected_pollutants, self._last_avg_time)
        return True

    def _handle_pipeline_result(self, result: Dict[str, Any], selected_pollutants: List[str], avg_time: str):
        self.btn_run.setEnabled(True)
        self.btn_run.setText("Run AERMOD")
        self.btn_cancel.setEnabled(False)

        # Check if multi-pollutant batch or single
        if "runs" in result:
            batch_conflicts = None
            for pol, p_res in result["runs"].items():
                self.txt_run_log.append(f"\n--- Pollutant: {pol} ---")
                self._log_run_metadata(p_res, indent="  ")
                for warn in p_res.get("warnings", []):
                    self.txt_run_log.append(f"  [WARNING] {warn}")
                if p_res.get("needs_base_elev_choice") and batch_conflicts is None:
                    batch_conflicts = p_res.get("base_elev_conflicts", [])
                if p_res.get("ok"):
                    self.txt_run_log.append("  Status: SUCCESS")
                    for grp, grp_info in p_res.get("group_results", {}).items():
                        cpath = grp_info.get("contours_path")
                        if cpath and os.path.isfile(cpath):
                            self._load_contours_layer(cpath, pol, avg_time, grp)
                else:
                    self.txt_run_log.append("  Status: FAILED")
                    for err in p_res.get("errors", []):
                        self.txt_run_log.append(f"  [ERROR] {err}")

            if batch_conflicts and self._prompt_base_elev_conflicts(batch_conflicts):
                return

            if result.get("ok"):
                QMessageBox.information(
                    self,
                    "Multi-Pollutant Simulation Complete",
                    f"All {len(selected_pollutants)} pollutant runs completed successfully!\n"
                    f"Per-group dispersion contours loaded onto the QGIS canvas.",
                )
            else:
                QMessageBox.warning(
                    self,
                    "Multi-Pollutant Notice",
                    "One or more pollutant runs encountered errors. See the log panel for readable error messages.",
                )

        else:
            self._log_run_metadata(result)
            for warn in result.get("warnings", []):
                self.txt_run_log.append(f"[WARNING] {warn}")

            if result.get("needs_base_elev_choice"):
                if self._prompt_base_elev_conflicts(result.get("base_elev_conflicts", [])):
                    return

            if not result.get("ok"):
                self.txt_run_log.append("\n=== Simulation Incomplete / Errors Occurred ===")
                for err in result.get("errors", []):
                    self.txt_run_log.append(f"[ERROR] {err}")
                QMessageBox.warning(
                    self,
                    "AERMOD Execution Notice",
                    "AERMOD did not complete successfully. See log panel for readable error lines.",
                )
                return

            self.txt_run_log.append("\n=== Simulation Finished Successfully! ===")
            for grp, grp_info in result.get("group_results", {}).items():
                cpath = grp_info.get("contours_path")
                if cpath and os.path.isfile(cpath):
                    self._load_contours_layer(cpath, selected_pollutants[0], avg_time, grp)

            QMessageBox.information(
                self,
                "Simulation Complete",
                f"AERMOD run completed successfully!\n"
                f"Run folder:\n{result.get('run_dir', '')}\n"
                f"Results saved to:\n{result['csv_path']}\n"
                f"Per-group dispersion contours loaded onto QGIS canvas.",
            )

    def _load_contours_layer(self, geojson_path: str, pollutant: str, avg_time: str, group: str = "ALL"):
        """Load and style dispersion contour polygons with a graduated color ramp."""
        layer_title = f"AERMOD {pollutant} [{group}] ({avg_time}h)"
        vlayer = QgsVectorLayer(geojson_path, layer_title, "ogr")
        if not vlayer.isValid():
            self.txt_run_log.append(f"Warning: Could not create QGIS vector layer for '{layer_title}'.")
            return

        try:
            renderer = QgsGraduatedSymbolRenderer()
            renderer.setClassAttribute("value")
            ramp = QgsStyle().defaultStyle().colorRamp("YlOrRd") or QgsStyle().defaultStyle().colorRamp("Viridis")
            if ramp:
                renderer.updateColorRamp(ramp)
                renderer.setClassificationMethod(QgsClassificationQuantile())
                renderer.updateClasses(vlayer, 6)
                vlayer.setRenderer(renderer)
        except Exception:
            pass

        QgsProject.instance().addMapLayer(vlayer)
        self.txt_run_log.append(f"Loaded layer '{layer_title}' onto QGIS canvas.")
