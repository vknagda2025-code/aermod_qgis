"""AERMOD EIA Helper - 3-Tab QGIS DockWidget.

Tab 1: Meteorology via EPA AERMET (Route A: existing .sfc/.pfl, Route B: run AERMET, Route C: MMIF)
Tab 2: Source Layer creation & digitizing triggers (POINT, LINE, AREAPOLY, OPENPIT)
Tab 3: DEM (AERMAP) configuration, AERMOD execution & contour visualization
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
        QLineEdit,
        QMessageBox,
        QPushButton,
        QScrollArea,
        QSpinBox,
        QStackedWidget,
        QTableWidget,
        QTableWidgetItem,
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
            QLineEdit,
            QMessageBox,
            QPushButton,
            QScrollArea,
            QSpinBox,
            QStackedWidget,
            QTableWidget,
            QTableWidgetItem,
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

from .core.aermet_workflow import (
    inspect_existing_met_files,
    run_aermet_workflow,
    validate_mmif_files,
    validate_onsite_excel,
)
from .core.aermod_runner import run_aermod_pipeline
from .source_layers import create_or_activate_source_layer, export_qgis_layers_to_dict


class AermetExecutionThread(QThread):
    """Background worker thread running EPA AERMET with live cancellation."""
    finished_signal = pyqtSignal(dict)
    error_signal = pyqtSignal(str)

    def __init__(self, aermet_kwargs: Dict[str, Any]):
        super().__init__()
        import threading
        self.aermet_kwargs = dict(aermet_kwargs)
        self.cancel_event = threading.Event()
        self.aermet_kwargs["cancel_event"] = self.cancel_event

    def cancel(self):
        from .core.process_control import cancel_process_group
        self.cancel_event.set()
        cancel_process_group("aermet")

    def run(self):
        try:
            res = run_aermet_workflow(**self.aermet_kwargs)
            self.finished_signal.emit(res)
        except Exception as exc:
            self.error_signal.emit(str(exc))


class AermodExecutionThread(QThread):
    """Background worker thread running AERMAP + AERMOD with live cancellation."""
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
        """Signal cancellation and stop active AERMAP and AERMOD processes cleanly."""
        from .core.process_control import cancel_process_group
        self.cancel_event.set()
        cancel_process_group("aermap")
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
        self._aermet_worker: Optional[AermetExecutionThread] = None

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
    # Tab 1: Meteorological Data (AERMET Routes A, B, C)
    # =========================================================================
    def _setup_tab_met(self):
        outer = QVBoxLayout(self.tab_met)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        scroll.setWidget(inner)
        outer.addWidget(scroll)

        # Route selector
        grp_route = QGroupBox("Meteorology Source (No Python boundary-layer estimates)")
        rf = QFormLayout(grp_route)
        self.combo_met_route = QComboBox()
        self.combo_met_route.addItems([
            "A. Existing AERMET files (.sfc + .pfl)",
            "B. Run EPA AERMET (aermet.exe)",
            "C. EPA MMIF files (.sfc + .pfl from WRF)",
        ])
        rf.addRow("Route:", self.combo_met_route)
        layout.addWidget(grp_route)

        self.met_stack = QStackedWidget()
        self.combo_met_route.currentIndexChanged.connect(self.met_stack.setCurrentIndex)
        layout.addWidget(self.met_stack)

        # --- Route A: Existing AERMET files ---
        page_a = QWidget()
        la = QVBoxLayout(page_a)
        grp_a = QGroupBox("Route A: Existing AERMET Output")
        fa = QFormLayout(grp_a)
        self.fw_aermet_sfc_a = QgsFileWidget()
        self.fw_aermet_sfc_a.setStorageMode(QgsFileWidget.GetFile)
        self.fw_aermet_sfc_a.setFilter("Surface Files (*.sfc *.SFC);;All Files (*.*)")
        fa.addRow("Surface (.sfc):", self.fw_aermet_sfc_a)

        self.fw_aermet_pfl_a = QgsFileWidget()
        self.fw_aermet_pfl_a.setStorageMode(QgsFileWidget.GetFile)
        self.fw_aermet_pfl_a.setFilter("Profile Files (*.pfl *.PFL);;All Files (*.*)")
        fa.addRow("Profile (.pfl):", self.fw_aermet_pfl_a)
        la.addWidget(grp_a)

        self.btn_load_route_a = QPushButton("Validate & Load AERMET Files into Tab 3")
        self.btn_load_route_a.clicked.connect(self._on_load_route_a_clicked)
        la.addWidget(self.btn_load_route_a)
        la.addStretch()
        self.met_stack.addWidget(page_a)

        # --- Route B: Run EPA AERMET ---
        page_b = QWidget()
        lb = QVBoxLayout(page_b)

        grp_ua = QGroupBox("Upper-Air Soundings (Required)")
        fua = QFormLayout(grp_ua)
        self.fw_ua_file = QgsFileWidget()
        self.fw_ua_file.setStorageMode(QgsFileWidget.GetFile)
        fua.addRow("Upper-Air File:", self.fw_ua_file)
        self.combo_ua_fmt = QComboBox()
        self.combo_ua_fmt.addItems(["FSL", "IGRA", "6201FB", "6201VB"])
        fua.addRow("Format:", self.combo_ua_fmt)
        self.txt_ua_id = QLineEdit()
        self.txt_ua_id.setPlaceholderText("e.g. 42867")
        fua.addRow("Station ID:", self.txt_ua_id)
        self.txt_ua_lat = QLineEdit()
        self.txt_ua_lat.setPlaceholderText("deg N (required)")
        fua.addRow("Latitude:", self.txt_ua_lat)
        self.txt_ua_lon = QLineEdit()
        self.txt_ua_lon.setPlaceholderText("deg E (required)")
        fua.addRow("Longitude:", self.txt_ua_lon)
        self.txt_ua_elev = QLineEdit()
        self.txt_ua_elev.setPlaceholderText("meters (required, E05)")
        fua.addRow("Elevation (m):", self.txt_ua_elev)
        self.combo_gmt_offset = QComboBox()
        self.combo_gmt_offset.addItem("-- Choose GMT-to-LST offset (required) --", None)
        self.combo_gmt_offset.addItem("-5 (UTC+5:00; 30 min behind IST UTC+5:30)", -5)
        self.combo_gmt_offset.addItem("-6 (UTC+6:00; 30 min ahead of IST UTC+5:30)", -6)
        for z in range(-12, 13):
            if z not in (-5, -6):
                self.combo_gmt_offset.addItem(f"{z} (LST = GMT - ({z}))", z)
        self.combo_gmt_offset.setToolTip(
            "AERMET LOCATION accepts whole hours only (LST = GMT - adj). "
            "IST is UTC+5:30; choose -5 or -6 explicitly."
        )
        fua.addRow("GMT-to-LST Adj:", self.combo_gmt_offset)
        lb.addWidget(grp_ua)

        grp_sf = QGroupBox("Hourly Surface File (Optional if On-Site Excel given)")
        fsf = QFormLayout(grp_sf)
        self.fw_sf_file = QgsFileWidget()
        self.fw_sf_file.setStorageMode(QgsFileWidget.GetFile)
        fsf.addRow("Surface File:", self.fw_sf_file)
        self.combo_sf_fmt = QComboBox()
        self.combo_sf_fmt.addItems(["ISHD", "CD144", "CD144FB", "SCRAM", "SAMSON", "HUSWO", "GHCN"])
        fsf.addRow("Format:", self.combo_sf_fmt)
        self.txt_sf_id = QLineEdit()
        self.txt_sf_id.setPlaceholderText("Integer WBAN/station ID only")
        fsf.addRow("Station ID (int):", self.txt_sf_id)
        self.txt_sf_lat = QLineEdit()
        fsf.addRow("Latitude:", self.txt_sf_lat)
        self.txt_sf_lon = QLineEdit()
        fsf.addRow("Longitude:", self.txt_sf_lon)
        self.txt_sf_elev = QLineEdit()
        fsf.addRow("Elevation (m):", self.txt_sf_elev)
        self.txt_sf_anem_h = QLineEdit()
        self.txt_sf_anem_h.setPlaceholderText("NWS_HGT WIND (m)")
        fsf.addRow("Anem. Height (m):", self.txt_sf_anem_h)
        self.txt_sf_tadj = QLineEdit()
        self.txt_sf_tadj.setPlaceholderText("Required for SCRAM/GHCN")
        fsf.addRow("Surface tadjust:", self.txt_sf_tadj)
        lb.addWidget(grp_sf)

        grp_os = QGroupBox("On-Site Hourly Excel (Optional; raw observations only)")
        fos = QFormLayout(grp_os)
        self.fw_excel = QgsFileWidget()
        self.fw_excel.setStorageMode(QgsFileWidget.GetFile)
        self.fw_excel.setFilter("Excel Files (*.xlsx *.xls);;All Files (*.*)")
        fos.addRow("On-Site Excel:", self.fw_excel)
        self.txt_os_id = QLineEdit()
        self.txt_os_id.setPlaceholderText("Max 8 chars, e.g. SITE01")
        fos.addRow("On-Site ID:", self.txt_os_id)
        self.txt_os_lat = QLineEdit()
        fos.addRow("Latitude:", self.txt_os_lat)
        self.txt_os_lon = QLineEdit()
        fos.addRow("Longitude:", self.txt_os_lon)
        self.txt_os_elev = QLineEdit()
        fos.addRow("Elevation (m):", self.txt_os_elev)
        self.txt_os_wind_h = QLineEdit()
        self.txt_os_wind_h.setPlaceholderText("m AGL (required)")
        fos.addRow("Wind Height (m):", self.txt_os_wind_h)
        self.txt_os_temp_h = QLineEdit()
        self.txt_os_temp_h.setPlaceholderText("m AGL (required)")
        fos.addRow("Temp Height (m):", self.txt_os_temp_h)
        self.txt_os_thresh = QLineEdit()
        self.txt_os_thresh.setPlaceholderText("m/s (required, THRESHOLD)")
        fos.addRow("Anem. Threshold:", self.txt_os_thresh)
        self.combo_hour_conv = QComboBox()
        self.combo_hour_conv.addItems(["End of Hour (01:00 = Hour 1)", "Start of Hour (00:00 = Hour 1)"])
        fos.addRow("Hour Convention:", self.combo_hour_conv)
        self.combo_cloud_unit = QComboBox()
        self.combo_cloud_unit.addItems(["Tenths (0-10)", "Oktas (0-8)", "Percent (0-100%)"])
        self.combo_cloud_unit.setToolTip("Used for QA validation only if a cloud column exists in Excel.")
        fos.addRow("Cloud Unit (QA):", self.combo_cloud_unit)
        self.btn_validate_met = QPushButton("Audit On-Site Excel (No Filling)")
        self.btn_validate_met.clicked.connect(self._on_validate_met_clicked)
        fos.addRow("", self.btn_validate_met)
        lb.addWidget(grp_os)

        grp_sc = QGroupBox("Surface Characteristics (No AERSURFACE auto-run; no defaults)")
        fsc = QFormLayout(grp_sc)
        self.fw_aersurf = QgsFileWidget()
        self.fw_aersurf.setStorageMode(QgsFileWidget.GetFile)
        self.fw_aersurf.setToolTip("Optional existing AERSURFACE file. Leave blank to use SITE_CHAR table below.")
        fsc.addRow("AERSURF File:", self.fw_aersurf)
        self.combo_sc_freq = QComboBox()
        self.combo_sc_freq.addItems(["ANNUAL", "SEASONAL", "MONTHLY"])
        fsc.addRow("Frequency:", self.combo_sc_freq)
        self.tbl_site_char = QTableWidget(1, 7)
        self.tbl_site_char.setHorizontalHeaderLabels(
            ["Period", "Sector", "Start°", "End°", "Albedo", "Bowen", "z0 (m)"]
        )
        self.tbl_site_char.setMaximumHeight(140)
        fsc.addRow("SITE_CHAR:", self.tbl_site_char)
        h_sc_btns = QHBoxLayout()
        btn_add_sc = QPushButton("+ Row")
        btn_add_sc.clicked.connect(lambda: self.tbl_site_char.insertRow(self.tbl_site_char.rowCount()))
        btn_del_sc = QPushButton("- Row")
        btn_del_sc.clicked.connect(
            lambda: self.tbl_site_char.removeRow(self.tbl_site_char.rowCount() - 1)
            if self.tbl_site_char.rowCount() > 0 else None
        )
        h_sc_btns.addWidget(btn_add_sc)
        h_sc_btns.addWidget(btn_del_sc)
        fsc.addRow("", h_sc_btns)
        self.txt_sc_source = QLineEdit()
        self.txt_sc_source.setPlaceholderText("Required: document source/basis of albedo, Bowen, z0")
        fsc.addRow("Source of Values:", self.txt_sc_source)
        lb.addWidget(grp_sc)

        grp_run_b = QGroupBox("AERMET Execution Settings")
        frb = QFormLayout(grp_run_b)
        self.txt_met_start = QLineEdit()
        self.txt_met_start.setPlaceholderText("YYYY/MM/DD")
        frb.addRow("Start Date:", self.txt_met_start)
        self.txt_met_end = QLineEdit()
        self.txt_met_end.setPlaceholderText("YYYY/MM/DD")
        frb.addRow("End Date:", self.txt_met_end)
        self.chk_adj_ustar = QCheckBox("Enable optional ADJ_U* (METHOD STABLEBL ADJ_U*)")
        self.chk_adj_ustar.setChecked(False)
        frb.addRow("", self.chk_adj_ustar)
        self.fw_met_out = QgsFileWidget()
        self.fw_met_out.setStorageMode(QgsFileWidget.GetDirectory)
        self.fw_met_out.setFilePath(str(Path.home() / "aermod_projects" / "met"))
        frb.addRow("Output Folder:", self.fw_met_out)
        lb.addWidget(grp_run_b)

        h_met_btns = QHBoxLayout()
        self.btn_gen_met = QPushButton("Run EPA AERMET (Stage 1 + METPREP)")
        self.btn_gen_met.setStyleSheet("font-weight: bold; padding: 6px; background-color: #2e7d32; color: white;")
        self.btn_gen_met.clicked.connect(self._on_run_aermet_clicked)
        h_met_btns.addWidget(self.btn_gen_met)
        self.btn_cancel_met = QPushButton("Cancel")
        self.btn_cancel_met.setEnabled(False)
        self.btn_cancel_met.clicked.connect(self._on_cancel_aermet_clicked)
        h_met_btns.addWidget(self.btn_cancel_met)
        lb.addLayout(h_met_btns)
        self.met_stack.addWidget(page_b)

        # --- Route C: EPA MMIF files ---
        page_c = QWidget()
        lc = QVBoxLayout(page_c)
        grp_c = QGroupBox("Route C: EPA MMIF Output (from WRF/MM5/RAMS)")
        fc = QFormLayout(grp_c)
        self.fw_mmif_sfc = QgsFileWidget()
        self.fw_mmif_sfc.setStorageMode(QgsFileWidget.GetFile)
        self.fw_mmif_sfc.setFilter("Surface Files (*.sfc *.SFC);;All Files (*.*)")
        fc.addRow("MMIF Surface (.sfc):", self.fw_mmif_sfc)
        self.fw_mmif_pfl = QgsFileWidget()
        self.fw_mmif_pfl.setStorageMode(QgsFileWidget.GetFile)
        self.fw_mmif_pfl.setFilter("Profile Files (*.pfl *.PFL);;All Files (*.*)")
        fc.addRow("MMIF Profile (.pfl):", self.fw_mmif_pfl)
        self.txt_mmif_sf_id = QLineEdit("MMIF")
        fc.addRow("Surface Station ID:", self.txt_mmif_sf_id)
        self.txt_mmif_ua_id = QLineEdit("MMIF")
        fc.addRow("Upper-Air ID:", self.txt_mmif_ua_id)
        lc.addWidget(grp_c)
        self.btn_load_route_c = QPushButton("Validate & Load MMIF Files into Tab 3")
        self.btn_load_route_c.clicked.connect(self._on_load_route_c_clicked)
        lc.addWidget(self.btn_load_route_c)
        lc.addStretch()
        self.met_stack.addWidget(page_c)

        # Shared log panel
        self.txt_met_log = QTextEdit()
        self.txt_met_log.setReadOnly(True)
        self.txt_met_log.setFontFamily("Consolas")
        self.txt_met_log.setMinimumHeight(140)
        self.txt_met_log.setPlaceholderText("AERMET QA report, messages, missing/calm percentages will appear here...")
        layout.addWidget(self.txt_met_log)

    def _get_selected_cloud_unit(self) -> str:
        mapping = {0: "tenths", 1: "oktas", 2: "percent"}
        return mapping.get(self.combo_cloud_unit.currentIndex(), "tenths")

    def _get_selected_hour_convention(self) -> str:
        return "start_of_hour" if self.combo_hour_conv.currentIndex() == 1 else "end_of_hour"

    @staticmethod
    def _parse_optional_float(widget: Any) -> Optional[float]:
        text = widget.text().strip()
        if not text:
            return None
        return float(text)

    @staticmethod
    def _parse_optional_int(widget: Any) -> Optional[int]:
        text = widget.text().strip()
        if not text:
            return None
        return int(text)

    def _show_met_inspection(self, res: Dict[str, Any]):
        self.txt_met_log.clear()
        self.txt_met_log.append(f"Route: {res.get('route')} | OK: {res.get('ok')}")
        if res.get("period"):
            self.txt_met_log.append(f"Period: {res['period'].get('description')} (complete years={res['period'].get('complete_years')})")
        if res.get("header"):
            h = res["header"]
            self.txt_met_log.append(
                f"Header: VERSION={h.get('version') or 'N/A'}, SF_ID={h.get('sf_id')}, "
                f"UA_ID={h.get('ua_id')}, OS_ID={h.get('os_id')}"
            )
        if res.get("stats"):
            st = res["stats"]
            self.txt_met_log.append(
                f"Calm hours: {st['calm_hours']}/{st['total_hours']} ({st['calm_pct']:.2f}%) | "
                f"Missing/unusable (any): {st.get('missing_any_hours', 0)} ({st.get('missing_any_pct', 0.0):.2f}%)"
            )
            self.txt_met_log.append(
                f"  Breakdown: ws={st.get('missing_ws_pct', 0.0):.2f}%, wd={st.get('missing_wd_pct', 0.0):.2f}%, "
                f"temp={st.get('missing_temp_pct', 0.0):.2f}%, H={st.get('missing_h_pct', 0.0):.2f}%, "
                f"u*={st.get('missing_ustar_pct', 0.0):.2f}%, L={st.get('missing_l_pct', 0.0):.2f}%, "
                f"ccvr={st.get('missing_ccvr_pct', 0.0):.2f}%"
            )
        if res.get("onsite_qa_report"):
            self.txt_met_log.append("\n" + res["onsite_qa_report"])
        if res.get("message_counts"):
            self.txt_met_log.append(f"\nAERMET message counts: {res['message_counts']}")
        for m in res.get("messages", [])[:40]:
            self.txt_met_log.append(f"  [{m.get('severity')}] {m.get('formatted')}")
        for w in res.get("warnings", []):
            self.txt_met_log.append(f"[WARNING] {w}")
        for e in res.get("errors", []):
            self.txt_met_log.append(f"[ERROR] {e}")
        if res.get("run_record_path"):
            self.txt_met_log.append(f"\nRun record: {res['run_record_path']}")

    def _on_load_route_a_clicked(self):
        res = inspect_existing_met_files(
            self.fw_aermet_sfc_a.filePath().strip(),
            self.fw_aermet_pfl_a.filePath().strip(),
            source_type="AERMET",
        )
        self._show_met_inspection(res)
        if res.get("ok"):
            self.fw_sfc.setFilePath(res["sfc_path"])
            self.fw_pfl.setFilePath(res["pfl_path"])
            self.txt_met_log.append("\nLoaded into Tab 3 (DEM & Run).")
        else:
            QMessageBox.critical(self, "Invalid AERMET Files", "\n".join(res.get("errors", [])))

    def _on_load_route_c_clicked(self):
        res = validate_mmif_files(
            self.fw_mmif_sfc.filePath().strip(),
            self.fw_mmif_pfl.filePath().strip(),
            surface_station_id=self.txt_mmif_sf_id.text().strip() or "MMIF",
            upper_air_station_id=self.txt_mmif_ua_id.text().strip() or "MMIF",
        )
        self._show_met_inspection(res)
        if res.get("ok"):
            self.fw_sfc.setFilePath(res["sfc_path"])
            self.fw_pfl.setFilePath(res["pfl_path"])
            self.txt_met_log.append("\nLoaded MMIF files into Tab 3 (DEM & Run).")
        else:
            QMessageBox.critical(self, "Invalid MMIF Files", "\n".join(res.get("errors", [])))

    def _on_validate_met_clicked(self):
        xlsx_path = self.fw_excel.filePath().strip()
        if not xlsx_path or not os.path.isfile(xlsx_path):
            QMessageBox.warning(self, "Invalid Input", "Please select a valid on-site Excel file (.xlsx).")
            return
        self.txt_met_log.clear()
        try:
            _, report = validate_onsite_excel(
                xlsx_path,
                hour_convention=self._get_selected_hour_convention(),
                cloud_unit=self._get_selected_cloud_unit(),
            )
            self.txt_met_log.append(report.summary_text())
        except Exception as exc:
            self.txt_met_log.append(str(exc))
            QMessageBox.warning(self, "On-Site Excel QA Issues", str(exc)[:600])

    def _read_site_char_table(self) -> Tuple[List[Tuple[float, float]], List[Tuple[int, int, float, float, float]]]:
        sectors_map: Dict[int, Tuple[float, float]] = {}
        records: List[Tuple[int, int, float, float, float]] = []
        for r in range(self.tbl_site_char.rowCount()):
            vals = [
                (self.tbl_site_char.item(r, c).text().strip() if self.tbl_site_char.item(r, c) else "")
                for c in range(7)
            ]
            if not any(vals):
                continue
            if not all(vals):
                raise ValueError(f"SITE_CHAR table row {r + 1} has blank cells; all 7 columns are required.")
            p_i = int(vals[0])
            s_i = int(vals[1])
            s_start, s_end = float(vals[2]), float(vals[3])
            alb, bow, z0 = float(vals[4]), float(vals[5]), float(vals[6])
            sectors_map[s_i] = (s_start, s_end)
            records.append((p_i, s_i, alb, bow, z0))
        sectors = [sectors_map[k] for k in sorted(sectors_map)]
        return sectors, records

    def _on_run_aermet_clicked(self):
        try:
            bin_dir = self.fw_bin.filePath().strip() if hasattr(self, "fw_bin") else ""
            aersurf = self.fw_aersurf.filePath().strip() or None
            sectors, sc_records = ([], []) if aersurf else self._read_site_char_table()
            kwargs: Dict[str, Any] = {
                "bin_dir": bin_dir,
                "output_dir": self.fw_met_out.filePath().strip(),
                "start_date": self.txt_met_start.text().strip(),
                "end_date": self.txt_met_end.text().strip(),
                "upper_air_file": self.fw_ua_file.filePath().strip(),
                "upper_air_format": self.combo_ua_fmt.currentText(),
                "upper_air_station_id": self.txt_ua_id.text().strip(),
                "upper_air_lat": self._parse_optional_float(self.txt_ua_lat),
                "upper_air_lon": self._parse_optional_float(self.txt_ua_lon),
                "upper_air_elevation_m": self._parse_optional_float(self.txt_ua_elev),
                "gmt_to_lst_adj": self.combo_gmt_offset.currentData(),
                "surface_file": self.fw_sf_file.filePath().strip() or None,
                "surface_format": self.combo_sf_fmt.currentText(),
                "surface_station_id": self.txt_sf_id.text().strip() or None,
                "surface_lat": self._parse_optional_float(self.txt_sf_lat),
                "surface_lon": self._parse_optional_float(self.txt_sf_lon),
                "surface_elevation_m": self._parse_optional_float(self.txt_sf_elev),
                "surface_anemometer_height_m": self._parse_optional_float(self.txt_sf_anem_h),
                "surface_time_adjustment": self._parse_optional_int(self.txt_sf_tadj),
                "onsite_excel_path": self.fw_excel.filePath().strip() or None,
                "onsite_station_id": self.txt_os_id.text().strip() or None,
                "onsite_lat": self._parse_optional_float(self.txt_os_lat),
                "onsite_lon": self._parse_optional_float(self.txt_os_lon),
                "onsite_elevation_m": self._parse_optional_float(self.txt_os_elev),
                "onsite_wind_height_m": self._parse_optional_float(self.txt_os_wind_h),
                "onsite_temp_height_m": self._parse_optional_float(self.txt_os_temp_h),
                "onsite_threshold_ms": self._parse_optional_float(self.txt_os_thresh),
                "onsite_hour_convention": self._get_selected_hour_convention(),
                "onsite_cloud_unit": self._get_selected_cloud_unit(),
                "site_char_frequency": self.combo_sc_freq.currentText(),
                "site_char_sectors": sectors,
                "site_char_records": sc_records,
                "surface_char_source": self.txt_sc_source.text().strip(),
                "aersurf_file": aersurf,
                "adj_ustar": self.chk_adj_ustar.isChecked(),
            }
        except ValueError as exc:
            QMessageBox.critical(self, "Invalid AERMET Input", str(exc))
            return

        self.btn_gen_met.setEnabled(False)
        self.btn_gen_met.setText("Running AERMET...")
        self.btn_cancel_met.setEnabled(True)
        self.txt_met_log.clear()
        self.txt_met_log.append("Starting EPA AERMET (Stage 1 + METPREP) in background worker...")

        if HAS_GUI and hasattr(QThread, "start"):
            self._aermet_worker = AermetExecutionThread(kwargs)
            self._aermet_worker.finished_signal.connect(self._handle_aermet_result)
            self._aermet_worker.error_signal.connect(
                lambda err: self._handle_aermet_result({"ok": False, "route": "AERMET", "warnings": [], "errors": [err]})
            )
            self._aermet_worker.start()
        else:
            res = run_aermet_workflow(**kwargs)
            self._handle_aermet_result(res)

    def _on_cancel_aermet_clicked(self):
        if self._aermet_worker:
            self.txt_met_log.append("\nCancelling AERMET...")
            self.btn_cancel_met.setEnabled(False)
            self.btn_gen_met.setText("Cancelling...")
            try:
                self._aermet_worker.cancel()
            except Exception:
                pass
            self.txt_met_log.append("Cancel requested; Run stays disabled until AERMET exits.")

    def _handle_aermet_result(self, res: Dict[str, Any]):
        self.btn_gen_met.setEnabled(True)
        self.btn_gen_met.setText("Run EPA AERMET (Stage 1 + METPREP)")
        self.btn_cancel_met.setEnabled(False)
        self._aermet_worker = None
        self._show_met_inspection(res)
        if res.get("ok"):
            self.fw_sfc.setFilePath(res["sfc_path"])
            self.fw_pfl.setFilePath(res["pfl_path"])
            self.txt_met_log.append(f"\nRun folder: {res.get('run_dir')}\nAuto-populated Tab 3 (.sfc / .pfl).")
        else:
            QMessageBox.critical(self, "AERMET Failed", "\n".join(res.get("errors", []))[:800])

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

        self.btn_add_pit = QPushButton("Add OpenPit (Surface Mines, Quarries — rotated polygons supported)")
        self.btn_add_pit.clicked.connect(lambda: self._on_add_source_clicked("OPENPIT"))
        btn_grid.addWidget(self.btn_add_pit)

        self.btn_add_receptor = QPushButton("Add Discrete Receptor Point (DISCCART)")
        self.btn_add_receptor.setToolTip("Digitize discrete receptor locations (e.g. monitoring stations, settlements).")
        self.btn_add_receptor.clicked.connect(lambda: self._on_add_source_clicked("RECEPTOR"))
        btn_grid.addWidget(self.btn_add_receptor)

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

        # Optional Deposition group (no silent scientific defaults)
        grp_dep = QGroupBox("Deposition (Optional — blank values are never defaulted)")
        form_dep = QFormLayout(grp_dep)

        dep_out_row = QWidget()
        dep_out_layout = QHBoxLayout(dep_out_row)
        dep_out_layout.setContentsMargins(0, 0, 0, 0)
        self.chk_depos = QCheckBox("DEPOS")
        self.chk_ddep = QCheckBox("DDEP")
        self.chk_wdep = QCheckBox("WDEP")
        dep_out_layout.addWidget(self.chk_depos)
        dep_out_layout.addWidget(self.chk_ddep)
        dep_out_layout.addWidget(self.chk_wdep)
        form_dep.addRow("Output Flags:", dep_out_row)

        self.cmb_dep_mode = QComboBox()
        self.cmb_dep_mode.addItems(["NONE", "PARTICLE", "GAS"])
        form_dep.addRow("Deposition Mode:", self.cmb_dep_mode)

        self.txt_part_diam = QLineEdit()
        self.txt_part_diam.setPlaceholderText("e.g. 2.5, 10.0 (µm, comma-separated)")
        form_dep.addRow("PARTDIAM (µm):", self.txt_part_diam)

        self.txt_part_frac = QLineEdit()
        self.txt_part_frac.setPlaceholderText("e.g. 0.4, 0.6 (must sum to ~1.0)")
        form_dep.addRow("MASSFRAX:", self.txt_part_frac)

        self.txt_part_dens = QLineEdit()
        self.txt_part_dens.setPlaceholderText("e.g. 1.0, 1.0 (g/cm³)")
        form_dep.addRow("PARTDENS (g/cm³):", self.txt_part_dens)

        self.cmb_diam_conv = QComboBox()
        self.cmb_diam_conv.addItems(["", "stokes", "aerodynamic"])
        self.cmb_diam_conv.setToolTip(
            "AERMOD settles PARTDIAM by Stokes' law using PARTDENS. "
            "Aerodynamic diameters require density 1.0 g/cm³ or conversion to Stokes diameter."
        )
        form_dep.addRow("Diameter Convention:", self.cmb_diam_conv)

        self.txt_gas_da = QLineEdit()
        self.txt_gas_da.setPlaceholderText("Da in cm²/s (GASDEPOS requires ALPHA)")
        form_dep.addRow("GAS Da (cm²/s):", self.txt_gas_da)

        self.txt_gas_dw = QLineEdit()
        self.txt_gas_dw.setPlaceholderText("Dw in cm²/s")
        form_dep.addRow("GAS Dw (cm²/s):", self.txt_gas_dw)

        self.txt_gas_rcl = QLineEdit()
        self.txt_gas_rcl.setPlaceholderText("rcl in s/cm")
        form_dep.addRow("GAS rcl (s/cm):", self.txt_gas_rcl)

        self.txt_gas_henry = QLineEdit()
        self.txt_gas_henry.setPlaceholderText("Henry constant (Pa·m³/mol)")
        form_dep.addRow("GAS Henry:", self.txt_gas_henry)

        layout.addWidget(grp_dep)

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

    def _get_deposition_config(self) -> Optional[Dict[str, Any]]:
        outputs = []
        if hasattr(self, "chk_depos") and self.chk_depos.isChecked():
            outputs.append("DEPOS")
        if hasattr(self, "chk_ddep") and self.chk_ddep.isChecked():
            outputs.append("DDEP")
        if hasattr(self, "chk_wdep") and self.chk_wdep.isChecked():
            outputs.append("WDEP")
        mode = self.cmb_dep_mode.currentText().strip().upper() if hasattr(self, "cmb_dep_mode") else "NONE"
        if mode == "NONE" and not outputs:
            return None
        cfg: Dict[str, Any] = {"mode": mode, "deposition_outputs": outputs}
        if mode == "PARTICLE":
            cfg["diameters"] = self.txt_part_diam.text().strip()
            cfg["mass_fractions"] = self.txt_part_frac.text().strip()
            cfg["densities"] = self.txt_part_dens.text().strip()
            conv = self.cmb_diam_conv.currentText().strip()
            cfg["diameter_convention"] = conv or None
        elif mode == "GAS":
            cfg["diffusivity"] = self.txt_gas_da.text().strip()
            cfg["diffusivity_water"] = self.txt_gas_dw.text().strip()
            cfg["cuticular_resistance"] = self.txt_gas_rcl.text().strip()
            cfg["henry_constant"] = self.txt_gas_henry.text().strip()
        return cfg

    def _on_pre_run_check_clicked(self):
        """Execute pre-run validator to check parameters before calling binary."""
        from .core.aermod_runner import validate_aermod_pre_run
        sfc_path = self.fw_sfc.filePath().strip()
        pfl_path = self.fw_pfl.filePath().strip()
        avg_time = self.cmb_avg_time.currentText()
        selected_pols = self._get_selected_pollutants() or ["PM10"]
        dep_cfg = self._get_deposition_config()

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
                deposition_config=dep_cfg,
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
        dep_cfg = self._get_deposition_config()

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

        # 1. Export digitized QGIS source and receptor layers
        try:
            sources_dict = export_qgis_layers_to_dict()
            total_srcs = (
                len(sources_dict.get("POINT", []))
                + len(sources_dict.get("LINE", []))
                + len(sources_dict.get("AREAPOLY", []))
                + len(sources_dict.get("OPENPIT", []))
            )
            total_recs = len(sources_dict.get("RECEPTOR", []))
            self.txt_run_log.append(
                f"Exported {total_srcs} source feature(s) and {total_recs} discrete receptor(s) from active project layers."
            )
        except Exception as exc:
            self.txt_run_log.append(f"Failed to export source layers: {exc}")
            sources_dict = {}

        # Confirm modeled rotated rectangle for any non-rectangular OPENPIT
        from .core.terrain_prep import check_non_rectangular_openpits
        non_rect_pits = check_non_rectangular_openpits(sources_dict)
        if non_rect_pits:
            details = "\n".join(
                f"  - {p['source_id']}: SW=({p['modeled_x_sw']:.1f}, {p['modeled_y_sw']:.1f}), "
                f"{p['modeled_x_dimension']:.1f} x {p['modeled_y_dimension']:.1f} m, "
                f"angle={p.get('modeled_angle', 0.0):.2f} deg "
                f"(area diff {p.get('area_diff_pct', 0.0):.2f}%)"
                for p in non_rect_pits
            )
            reply = QMessageBox.question(
                self,
                "Confirm OPENPIT Rectangle(s)",
                "AERMOD models OPENPIT sources as rectangles (optionally rotated via angle).\n"
                "The following non-rectangular pit(s) will be modeled as:\n\n"
                f"{details}\n\nProceed with these fitted rectangles?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                self.txt_run_log.append("Run cancelled: OPENPIT fitted rectangle(s) not confirmed.")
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
            "deposition_config": dep_cfg,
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
        dfault_label = "disabled (required for FLAT)" if terrain_mode in ("FLAT", "FLATSRCS") else "enabled"
        self.txt_run_log.append(f"Terrain Mode: {terrain_mode} | DFAULT: {dfault_label}")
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
            self.txt_run_log.append("\nCancelling active AERMAP/AERMOD run...")
            self.btn_cancel.setEnabled(False)
            self.btn_run.setText("Cancelling...")
            try:
                self._worker.cancel()
            except Exception:
                pass
            self.txt_run_log.append("Cancel requested; Run stays disabled until the process exits.")

    def closeEvent(self, event):
        from .core.process_control import cancel_all_processes
        for worker in (self._worker, self._aermet_worker):
            if worker:
                try:
                    worker.cancel()
                except Exception:
                    pass
        cancel_all_processes()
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
        bins = res.get("epa_binaries") or {}
        if bins:
            ver_parts = [
                f"{name}={info.get('version') or ('found' if info.get('found') else 'missing')}"
                for name, info in bins.items()
            ]
            self.txt_run_log.append(f"{indent}EPA binaries: {', '.join(ver_parts)}")
        if res.get("run_record_path"):
            self.txt_run_log.append(f"{indent}Run record: {res['run_record_path']}")

    def _prompt_base_elev_conflicts(self, conflicts: List[Dict[str, Any]]) -> bool:
        lines = "\n".join(
            f"  - {c.get('parent_source_id', c['source_id'])}"
            + (f" (segment {c['source_id']})" if c.get('parent_source_id', c['source_id']) != c['source_id'] else "")
            + f": typed={c['user_base_elev']:.2f} m, "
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
