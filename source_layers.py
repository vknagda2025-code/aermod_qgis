"""QGIS Source Layer Manager for AERMOD.

Manages creation and activation of fixed-schema memory/GeoPackage layers for:
- POINT: Industrial stacks, flares, vents
- LINE: Roadways, conveyors, haul roads
- AREAPOLY: Tailings, storage piles, lagoons
- OPENPIT: Surface mines, quarries, excavations

Exports digitized features to the standardized dictionary format expected by core.aermod_runner.
"""

from typing import Any, Dict, List, Optional

try:
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProject,
        QgsVectorLayer,
        QgsWkbTypes,
    )
    try:
        from qgis.PyQt.QtCore import QVariant
    except ImportError:
        from PyQt5.QtCore import QVariant
    HAS_QGIS = True
except ImportError:
    HAS_QGIS = False

from .core.schema import (
    GEOM_TYPES,
    LAYER_NAMES,
    SCHEMAS,
    get_schema_fields,
    validate_attributes,
)


def _get_qgis_variant_type(py_type: type) -> Any:
    """Map Python type to QVariant type."""
    if not HAS_QGIS:
        return None
    if py_type == int:
        return QVariant.Int
    elif py_type == float:
        return QVariant.Double
    else:
        return QVariant.String


def create_or_activate_source_layer(
    layer_type: str,
    project: Optional[Any] = None,
    iface: Optional[Any] = None,
) -> Optional[Any]:
    """Create or activate a fixed-schema source layer in QGIS.

    Args:
        layer_type: One of 'POINT', 'LINE', 'AREAPOLY', 'OPENPIT'.
        project: QgsProject instance (defaults to QgsProject.instance()).
        iface: QgisInterface instance (optional, used to trigger edit mode and add feature tool).

    Returns:
        The QgsVectorLayer instance, or None if QGIS is not available.
    """
    if not HAS_QGIS:
        raise RuntimeError("QGIS libraries (qgis.core) are not available in this environment.")

    st_upper = layer_type.upper()
    if st_upper not in SCHEMAS:
        raise ValueError(f"Unknown source type '{layer_type}'. Expected: {list(SCHEMAS.keys())}")

    proj = project or QgsProject.instance()
    layer_name = LAYER_NAMES[st_upper]

    # 1. Check if a layer with this name already exists in the project
    existing_layers = proj.mapLayersByName(layer_name)
    if existing_layers:
        target_layer = existing_layers[0]
    else:
        # 2. Create new memory layer with project CRS
        project_crs = proj.crs()
        crs_authid = project_crs.authid() if project_crs.isValid() else "EPSG:32633"
        geom_type = GEOM_TYPES[st_upper]
        uri = f"{geom_type}?crs={crs_authid}"

        target_layer = QgsVectorLayer(uri, layer_name, "memory")
        if not target_layer.isValid():
            raise RuntimeError(f"Failed to create memory layer for {layer_name}")

        # Add fields defined in core.schema
        schema_fields = get_schema_fields(st_upper)
        qgis_fields = []
        for sf in schema_fields:
            vtype = _get_qgis_variant_type(sf.data_type)
            qgis_fields.append(QgsField(sf.name, vtype))

        target_layer.dataProvider().addAttributes(qgis_fields)
        target_layer.updateFields()

        # Add to QGIS Project
        proj.addMapLayer(target_layer)

    # 3. If GUI interface is provided, activate layer and start editing tool
    if iface is not None:
        iface.setActiveLayer(target_layer)
        if not target_layer.isEditable():
            target_layer.startEditing()
        # Trigger native QGIS Add Feature digitizing tool
        add_feat_action = iface.actionAddFeature()
        if add_feat_action:
            add_feat_action.trigger()

    return target_layer


