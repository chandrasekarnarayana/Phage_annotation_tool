"""Conversions between phage_annotator core objects and napari layers.

Layer conventions
-----------------
Image layers
    Any napari Image layer. The last two data axes are (Y, X). Leading axes
    are mapped to time/depth from ``layer.axis_labels`` (``t``/``z``) when set
    (the plugin's TIFF reader sets them), otherwise by position: 4-D = (T, Z),
    3-D = (T,).
Annotation layers (Points, ``metadata["phage_role"] == "annotations"``)
    ``<image> annotations`` has the image's ndim: points belong to one T/Z
    slice (scope "current"). ``<image> annotations (all frames)`` is 2-D, so
    napari broadcasts it over every slice (scope "all", Keypoint t=z=-1).
Suggestion layer (Points, ``phage_role == "suggestions"``)
    Pending model proposals, coloured by calibrated p(accept).
ROI layer (Shapes, ``phage_role == "roi"``)
    Rectangles, ellipses and polygons; the selected (or last) shape is the ROI.
"""

from __future__ import annotations

import json
import time
import uuid
import weakref
from contextlib import contextmanager
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from phage_annotator.core.annotation import Keypoint, PointSuggestion

ROLE = "phage_role"
IMAGE_KEY = "phage_image"

ANNOTATION_COLUMNS: Dict[str, Any] = {
    "label": "phage",
    "annotation_id": "",
    "source": "manual",
    "status": "active",
    "review_state": "new",
    "confidence": np.nan,
    "uncertain": False,
    "notes": "",
    "annotator": "",
    "assignee": "",
    "reviewer": "",
    "timestamp": np.nan,
    "meta_json": "{}",
}

SUGGESTION_COLUMNS: Dict[str, Any] = {
    "suggestion_id": "",
    "label": "phage",
    "score": 0.0,
    "p_accept": np.nan,
    "uncertainty": np.nan,
    "source_modality": "raw",
    "source_model": "local_peaks",
}

REVIEW_STATE_COLORS = {
    "new": "#ffffff",
    "in_review": "#f1c40f",
    "approved": "#2ecc71",
    "needs_changes": "#e74c3c",
}

_QUIET = [0]
_HOOKED: "weakref.WeakSet[Any]" = weakref.WeakSet()


@contextmanager
def quiet():
    """Suppress audit/annotation hooks while the plugin itself edits layers."""
    _QUIET[0] += 1
    try:
        yield
    finally:
        _QUIET[0] -= 1


# --------------------------------------------------------------------------- axes


def leading_axes(image_layer: Any) -> Tuple[Optional[int], Optional[int]]:
    """Return (t_axis, z_axis) indices among the image layer's leading axes."""
    ndim = int(image_layer.ndim)
    n_lead = max(0, ndim - 2)
    labels = [str(a).lower() for a in (getattr(image_layer, "axis_labels", None) or ())]
    if len(labels) == ndim:
        t_axis = labels.index("t") if "t" in labels[:n_lead] else None
        z_axis = labels.index("z") if "z" in labels[:n_lead] else None
        if t_axis is not None or z_axis is not None:
            return t_axis, z_axis
    meta = getattr(image_layer, "metadata", {}) or {}
    if n_lead == 1 and meta.get("phage_has_z") and not meta.get("phage_has_time"):
        return None, 0
    if n_lead >= 2:
        return n_lead - 2, n_lead - 1
    if n_lead == 1:
        return 0, None
    return None, None


def set_stack_axis(image_layer: Any, mode: str) -> bool:
    """Re-label a 3-D image's leading axis as time (``"time"``) or depth (``"depth"``).

    The data are unchanged; only the axis meaning (and so how panels read the
    stack) changes. Returns False for images that are not single-stack 3-D.
    """
    if int(image_layer.ndim) != 3 or mode not in ("time", "depth"):
        return False
    lab = "t" if mode == "time" else "z"
    image_layer.axis_labels = (lab, "y", "x")
    md = dict(image_layer.metadata or {})
    md.update(phage_has_time=mode == "time", phage_has_z=mode == "depth", phage_interpret_3d_as=mode)
    image_layer.metadata = md
    return True


