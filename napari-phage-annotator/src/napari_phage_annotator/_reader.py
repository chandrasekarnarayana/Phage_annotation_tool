"""npe2 readers: TIFF/OME-TIFF stacks, ``.phageproj`` projects, annotation files."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np

from phage_annotator.core.annotation import Keypoint

from . import _layers

LayerData = Tuple[Any, Dict[str, Any], str]
PathLike = Union[str, Sequence[str]]


# ---------------------------------------------------------------------- images


_EXPOSURE_RE = re.compile(r"exposure\s*[:=]", re.IGNORECASE)
_ZSTEP_RE = re.compile(r"z[\s_-]*(step|spacing)|spacing\s*=|slices\s*=\s*([2-9]|\d{2,})", re.IGNORECASE)
_ZPOS_RE = re.compile(r'id="z-position"[^>]*value="([^"]*)"')


def guess_3d_mode(tf: Any) -> str:
    """Whether a 3-D TIFF without OME axes is a time-lapse ("time"), a Z-stack ("depth") or unknown ("auto").

    ImageJ ``frames``/``slices`` decide when present. Otherwise a camera stream
    (MetaMorph/Photometrics/Micro-Manager description with an exposure time and
    no Z step) is read as time.
    """
    ij = getattr(tf, "imagej_metadata", None) or {}
    frames, slices = int(ij.get("frames", 1) or 1), int(ij.get("slices", 1) or 1)
    if frames > 1 and slices <= 1:
        return "time"
    if slices > 1 and frames <= 1:
        return "depth"
    try:
        desc = tf.pages[0].description or ""
    except Exception:
        desc = ""
    if getattr(tf, "is_metaseries", False) and len(tf.pages) > 1:
        # MetaMorph stores the stage Z per plane: constant -> stream over time, changing -> Z series
        try:
            z = {m.group(1) for pg in (tf.pages[0], tf.pages[-1]) for m in [_ZPOS_RE.search(pg.description or "")] if m}
        except Exception:
            z = set()
        if z:
            return "time" if len(z) == 1 else "depth"
    if _ZSTEP_RE.search(desc):
        return "depth"
    if _EXPOSURE_RE.search(desc) or getattr(tf, "is_micromanager", False) or getattr(tf, "is_metaseries", False):
        return "time"
    return "auto"


def _image_layer_data(path: Path, image_id: int = 0, interpret_3d_as: str = "auto") -> LayerData:
    """Read one TIFF with the core axis standardisation (T, Z, Y, X), dropping absent axes.

    ``interpret_3d_as="auto"`` uses the file's acquisition metadata (see
    :func:`guess_3d_mode`) before the core's size heuristic.
    """
    import tifffile

    from phage_annotator.io.readers.reader_axes_impl import standardize_axes

    axes = None
    guessed = "auto"
    try:
        with tifffile.TiffFile(str(path)) as tf:
            declared = tf.series[0].axes
            if tf.ome_metadata or (getattr(tf, "is_shaped", False) and declared and set(declared) <= set("TZCYX")):
                axes = declared
            if not axes:
                guessed = guess_3d_mode(tf)
    except Exception:
        axes = None
    if interpret_3d_as == "auto":
        interpret_3d_as = guessed
    raw = tifffile.imread(str(path))
    if raw.ndim == 3 and raw.shape[-1] in (3, 4) and raw.dtype == np.uint8:
        # Plain RGB(A) image: hand to napari as rgb.
        return raw, {"name": path.stem, "rgb": True, "metadata": {"phage_path": str(path)}}, "image"
    std, has_time, has_z = standardize_axes(raw, interpret_3d_as=interpret_3d_as, ome_axes=axes)
    keep: List[int] = []
    labels: List[str] = []
    if has_time or std.shape[0] > 1:
        keep.append(0)
        labels.append("t")
    if has_z or std.shape[1] > 1:
        keep.append(1)
        labels.append("z")
    drop = tuple(i for i in (0, 1) if i not in keep)
    data = np.squeeze(std, axis=drop) if drop else std
    labels += ["y", "x"]
    meta = {
        "name": path.stem,
        "axis_labels": tuple(labels),
        "metadata": {
            "phage_path": str(path.resolve()),
            "phage_image_id": int(image_id),
            "phage_has_time": bool(has_time),
            "phage_has_z": bool(has_z),
            "phage_original_shape": tuple(int(s) for s in raw.shape),
            "phage_ome_axes": axes or "",
            "phage_interpret_3d_as": interpret_3d_as,
        },
    }
    return data, meta, "image"


def read_tiff(path: PathLike) -> List[LayerData]:
    """Read one or more TIFF / OME-TIFF stacks."""
    paths = [path] if isinstance(path, str) else list(path)
    return [_image_layer_data(Path(p), image_id=i) for i, p in enumerate(paths)]


def get_tiff_reader(path: PathLike) -> Optional[Callable[[PathLike], List[LayerData]]]:
    """npe2 reader hook for TIFF files."""
    paths = [path] if isinstance(path, str) else list(path)
    if all(str(p).lower().endswith((".tif", ".tiff")) for p in paths):
        return read_tiff
    return None


# -------------------------------------------------------------- annotations


class _AxisShim:
    """Minimal stand-in for an image layer, used for (t, z) <-> axis mapping."""

    def __init__(self, axis_labels: Sequence[str]) -> None:
        self.axis_labels = tuple(axis_labels)
        self.ndim = len(self.axis_labels)
        self.metadata: Dict[str, Any] = {}


def keypoints_layer_data(kps: Sequence[Keypoint], image_name: str, axis_labels: Sequence[str]) -> List[LayerData]:
    """LayerData for keypoints, split into per-slice and all-frames (2-D) layers."""
    out: List[LayerData] = []
    per_slice = [k for k in kps if not (k.t < 0 and k.z < 0)]
    all_frames = [k for k in kps if k.t < 0 and k.z < 0]
    for scope, group, labels in (("current", per_slice, tuple(axis_labels)), ("all", all_frames, ("y", "x"))):
        if not group:
            continue
        shim = _AxisShim(labels)
        coords, feats = _layers._keypoints_to_arrays(group, shim, shim.ndim)
        suffix = " (all frames)" if scope == "all" else ""
        out.append(
            (
                coords,
                {
                    "name": f"{image_name} annotations{suffix}",
                    "features": feats,
                    "face_color": "#27AE60",
                    "border_color": "#ffffff",
                    "border_width": 0.12,
                    "size": 8,
                    "metadata": {
                        _layers.ROLE: "annotations",
                        _layers.IMAGE_KEY: image_name,
                        "phage_scope": scope,
                    },
                },
                "points",
            )
        )
    return out


def _infer_axis_labels(kps: Sequence[Keypoint]) -> Tuple[str, ...]:
    """Guess (t, z) axes for annotation files opened without their image."""
    labels: List[str] = []
    if any(k.t > 0 for k in kps):
        labels.append("t")
    if any(k.z > 0 for k in kps):
        labels.append("z")
    return tuple(labels) + ("y", "x")


def read_annotation_file(path: PathLike) -> List[LayerData]:
    """Read phage CSV/JSON, ``x px``/``y px`` sidecar, legacy x/y CSV or ThunderSTORM CSV annotations."""
    from phage_annotator.core.annotation import keypoints_from_csv, keypoints_from_json
    from phage_annotator.io.readers.annotations import detect_format, parse_legacy_csv, parse_thunderstorm_csv

    p = Path(path if isinstance(path, str) else path[0])
    if p.suffix.lower() == ".json":
        kps = keypoints_from_json(p)
    else:
        fmt = detect_format(p)
        stem = p.name.split(".")[0]
        if fmt == "xy_px":
            from phage_annotator.io.readers.annotations import parse_xy_px_csv, xy_px_offset

            ox, oy, _ev = xy_px_offset(p)  # estimated from a TIF next to the CSV when there is one
            kps = parse_xy_px_csv(p, stem, offset_xy=(ox, oy))
        elif fmt == "thunderstorm":
            kps = parse_thunderstorm_csv(p, stem, pixel_size_nm=None)
        elif fmt == "legacy":
            kps = parse_legacy_csv(p, stem)
        else:
            kps = keypoints_from_csv(p)
    by_image: Dict[str, List[Keypoint]] = {}
    for kp in kps:
        by_image.setdefault(str(kp.image_name or p.stem), []).append(kp)
    out: List[LayerData] = []
    for name, group in by_image.items():
        out.extend(keypoints_layer_data(group, Path(name).stem, _infer_axis_labels(group)))
    return out


def _looks_like_annotations(p: Path) -> bool:
    try:
        if p.suffix.lower() == ".json":
            head = p.read_text(encoding="utf-8")[:4000]
            return '"image_name"' in head or '"annotations"' in head
        with p.open("r", encoding="utf-8", errors="ignore") as fh:
            lines = [fh.readline() for _ in range(3)]
        header = next((ln for ln in lines if ln and not ln.startswith("#")), "").lower()
        return ("x" in header and "y" in header) and ("," in header)
    except Exception:
        return False


def get_annotation_reader(path: PathLike) -> Optional[Callable[[PathLike], List[LayerData]]]:
    """npe2 reader hook for annotation CSV/JSON files."""
    if not isinstance(path, str):
        return None
    p = Path(path)
    if p.suffix.lower() in (".csv", ".json") and _looks_like_annotations(p):
        return read_annotation_file
    return None


# ------------------------------------------------------------------- projects


def read_project(path: PathLike) -> List[LayerData]:
    """Open a ``.phageproj`` (images, annotations, ROIs) saved by either app."""
    from phage_annotator.core.annotation import keypoints_from_json
    from phage_annotator.io.projects.base import load_project

    p = Path(path if isinstance(path, str) else path[0])
    images, settings, ann_map, roi_map, *_rest = load_project(p)
    out: List[LayerData] = []
    for idx, entry in enumerate(images):
        img_path = Path(entry.get("path", ""))
        if not img_path.exists() and entry.get("path_relative"):
            img_path = (p.parent / entry["path_relative"]).resolve()
        if not img_path.exists():
            raise FileNotFoundError(f"Project image not found: {entry.get('path')}")
        data, meta, kind = _image_layer_data(img_path, image_id=idx, interpret_3d_as=str(entry.get("interpret_3d_as", "auto")))
        mapping = entry.get("display_mapping") or {}
        if "vmin" in mapping and "vmax" in mapping:
            meta["contrast_limits"] = (float(mapping["vmin"]), float(mapping["vmax"]))
        out.append((data, meta, kind))
        name = meta["name"]
        ann = ann_map.get(idx)
        if ann is not None and Path(ann).exists():
            kps = keypoints_from_json(Path(ann))
            out.extend(keypoints_layer_data(kps, name, meta.get("axis_labels", ("y", "x"))))
        rois = roi_map.get(idx) or []
        shapes, kinds = _layers.roi_dicts_to_shapes(rois)
        if shapes:
            out.append(
                (
                    shapes,
                    {
                        "name": f"{name} ROI",
                        "shape_type": kinds,
                        "edge_color": "#ffcc00",
                        "face_color": "transparent",
                        "metadata": {_layers.ROLE: "roi", _layers.IMAGE_KEY: name},
                    },
                    "shapes",
                )
            )
    return out


def get_project_reader(path: PathLike) -> Optional[Callable[[PathLike], List[LayerData]]]:
    """npe2 reader hook for ``.phageproj`` files."""
    if isinstance(path, str) and path.lower().endswith(".phageproj"):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                if json.load(fh).get("tool") == "PhageAnnotator":
                    return read_project
        except Exception:
            return None
    return None
