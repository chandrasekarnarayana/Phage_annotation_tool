"""npe2 writers: annotation Points layers to phage CSV / JSON."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from phage_annotator.core.annotation import save_keypoints_csv, save_keypoints_json


class _AxisShim:
    def __init__(self, ndim: int, axis_labels: Any = None) -> None:
        self.ndim = ndim
        labels = tuple(axis_labels or ())
        if len(labels) != ndim or not ({"t", "z"} & {str(a).lower() for a in labels}):
            labels = (("t", "z", "y", "x")[-ndim:]) if ndim == 4 else (("t", "y", "x") if ndim == 3 else ("y", "x"))
        self.axis_labels = labels
        self.metadata: Dict[str, Any] = {}


def _keypoints(data: Any, attributes: Dict[str, Any]) -> List[Any]:
    from ._layers import ANNOTATION_COLUMNS, layer_to_keypoints

    data = np.asarray(data)
    ndim = data.shape[1] if data.ndim == 2 and data.size else int(attributes.get("ndim", 2))
    feats = attributes.get("features")
    feats = pd.DataFrame(feats) if feats is not None else pd.DataFrame()
    for col, default in ANNOTATION_COLUMNS.items():
        if col not in feats:
            feats[col] = [default] * len(data)
    meta = attributes.get("metadata") or {}
    image_name = str(meta.get("phage_image") or attributes.get("name", "image")).replace(" annotations", "")

    class _Layer:
        pass

    layer = _Layer()
    layer.data = data.reshape(-1, ndim)
    layer.ndim = ndim
    layer.features = feats

    shim = _AxisShim(ndim, attributes.get("axis_labels"))
    shim.name = image_name  # type: ignore[attr-defined]
    return layer_to_keypoints(layer, shim)


def write_points_csv(path: str, data: Any, attributes: Dict[str, Any]) -> List[str]:
    """Write an annotation Points layer as phage CSV (with provenance columns)."""
    save_keypoints_csv(_keypoints(data, attributes), Path(path), include_provenance=True)
    return [path]


def write_points_json(path: str, data: Any, attributes: Dict[str, Any]) -> List[str]:
    """Write an annotation Points layer as phage JSON (full metadata)."""
    save_keypoints_json(_keypoints(data, attributes), Path(path), include_provenance=True)
    return [path]