def current_index(viewer: Any, layer: Any) -> Tuple[int, ...]:
    """Current integer data index for all of ``layer``'s leading axes."""
    n_lead = max(0, int(layer.ndim) - 2)
    if n_lead == 0:
        return ()
    point = np.asarray(viewer.dims.point, dtype=float)
    world = point[-int(layer.ndim):] if point.size >= layer.ndim else np.pad(point, (layer.ndim - point.size, 0))
    data_pos = np.asarray(layer.world_to_data(world), dtype=float)
    shape = layer.data.shape if not getattr(layer, "multiscale", False) else layer.data[0].shape
    idx = []
    for ax in range(n_lead):
        i = int(np.round(data_pos[ax]))
        idx.append(int(np.clip(i, 0, shape[ax] - 1)))
    return tuple(idx)


def current_tz(viewer: Any, image_layer: Any) -> Tuple[int, int]:
    """Current (t, z) for ``image_layer`` (0 for axes it does not have)."""
    idx = current_index(viewer, image_layer)
    t_axis, z_axis = leading_axes(image_layer)
    t = idx[t_axis] if t_axis is not None and t_axis < len(idx) else 0
    z = idx[z_axis] if z_axis is not None and z_axis < len(idx) else 0
    return int(t), int(z)


def axis_size(image_layer: Any, which: str) -> int:
    """Length of the time (``"t"``) or depth (``"z"``) axis, 1 if absent."""
    t_axis, z_axis = leading_axes(image_layer)
    ax = t_axis if which == "t" else z_axis
    if ax is None:
        return 1
    return int(image_data(image_layer).shape[ax])


def image_data(image_layer: Any) -> Any:
    """Full-resolution data array of an image layer."""
    data = image_layer.data
    if getattr(image_layer, "multiscale", False):
        return data[0]
    return data


def index_for_tz(image_layer: Any, t: int, z: int, base: Sequence[int] = ()) -> Tuple[int, ...]:
    """Leading-axis index for a given (t, z), other axes from ``base`` or 0."""
    n_lead = max(0, int(image_layer.ndim) - 2)
    idx = list(base) + [0] * (n_lead - len(base))
    idx = idx[:n_lead]
    t_axis, z_axis = leading_axes(image_layer)
    if t_axis is not None:
        idx[t_axis] = int(t)
    if z_axis is not None:
        idx[z_axis] = int(z)
    return tuple(idx)


def plane(image_layer: Any, index: Sequence[int]) -> np.ndarray:
    """2-D (Y, X) float32 plane at a leading-axis index."""
    data = image_data(image_layer)
    arr = np.asarray(data[tuple(index)] if len(index) else data)
    if getattr(image_layer, "rgb", False) and arr.ndim == 3:
        arr = arr.mean(axis=-1)
    return arr.astype(np.float32, copy=False)


def current_plane(viewer: Any, image_layer: Any) -> np.ndarray:
    """2-D plane of ``image_layer`` at the viewer's current position."""
    return plane(image_layer, current_index(viewer, image_layer))


def stack_along(image_layer: Any, which: str, viewer: Any = None) -> np.ndarray:
    """(N, Y, X) stack along time or depth at the current other indices."""
    t_axis, z_axis = leading_axes(image_layer)
    ax = t_axis if which == "t" else z_axis
    base = current_index(viewer, image_layer) if viewer is not None else ()
    n = axis_size(image_layer, which)
    frames = []
    for i in range(n):
        idx = list(base) + [0] * (max(0, image_layer.ndim - 2) - len(base))
        if ax is not None:
            idx[ax] = i
        frames.append(plane(image_layer, idx))
    return np.stack(frames, axis=0)


# ------------------------------------------------------------------ layer lookup


