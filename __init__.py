"""AERMOD EIA Helper QGIS Plugin Package.

Standard QGIS classFactory entry point.
"""


def classFactory(iface):
    """Load AermodQgisPlugin class from plugin.py.

    Args:
        iface: A QGIS interface instance.
    """
    from .plugin import AermodQgisPlugin
    return AermodQgisPlugin(iface)
