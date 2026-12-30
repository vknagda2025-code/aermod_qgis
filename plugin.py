"""AERMOD EIA Helper - QGIS Plugin Entry Point.

Manages toolbar action, menu item, and DockWidget lifecycle.
"""

import os
from pathlib import Path
from typing import Any, Optional

try:
    from qgis.PyQt.QtCore import Qt
    from qgis.PyQt.QtGui import QIcon
    from qgis.PyQt.QtWidgets import QAction
    from qgis.core import QgsProject
    HAS_GUI = True
except ImportError:
    try:
        from PyQt5.QtCore import Qt
        from PyQt5.QtGui import QIcon
        from PyQt5.QtWidgets import QAction
        HAS_GUI = False
    except ImportError:
        HAS_GUI = False

from .dockwidget import AermodDockWidget


class AermodQgisPlugin:
    """QGIS Plugin for AERMOD EIA dispersion modeling."""

    def __init__(self, iface: Any):
        self.iface = iface
        self.plugin_dir = Path(__file__).parent.resolve()
        self.dockwidget: Optional[AermodDockWidget] = None
        self.action: Optional[Any] = None
        self.menu_name = "&AERMOD EIA"

    def initGui(self):
        """Create plugin toolbar action, menu entry, and dock widget."""
        if not HAS_GUI:
            return

        icon_path = str(self.plugin_dir / "icon.png")
        icon = QIcon(icon_path) if os.path.isfile(icon_path) else QIcon()

        self.action = QAction(icon, "AERMOD EIA Helper", self.iface.mainWindow())
        self.action.setObjectName("aermodEiaHelperAction")
        self.action.setToolTip("Open AERMOD EIA Helper dispersion modeling panel")
        self.action.triggered.connect(self.toggle_dock)

        # Add to toolbar & menu
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(self.menu_name, self.action)

        # Create dock widget
        self.dockwidget = AermodDockWidget(self.iface, self.iface.mainWindow())
        self.iface.addDockWidget(Qt.RightDockWidgetArea, self.dockwidget)
        self.dockwidget.hide()

    def unload(self):
        """Remove plugin actions and dock widget on plugin unload."""
        from pyaermod.runner import stop_active_runs
        from .core.process_control import cancel_all_processes

        stop_active_runs()
        cancel_all_processes()

        if not HAS_GUI:
            return

        if self.action:
            self.iface.removePluginMenu(self.menu_name, self.action)
            self.iface.removeToolBarIcon(self.action)
            self.action.deleteLater()
            self.action = None

        if self.dockwidget:
            for attr in ("_worker", "_aermet_worker"):
                worker = getattr(self.dockwidget, attr, None)
                if worker:
                    try:
                        worker.cancel()
                    except Exception:
                        pass
            self.iface.removeDockWidget(self.dockwidget)
            self.dockwidget.deleteLater()
            self.dockwidget = None

    def toggle_dock(self):
        """Toggle visibility of the AERMOD dock widget."""
        if not self.dockwidget:
            return
        if self.dockwidget.isVisible():
            self.dockwidget.hide()
        else:
            self.dockwidget.show()
            self.dockwidget.raise_()