def image_layers(viewer: Any) -> List[Any]:
    """All Image layers in the viewer, excluding plugin-made outputs."""
    from napari.layers import Image

    return [
        lyr
        for lyr in viewer.layers
        if isinstance(lyr, Image) and not (lyr.metadata or {}).get(ROLE)
    ]


def active_image_layer(viewer: Any) -> Optional[Any]:
    """Selected image layer, else the image a selected plugin layer belongs to, else the first image."""
    from napari.layers import Image

    active = viewer.layers.selection.active
    if isinstance(active, Image) and not (active.metadata or {}).get(ROLE):
        return active
    if active is not None:
        name = (active.metadata or {}).get(IMAGE_KEY)
        if name and name in viewer.layers:
            return viewer.layers[name]
    imgs = image_layers(viewer)
    return imgs[0] if imgs else None


def _find(viewer: Any, role: str, image_name: Optional[str], ndim: Optional[int] = None) -> List[Any]:
    out = []
    for lyr in viewer.layers:
        md = lyr.metadata or {}
        if md.get(ROLE) != role:
            continue
        if image_name is not None and md.get(IMAGE_KEY) != image_name:
            continue
        if ndim is not None and lyr.ndim != ndim:
            continue
        out.append(lyr)
    return out


def annotation_layers(viewer: Any, image_layer: Optional[Any] = None) -> List[Any]:
    """Annotation Points layers (both scopes) for an image, or for all images."""
    return _find(viewer, "annotations", image_layer.name if image_layer is not None else None)


def empty_features(columns: Dict[str, Any], n: int = 0) -> pd.DataFrame:
    """DataFrame with the plugin feature schema and ``n`` default rows.

    Built from one typed row so that even the empty frame keeps string/bool/float
    dtypes (napari validates ``feature_defaults`` against them).
    """
    typed = pd.DataFrame({k: [v] for k, v in columns.items()})
    if n == 0:
        return typed.iloc[:0].reset_index(drop=True)
    return pd.concat([typed] * n, ignore_index=True)


def get_annotation_layer(viewer: Any, image_layer: Any, scope: str = "current", create: bool = True) -> Optional[Any]:
    """Annotation layer for ``image_layer`` in the given scope (``current`` | ``all``)."""
    ndim = 2 if scope == "all" else int(image_layer.ndim)
    found = [
        lyr for lyr in _find(viewer, "annotations", image_layer.name, ndim)
        if (lyr.metadata or {}).get("phage_scope", "current") == scope
    ]
    if found:
        _install_annotation_hooks(viewer, found[0])
        return found[0]
    if not create:
        return None
    suffix = " (all frames)" if scope == "all" else ""
    layer = viewer.add_points(
        np.empty((0, ndim)),
        ndim=ndim,
        name=f"{image_layer.name} annotations{suffix}",
        features=empty_features(ANNOTATION_COLUMNS),
        size=_default_point_size(image_layer),
        symbol="disc",
        face_color="#27AE60",
        border_color="#ffffff",
        border_width=0.12,
        out_of_slice_display=False,
        metadata={ROLE: "annotations", IMAGE_KEY: image_layer.name, "phage_scope": scope},
        scale=image_layer.scale[-ndim:],
        translate=image_layer.translate[-ndim:],
    )
    layer.feature_defaults = dict(ANNOTATION_COLUMNS)
    _install_annotation_hooks(viewer, layer)
    return layer


def get_suggestion_layer(viewer: Any, image_layer: Any, create: bool = True) -> Optional[Any]:
    """Suggestions Points layer for ``image_layer``."""
    found = _find(viewer, "suggestions", image_layer.name)
    if found:
        return found[0]
    if not create:
        return None
    layer = viewer.add_points(
        np.empty((0, image_layer.ndim)),
        ndim=image_layer.ndim,
        name=f"{image_layer.name} suggestions",
        features=empty_features(SUGGESTION_COLUMNS),
        size=_default_point_size(image_layer) * 1.6,
        symbol="ring",
        face_color="#f1c40f",
        border_width=0,
        metadata={ROLE: "suggestions", IMAGE_KEY: image_layer.name},
        scale=image_layer.scale,
        translate=image_layer.translate,
    )
    return layer