def export_qgis_layers_to_dict(project: Optional[Any] = None) -> Dict[str, Any]:
    """Export all digitized AERMOD source layers in the project to a standardized dictionary.

    Extracts geometries and attributes, transforming coordinates to projected metric UTM
    if needed so AERMOD receives distances in meters.

    Args:
        project: QgsProject instance (defaults to QgsProject.instance()).

    Returns:
        Standardized sources dictionary:
        {
            "crs": str,
            "POINT": [...],
            "LINE": [...],
            "AREAPOLY": [...],
            "OPENPIT": [...]
        }
    """
    if not HAS_QGIS:
        raise RuntimeError("QGIS libraries (qgis.core) are not available in this environment.")

    proj = project or QgsProject.instance()
    project_crs = proj.crs()
    crs_authid = project_crs.authid() if project_crs.isValid() else "EPSG:32633"

    result: Dict[str, Any] = {
        "crs": crs_authid,
        "POINT": [],
        "LINE": [],
        "AREAPOLY": [],
        "OPENPIT": [],
    }

    for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
        layer_name = LAYER_NAMES[stype]
        matching_layers = proj.mapLayersByName(layer_name)
        if not matching_layers:
            continue

        layer = matching_layers[0]
        # Coordinate transform if layer CRS differs from project CRS
        transform = None
        if layer.crs().isValid() and project_crs.isValid() and layer.crs() != project_crs:
            transform = QgsCoordinateTransform(layer.crs(), project_crs, proj)

        for feature in layer.getFeatures():
            geom = feature.geometry()
            if not geom or geom.isEmpty():
                continue

            if transform:
                geom = QgsGeometry(geom)
                geom.transform(transform)

            # Extract raw attributes
            raw_attrs = {field.name(): feature[field.name()] for field in layer.fields()}
            attrs = validate_attributes(stype, raw_attrs, prefix_id=f"{stype}_{feature.id()}")

            if stype == "POINT":
                pt = geom.asPoint()
                attrs["x"] = float(pt.x())
                attrs["y"] = float(pt.y())
                result["POINT"].append(attrs)

            elif stype == "LINE":
                polyline = geom.asPolyline()
                if polyline:
                    verts = [(float(p.x()), float(p.y())) for p in polyline]
                    attrs["vertices"] = verts
                    attrs["x_start"] = float(polyline[0].x())
                    attrs["y_start"] = float(polyline[0].y())
                    attrs["x_end"] = float(polyline[-1].x())
                    attrs["y_end"] = float(polyline[-1].y())
                    result["LINE"].append(attrs)

            elif stype == "AREAPOLY":
                polygon = geom.asPolygon()
                if polygon and polygon[0]:
                    ring = polygon[0]
                    # List of (x, y) tuples
                    verts = [(float(p.x()), float(p.y())) for p in ring]
                    if len(verts) > 3 and verts[0] == verts[-1]:
                        verts = verts[:-1]
                    attrs["vertices"] = verts
                    result["AREAPOLY"].append(attrs)

            elif stype == "OPENPIT":
                # Supports either Polygon geometry or Point center
                if geom.type() == QgsWkbTypes.PolygonGeometry:
                    polygon = geom.asPolygon()
                    if polygon and polygon[0]:
                        ring = polygon[0]
                        verts = [(float(p.x()), float(p.y())) for p in ring]
                        if len(verts) > 3 and verts[0] == verts[-1]:
                            verts = verts[:-1]
                        attrs["vertices"] = verts
                        xs = [float(p.x()) for p in ring]
                        ys = [float(p.y()) for p in ring]
                        min_x, max_x = min(xs), max(xs)
                        min_y, max_y = min(ys), max(ys)
                        attrs["x"] = float((min_x + max_x) / 2.0)
                        attrs["y"] = float((min_y + max_y) / 2.0)
                        attrs["x_sw"] = float(min_x)
                        attrs["y_sw"] = float(min_y)
                        attrs["x_dimension"] = max(10.0, float(max_x - min_x))
                        attrs["y_dimension"] = max(10.0, float(max_y - min_y))
                else:
                    pt = geom.asPoint()
                    attrs["x"] = float(pt.x())
                    attrs["y"] = float(pt.y())
                    attrs.setdefault("x_dimension", 100.0)
                    attrs.setdefault("y_dimension", 100.0)

                result["OPENPIT"].append(attrs)

    return result