def get_roi_layer(viewer: Any, image_layer: Any, create: bool = True) -> Optional[Any]:
    """ROI Shapes layer for ``image_layer`` (2-D, so it applies to every slice)."""
    found = _find(viewer, "roi", image_layer.name)
    if found:
        return found[0]
    if not create:
        return None
    return viewer.add_shapes(
        ndim=2,
        name=f"{image_layer.name} ROI",
        edge_color="#ffcc00",
        face_color="transparent",
        edge_width=1.5,
        metadata={ROLE: "roi", IMAGE_KEY: image_layer.name},
        scale=image_layer.scale[-2:],
        translate=image_layer.translate[-2:],
    )


def _default_point_size(image_layer: Any) -> float:
    shape = image_data(image_layer).shape[-2:]
    return float(max(4.0, min(12.0, min(shape) / 60.0)))


# ------------------------------------------------------------- annotation hooks


def _install_annotation_hooks(viewer: Any, layer: Any) -> None:
    """Stamp ids/user/time on interactively added points and audit edits."""
    from ._session import get_session

    if layer in _HOOKED:
        return
    _HOOKED.add(layer)

    def _on_data(event: Any) -> None:
        if _QUIET[0]:
            return
        action = str(getattr(event, "action", ""))
        session = get_session(viewer)
        if action.endswith("added") or action == "added":
            idx = list(getattr(event, "data_indices", ()) or ())
            if not idx:
                return
            feats = layer.features
            now = time.time()
            for i in idx:
                if i < 0:
                    i = len(feats) + i
                if i >= len(feats):
                    continue
                if not str(feats.at[i, "annotation_id"]):
                    feats.at[i, "annotation_id"] = str(uuid.uuid4())
                    feats.at[i, "annotator"] = session.current_user
                    feats.at[i, "timestamp"] = now
                    feats.at[i, "label"] = session.current_label
            layer.features = feats
            refresh_annotation_colors(layer, session.taxonomy)
            session.audit("annotation_added", layer=layer.name, count=len(idx), label=session.current_label)
            session.emit("annotations")
        elif action.endswith("removed") or action == "removed":
            session.audit("annotation_deleted", layer=layer.name, count=len(getattr(event, "data_indices", ()) or ()))
            session.emit("annotations")
        elif action.endswith("changed") or action == "changed":
            session.audit("annotation_updated", layer=layer.name)
            session.emit("annotations")

    layer.events.data.connect(_on_data)


def adopt_layer(viewer: Any, layer: Any) -> None:
    """Make a plugin-role layer opened by napari itself (File > Open, project reader) fully live."""
    from ._session import get_session

    if (layer.metadata or {}).get(ROLE) != "annotations":
        return
    feats = layer.features
    missing = [c for c in ANNOTATION_COLUMNS if c not in feats]
    if missing:
        feats = feats.copy()
        for col in missing:
            feats[col] = [ANNOTATION_COLUMNS[col]] * len(layer.data)
        with quiet():
            layer.features = feats
    try:
        layer.feature_defaults = dict(ANNOTATION_COLUMNS)
    except Exception:
        pass
    _install_annotation_hooks(viewer, layer)
    refresh_annotation_colors(layer, get_session(viewer).taxonomy)


def adopt_viewer(viewer: Any) -> None:
    """Adopt existing and future annotation layers (once per viewer)."""
    from ._session import get_session

    session = get_session(viewer)
    if getattr(session, "_adopting", False):
        return
    session._adopting = True  # type: ignore[attr-defined]
    for layer in list(viewer.layers):
        adopt_layer(viewer, layer)
    viewer.layers.events.inserted.connect(lambda event: adopt_layer(viewer, event.value))


# ------------------------------------------------------------------ annotations


def _meta_json(meta: Dict[str, Any], skip: Iterable[str]) -> str:
    extra = {k: v for k, v in (meta or {}).items() if k not in set(skip)}
    try:
        return json.dumps(extra, default=str)
    except Exception:
        return "{}"


def keypoints_to_layers(
    viewer: Any,
    image_layer: Any,
    keypoints: Sequence[Keypoint],
    *,
    replace: bool = False,
) -> Tuple[int, int]:
    """Add keypoints to the image's annotation layers. Returns (n_current, n_all)."""
    from ._session import get_session

    session = get_session(viewer)
    per_slice: List[Keypoint] = []
    all_frames: List[Keypoint] = []
    for kp in keypoints:
        if int(kp.t) < 0 and int(kp.z) < 0:
            all_frames.append(kp)
        else:
            per_slice.append(kp)
    counts = []
    for scope, kps in (("current", per_slice), ("all", all_frames)):
        layer = get_annotation_layer(viewer, image_layer, scope, create=bool(kps) or replace)
        if layer is None:
            counts.append(0)
            continue
        coords, feats = _keypoints_to_arrays(kps, image_layer, layer.ndim)
        with quiet():
            if replace:
                set_points(layer, coords, feats)
            elif len(kps):
                set_points(
                    layer,
                    np.concatenate([np.asarray(layer.data).reshape(-1, layer.ndim), coords], axis=0),
                    pd.concat([layer.features, feats], ignore_index=True),
                )
        refresh_annotation_colors(layer, session.taxonomy)
        counts.append(len(kps))
    session.emit("annotations")
    return counts[0], counts[1]


def set_points(layer: Any, coords: np.ndarray, feats: pd.DataFrame) -> None:
    """Replace a Points layer's data and features together, keeping them aligned."""
    with quiet():
        layer.selected_data = set()
        layer.data = np.asarray(coords, dtype=float).reshape(-1, layer.ndim)
        layer.features = feats.reset_index(drop=True)


def remove_rows(layer: Any, rows: Iterable[int]) -> None:
    """Delete point rows (data + features) without triggering edit hooks."""
    drop = sorted({int(r) for r in rows})
    if not drop:
        return
    keep = np.setdiff1d(np.arange(len(layer.data)), drop)
    set_points(layer, np.asarray(layer.data)[keep], layer.features.iloc[keep])


def _keypoints_to_arrays(kps: Sequence[Keypoint], image_layer: Any, ndim: int) -> Tuple[np.ndarray, pd.DataFrame]:
    skip = {"confidence", "status", "notes", "comment", "annotator", "timestamp", "uncertain",
            "review_state", "assignee", "reviewer"}
    rows = []
    coords = np.zeros((len(kps), ndim), dtype=float)
    for i, kp in enumerate(kps):
        if ndim > 2:
            idx = index_for_tz(image_layer, max(0, int(kp.t)), max(0, int(kp.z)))
            coords[i, : ndim - 2] = idx[: ndim - 2]
        coords[i, -2] = float(kp.y)
        coords[i, -1] = float(kp.x)
        meta = dict(kp.meta or {})
        if ndim > 2 and (int(kp.t) < 0 or int(kp.z) < 0):
            meta["_t_all"] = int(kp.t) < 0
            meta["_z_all"] = int(kp.z) < 0
        conf = kp.confidence
        rows.append(
            {
                "label": str(kp.label),
                "annotation_id": str(kp.annotation_id),
                "source": str(kp.source),
                "status": str(kp.status),
                "review_state": str(meta.get("review_state", "new") or "new"),
                "confidence": float(conf) if conf is not None else np.nan,
                "uncertain": bool(meta.get("uncertain", False)),
                "notes": str(kp.notes),
                "annotator": str(meta.get("annotator", "") or ""),
                "assignee": str(meta.get("assignee", "") or ""),
                "reviewer": str(meta.get("reviewer", "") or ""),
                "timestamp": float(meta["timestamp"]) if isinstance(meta.get("timestamp"), (int, float)) else np.nan,
                "meta_json": _meta_json(meta, skip),
            }
        )
    feats = pd.DataFrame(rows, columns=list(ANNOTATION_COLUMNS)) if rows else empty_features(ANNOTATION_COLUMNS)
    return coords, feats