def import_sources_to_qgis_layers(
    sources_dict: Dict[str, Any],
    project: Optional[Any] = None,
    iface: Optional[Any] = None,
    clear_existing: bool = False,
) -> Dict[str, int]:
    """Import sources into QGIS layers from a standardized dictionary (e.g. from Excel).

    Creates layers if absent, builds geometries, sets attributes, and adds features.

    Args:
        sources_dict: Standardized dictionary containing POINT, LINE, AREAPOLY, OPENPIT.
        project: QgsProject instance (defaults to QgsProject.instance()).
        iface: QgisInterface instance.
        clear_existing: If True, removes existing features before importing.

    Returns:
        Dictionary mapping source types to number of features imported.
    """
    if not HAS_QGIS:
        raise RuntimeError("QGIS libraries (qgis.core) are not available in this environment.")

    from qgis.core import QgsPointXY, QgsCoordinateReferenceSystem, QgsCoordinateTransform

    proj = project or QgsProject.instance()
    counts: Dict[str, int] = {}

    wb_crs_str = str(sources_dict.get("crs", "")).strip()
    wb_crs = QgsCoordinateReferenceSystem(wb_crs_str) if wb_crs_str else None

    present_sheets = sources_dict.get("_present_sheets")

    for stype in ("POINT", "LINE", "AREAPOLY", "OPENPIT"):
        # Skip source types whose sheets were not present in the imported workbook
        if present_sheets is not None and stype not in present_sheets:
            continue

        items = sources_dict.get(stype, [])
        layer_name = LAYER_NAMES[stype]
        matching_layers = proj.mapLayersByName(layer_name)
        layer = matching_layers[0] if matching_layers else None

        if not items and not clear_existing:
            continue

        if not layer:
            if not items:
                continue
            layer = create_or_activate_source_layer(stype, project=proj, iface=None)

        if not layer:
            continue

        # Set up CRS transform if workbook CRS differs from layer CRS
        transform = None
        if wb_crs and wb_crs.isValid() and layer.crs().isValid() and wb_crs != layer.crs():
            transform = QgsCoordinateTransform(wb_crs, layer.crs(), proj)

        # Transactional edit session with undo support: leave edit session open so user can review and Undo (Ctrl+Z)
        if not layer.isEditable():
            layer.startEditing()
        try:
            if clear_existing:
                fids = [f.id() for f in layer.getFeatures()]
                for fid in fids:
                    layer.deleteFeature(fid)

            new_features = []
            for item in items:
                feat = QgsFeature(layer.fields())
                for field in layer.fields():
                    fname = field.name()
                    if fname in item:
                        val = item[fname]
                        # Handle NULL or None
                        if val is not None:
                            feat.setAttribute(fname, val)

                geom = None
                if stype == "POINT":
                    x = float(item.get("x", 0.0))
                    y = float(item.get("y", 0.0))
                    geom = QgsGeometry.fromPointXY(QgsPointXY(x, y))

                elif stype == "LINE":
                    verts = item.get("vertices", [])
                    if verts and len(verts) >= 2:
                        pts = [QgsPointXY(float(p[0]), float(p[1])) for p in verts]
                        geom = QgsGeometry.fromPolylineXY(pts)
                    else:
                        xs = float(item.get("x_start", 0.0))
                        ys = float(item.get("y_start", 0.0))
                        xe = float(item.get("x_end", 100.0))
                        ye = float(item.get("y_end", 100.0))
                        geom = QgsGeometry.fromPolylineXY([QgsPointXY(xs, ys), QgsPointXY(xe, ye)])

                elif stype == "AREAPOLY":
                    verts = item.get("vertices", [])
                    if verts:
                        pts = [QgsPointXY(float(p[0]), float(p[1])) for p in verts]
                        if pts[0] != pts[-1]:
                            pts.append(pts[0])
                        geom = QgsGeometry.fromPolygonXY([pts])

                elif stype == "OPENPIT":
                    # If custom polygon vertices are present and dimensions were not modified,
                    # preserve the original polygon geometry (e.g. diamond, trapezoid, irregular pit).
                    # Otherwise, rebuild rectangle from (x, y) and dimensions (x_dimension, y_dimension).
                    verts = item.get("vertices", [])
                    dims_edited = item.get("_dimensions_edited", False)
                    if verts and len(verts) >= 3 and not dims_edited:
                        pts = [QgsPointXY(float(p[0]), float(p[1])) for p in verts]
                        if pts[0] != pts[-1]:
                            pts.append(pts[0])
                        geom = QgsGeometry.fromPolygonXY([pts])
                    else:
                        x = float(item.get("x", 0.0))
                        y = float(item.get("y", 0.0))
                        x_dim = max(10.0, float(item.get("x_dimension", 100.0)))
                        y_dim = max(10.0, float(item.get("y_dimension", 100.0)))
                        hx = x_dim / 2.0
                        hy = y_dim / 2.0
                        pts = [
                            QgsPointXY(x - hx, y - hy),
                            QgsPointXY(x + hx, y - hy),
                            QgsPointXY(x + hx, y + hy),
                            QgsPointXY(x - hx, y + hy),
                            QgsPointXY(x - hx, y - hy),
                        ]
                        geom = QgsGeometry.fromPolygonXY([pts])

                if geom and not geom.isEmpty():
                    if transform:
                        geom.transform(transform)
                    feat.setGeometry(geom)
                    new_features.append(feat)

            if new_features:
                layer.addFeatures(new_features)

            # Leave edit session open so the user can review and Undo (Ctrl+Z) in QGIS
            layer.updateExtents()
            counts[stype] = len(new_features)
        except Exception as exc:
            layer.rollBack()
            raise exc

    return counts