def layer_to_keypoints(layer: Any, image_layer: Any, image_id: int = 0) -> List[Keypoint]:
    """Convert an annotation Points layer back to core ``Keypoint`` objects."""
    data = np.asarray(layer.data).reshape(-1, layer.ndim)
    feats = layer.features
    t_axis, z_axis = leading_axes(image_layer)
    out: List[Keypoint] = []
    for i in range(data.shape[0]):
        row = feats.iloc[i] if i < len(feats) else pd.Series(ANNOTATION_COLUMNS)
        try:
            meta = json.loads(str(row.get("meta_json", "{}") or "{}"))
        except Exception:
            meta = {}
        if layer.ndim == 2:
            t, z = -1, -1
        else:
            t = int(round(data[i, t_axis])) if t_axis is not None else 0
            z = int(round(data[i, z_axis])) if z_axis is not None else 0
            if meta.pop("_t_all", False):
                t = -1
            if meta.pop("_z_all", False):
                z = -1
        conf = row.get("confidence", np.nan)
        ts = row.get("timestamp", np.nan)
        meta.update(
            {
                "review_state": str(row.get("review_state", "new") or "new"),
                "uncertain": bool(row.get("uncertain", False)),
                "annotator": str(row.get("annotator", "") or ""),
                "assignee": str(row.get("assignee", "") or ""),
                "reviewer": str(row.get("reviewer", "") or ""),
                "timestamp": None if pd.isna(ts) else float(ts),
            }
        )
        kp = Keypoint(
            image_id=int(image_id),
            image_name=str(image_layer.name),
            t=t,
            z=z,
            y=float(data[i, -2]),
            x=float(data[i, -1]),
            label=str(row.get("label", "phage") or "phage"),
            annotation_id=str(row.get("annotation_id", "") or uuid.uuid4()),
            image_key=str(image_layer.name),
            source=str(row.get("source", "manual") or "manual"),
            meta=meta,
        )
        kp.status = str(row.get("status", "active") or "active")
        kp.confidence = None if pd.isna(conf) else float(conf)
        kp.notes = str(row.get("notes", "") or "")
        out.append(kp)
    return out


def image_keypoints(viewer: Any, image_layer: Any, image_id: int = 0) -> List[Keypoint]:
    """All keypoints (both scopes) for one image."""
    kps: List[Keypoint] = []
    for layer in annotation_layers(viewer, image_layer):
        kps.extend(layer_to_keypoints(layer, image_layer, image_id))
    return kps


def refresh_annotation_colors(layer: Any, taxonomy: Any) -> None:
    """Face colour by label (taxonomy colour), border by review state."""
    n = len(layer.data)
    if n == 0:
        return
    feats = layer.features
    palette = ["#27AE60", "#3498DB", "#9B59B6", "#1ABC9C", "#F39C12", "#E74C3C"]
    faces, borders = [], []
    extra: Dict[str, str] = {}
    for i in range(n):
        label = str(feats["label"].iloc[i]) if "label" in feats else "phage"
        definition = taxonomy.get_label(label) if taxonomy is not None else None
        if definition is not None:
            color = definition.color
        else:
            color = extra.setdefault(label, palette[len(extra) % len(palette)])
        faces.append(color)
        state = str(feats["review_state"].iloc[i]) if "review_state" in feats else "new"
        borders.append(REVIEW_STATE_COLORS.get(state, "#ffffff"))
    layer.face_color = faces
    layer.border_color = borders
    layer.refresh()


# ------------------------------------------------------------------ suggestions


def suggestion_color(p: float, green: float) -> str:
    """Traffic-light colour for a calibrated acceptance probability."""
    if p >= green:
        return "#2ecc71"
    if p >= 0.4:
        return "#f1c40f"
    return "#e74c3c"


def suggestion_confidence(row: pd.Series) -> float:
    """p(accept) when the ranker produced one, else the raw score."""
    p = row.get("p_accept", np.nan)
    if p is not None and not pd.isna(p):
        return float(p)
    return float(row.get("score", 0.0))


def add_suggestions(
    viewer: Any,
    image_layer: Any,
    suggestions: Sequence[PointSuggestion],
    *,
    replace: bool = False,
) -> Any:
    """Add proposals to the suggestions layer (de-duplicated by id)."""
    from ._session import get_session

    session = get_session(viewer)
    layer = get_suggestion_layer(viewer, image_layer)
    existing = set() if replace else set(layer.features["suggestion_id"].astype(str))
    new = [s for s in suggestions if s.suggestion_id not in existing]
    coords = np.zeros((len(new), layer.ndim), dtype=float)
    rows = []
    for i, s in enumerate(new):
        session.suggestion_objects[s.suggestion_id] = s
        if layer.ndim > 2:
            coords[i, : layer.ndim - 2] = index_for_tz(image_layer, max(0, s.t), max(0, s.z))
        coords[i, -2] = s.y
        coords[i, -1] = s.x
        p = s.meta.get("p_accept") if isinstance(s.meta, dict) else None
        rows.append(
            {
                "suggestion_id": s.suggestion_id,
                "label": s.label,
                "score": float(s.score),
                "p_accept": float(p) if p is not None else np.nan,
                "uncertainty": float(s.uncertainty_score) if s.uncertainty_score is not None else np.nan,
                "source_modality": s.source_modality,
                "source_model": s.source_model,
            }
        )
    feats = pd.DataFrame(rows, columns=list(SUGGESTION_COLUMNS)) if rows else empty_features(SUGGESTION_COLUMNS)
    if replace:
        set_points(layer, coords, feats)
    elif len(new):
        set_points(
            layer,
            np.concatenate([np.asarray(layer.data).reshape(-1, layer.ndim), coords], axis=0),
            pd.concat([layer.features, feats], ignore_index=True),
        )
    refresh_suggestion_display(layer, session)
    session.emit("suggestions")
    return layer


def refresh_suggestion_display(layer: Any, session: Any, show_all: bool = False) -> None:
    """Colour by confidence and hide rows under the score threshold."""
    n = len(layer.data)
    if n == 0:
        layer.refresh()
        return
    feats = layer.features
    colors, shown = [], []
    for i in range(n):
        row = feats.iloc[i]
        conf = suggestion_confidence(row)
        colors.append(suggestion_color(conf, session.green_threshold))
        shown.append(show_all or float(row.get("score", 0.0)) >= float(session.score_threshold))
    layer.face_color = colors
    layer.shown = np.asarray(shown, dtype=bool)
    layer.refresh()


def suggestion_from_row(layer: Any, image_layer: Any, i: int, session: Any) -> PointSuggestion:
    """PointSuggestion for row ``i`` (the stored object, updated to the row's position)."""
    row = layer.features.iloc[i]
    sid = str(row["suggestion_id"])
    data = np.asarray(layer.data)[i]
    t_axis, z_axis = leading_axes(image_layer)
    t = int(round(data[t_axis])) if t_axis is not None else 0
    z = int(round(data[z_axis])) if z_axis is not None else 0
    s = session.suggestion_objects.get(sid)
    if s is None:
        s = PointSuggestion(
            image_id=0, image_name=image_layer.name, t=t, z=z,
            y=float(data[-2]), x=float(data[-1]), score=float(row["score"]),
            label=str(row["label"]), suggestion_id=sid,
        )
        session.suggestion_objects[sid] = s
    s.t, s.z, s.y, s.x = t, z, float(data[-2]), float(data[-1])
    return s


# ---------------------------------------------------------------------------- ROI


def roi_geometry(viewer: Any, image_layer: Any) -> Optional[Dict[str, Any]]:
    """Active ROI as ``{"shape", "rect": (x, y, w, h), "polygon": [(x, y)...]}``.

    Uses the selected shape on the image's ROI layer, else its last shape.
    """
    layer = get_roi_layer(viewer, image_layer, create=False)
    if layer is None or len(layer.data) == 0:
        return None
    sel = sorted(layer.selected_data)
    i = sel[0] if sel else len(layer.data) - 1
    return shape_geometry(np.asarray(layer.data[i]), str(layer.shape_type[i]))


def shape_geometry(verts: np.ndarray, shape_type: str) -> Dict[str, Any]:
    """Convert napari shape vertices (row, col) to the core ROI convention (x, y, w, h)."""
    yx = verts[:, -2:]
    y0, x0 = yx.min(axis=0)
    y1, x1 = yx.max(axis=0)
    kind = {"rectangle": "box", "ellipse": "circle"}.get(shape_type, "polygon")
    return {
        "shape": kind,
        "rect": (float(x0), float(y0), float(x1 - x0), float(y1 - y0)),
        "polygon": [(float(x), float(y)) for y, x in yx],
        "shape_type": shape_type,
    }


def roi_mask(geom: Optional[Dict[str, Any]], shape_yx: Tuple[int, int]) -> Optional[np.ndarray]:
    """Boolean mask of the ROI over an image of ``shape_yx``."""
    if geom is None:
        return None
    from phage_annotator.algorithms.roi_analysis import roi_mask_for_polygon, roi_mask_for_shape

    if geom["shape"] == "polygon":
        return roi_mask_for_polygon(shape_yx, geom["polygon"])
    if geom["shape"] == "circle":
        # Ellipse mask (napari ellipses need not be circles).
        x, y, w, h = geom["rect"]
        yy, xx = np.mgrid[: shape_yx[0], : shape_yx[1]]
        cx, cy = x + w / 2.0, y + h / 2.0
        rx, ry = max(w / 2.0, 1e-6), max(h / 2.0, 1e-6)
        return ((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2 <= 1.0
    return roi_mask_for_shape(shape_yx, geom["rect"], "box")


def rect_to_shape(rect: Tuple[float, float, float, float]) -> np.ndarray:
    """(x, y, w, h) to napari rectangle vertices (row, col)."""
    x, y, w, h = rect
    return np.array([[y, x], [y, x + w], [y + h, x + w], [y + h, x]], dtype=float)


def shapes_to_roi_dicts(layer: Any) -> List[Dict[str, Any]]:
    """Serialize a Shapes layer in the core ``roi_to_dict`` format."""
    out = []
    for i, (verts, kind) in enumerate(zip(layer.data, layer.shape_type)):
        geom = shape_geometry(np.asarray(verts), str(kind))
        x, y, w, h = geom["rect"]
        pts = [(x, y), (x + w, y + h)] if geom["shape"] in ("box", "circle") else geom["polygon"]
        out.append(
            {
                "id": i + 1,
                "name": f"ROI {i + 1}",
                "type": geom["shape"],
                "points": [list(p) for p in pts],
                "color": "#ffcc00",
                "visible": True,
                "z_index": -1,
                "t_index": -1,
                "c_index": -1,
                "tags": [],
            }
        )
    return out


def roi_dicts_to_shapes(rois: Sequence[Dict[str, Any]]) -> Tuple[List[np.ndarray], List[str]]:
    """Inverse of :func:`shapes_to_roi_dicts` (also reads Qt-app project ROIs)."""
    data, kinds = [], []
    for roi in rois:
        pts = [tuple(map(float, p)) for p in roi.get("points", [])]
        if not pts:
            continue
        kind = str(roi.get("type", "box"))
        if kind in ("box", "circle") and len(pts) >= 2:
            (x0, y0), (x1, y1) = pts[0], pts[-1]
            verts = rect_to_shape((min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0)))
            data.append(verts)
            kinds.append("rectangle" if kind == "box" else "ellipse")
        elif len(pts) >= 3:
            data.append(np.array([[y, x] for x, y in pts], dtype=float))
            kinds.append("polygon")
    return data, kinds
