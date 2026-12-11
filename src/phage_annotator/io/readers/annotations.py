"""Helpers for loading annotations from multiple CSV formats."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd

from phage_annotator.annotation.core import Keypoint


def detect_format(csv_path: Path) -> str:
    """Detect CSV format (thunderstorm | xy_px | legacy | other).

    ``xy_px`` is the lab's sidecar format: an index column plus ``x px`` and
    ``y px``, clicked on a centred crop of the movie (see :func:`parse_xy_px_csv`).
    """
    df = pd.read_csv(csv_path, nrows=1, comment="#")
    cols = [c.strip().lower() for c in df.columns]
    if "x px" in cols and "y px" in cols:
        return "xy_px"
    if any("x [nm]" in c or "y [nm]" in c for c in cols):
        return "thunderstorm"
    if any("x [px]" in c or "y [px]" in c for c in cols):
        return "thunderstorm"
    if "frame" in cols or "frame number" in cols:
        if "x" in cols and "y" in cols:
            return "thunderstorm"
    if set(cols) == {"x", "y"} or set(cols[:2]) == {"x", "y"}:
        return "legacy"
    return "other"


def parse_xy_px_csv(
    csv_path: Path,
    image_name: str,
    label: str = "phage",
    offset_xy: tuple[float, float] = (0.0, 0.0),
) -> List[Keypoint]:
    """Parse ``x px``/``y px`` sidecar CSVs into all-frames keypoints.

    The clicks were made on a centred crop (600 x 600 px of the 1200 x 1200
    movies), so callers should pass the crop offset; it can be estimated from
    the image with :func:`phage_annotator.spotnet.data.estimate_offset`.
    Placeholder clicks in the crop's top-left corner (e.g. ``(1, 0)`` in movies
    without phages) are dropped.
    """
    df = pd.read_csv(csv_path, comment="#")
    cols = {c.strip().lower(): c for c in df.columns}
    xs = pd.to_numeric(df[cols["x px"]], errors="coerce").to_numpy(dtype=float)
    ys = pd.to_numeric(df[cols["y px"]], errors="coerce").to_numpy(dtype=float)
    ox, oy = float(offset_xy[0]), float(offset_xy[1])
    points: List[Keypoint] = []
    for x, y in zip(xs, ys):
        if not (x == x and y == y):  # NaN
            continue
        if x < 3 and y < 3:
            continue
        points.append(
            Keypoint(
                image_id=-1, image_name=image_name, t=-1, z=-1, y=y + oy, x=x + ox, label=label,
                image_key=image_name, source="xy_px_csv",
                meta={"crop_offset_xy": [ox, oy], "csv_x_px": float(x), "csv_y_px": float(y)},
            )
        )
    return points


def xy_px_offset(
    csv_path: Path,
    image_path: Optional[Path] = None,
    mean_image=None,
) -> tuple[int, int, float]:
    """Estimate the crop offset of an ``x px``/``y px`` sidecar from its image.

    Uses ``mean_image`` if given, else ``image_path``, else a TIF with the same
    stem next to the CSV. Returns ``(ox, oy, evidence)``; evidence is the median
    spot score at the shifted clicks (aligned >> 6). Without an image, or if no
    placement lands on spots, the centred 600 px crop convention is used
    (evidence NaN or low).
    """
    import numpy as np

    from phage_annotator.spotnet.data import (
        centred_offset,
        drop_placeholders,
        estimate_offset,
        implied_crop_fraction,
        load_stack,
        read_xy_csv,
    )

    csv_path = Path(csv_path)
    if mean_image is None:
        cands = [Path(image_path)] if image_path else []
        cands += [csv_path.with_suffix(ext) for ext in (".tif", ".tiff", ".TIF")]
        tif = next((c for c in cands if c.exists()), None)
        if tif is not None:
            mean_image = load_stack(tif, max_frames=20).mean(axis=0)
    if mean_image is None:
        return 0, 0, float("nan")
    mean_image = np.asarray(mean_image, dtype=np.float32)
    xy = drop_placeholders(read_xy_csv(csv_path))
    ox, oy, score = estimate_offset(mean_image, xy) if len(xy) else (*centred_offset(mean_image.shape), float("nan"))
    if not np.isfinite(score) or score < 6.0 or implied_crop_fraction(xy, (ox, oy), mean_image.shape) < 0.95:
        ox, oy = centred_offset(mean_image.shape)
    return int(ox), int(oy), float(score)


def parse_legacy_csv(csv_path: Path, image_name: str, label: str = "phage") -> List[Keypoint]:
    """Parse legacy CSVs containing only x/y."""
    df = pd.read_csv(csv_path, comment="#")
    cols = [c.lower() for c in df.columns]
    if "x" not in cols or "y" not in cols:
        raise ValueError("Legacy CSV must include x,y columns.")
    x_col = df.columns[cols.index("x")]
    y_col = df.columns[cols.index("y")]
    points = []
    img_col = None
    if "image_name" in cols:
        img_col = df.columns[cols.index("image_name")]
    for row in df.itertuples(index=False):
        x = float(getattr(row, x_col))
        y = float(getattr(row, y_col))
        name = str(getattr(row, img_col)) if img_col else image_name
        points.append(
            Keypoint(
                image_id=-1,
                image_name=name,
                t=-1,
                z=-1,
                y=y,
                x=x,
                label=label,
                image_key=name,
                source="legacy_csv",
                meta={},
            )
        )
    return points


def parse_thunderstorm_csv(
    csv_path: Path,
    image_name: str,
    *,
    pixel_size_nm: Optional[float],
    default_label: str = "localization",
) -> List[Keypoint]:
    """Parse ThunderSTORM CSV into normalized keypoints."""
    df = pd.read_csv(csv_path, comment="#")
    col_map = _build_thunderstorm_mapping(df.columns)
    x_col = col_map.get("x")
    y_col = col_map.get("y")
    if x_col is None or y_col is None:
        raise ValueError("ThunderSTORM CSV missing x/y columns.")
    x_unit = col_map.get("x_unit", "px")
    y_unit = col_map.get("y_unit", "px")
    frame_col = col_map.get("frame")
    z_col = col_map.get("z")
    points: List[Keypoint] = []
    img_col = None
    cols_lower = [c.lower() for c in df.columns]
    if "image_name" in cols_lower:
        img_col = df.columns[cols_lower.index("image_name")]
    frame_vals = df[frame_col] if frame_col else None
    base = _frame_base(frame_vals) if frame_vals is not None else 0
    for row in df.to_dict(orient="records"):
        x_val = float(row[x_col])
        y_val = float(row[y_col])
        meta: Dict[str, object] = dict(row)
        name = str(row.get(img_col)) if img_col else image_name
        if x_unit == "nm" or y_unit == "nm":
            if pixel_size_nm:
                x_px = x_val / pixel_size_nm
                y_px = y_val / pixel_size_nm
            else:
                x_px = x_val
                y_px = y_val
                meta["needs_calibration"] = True
                meta["coord_unit"] = "nm"
        else:
            x_px, y_px = x_val, y_val
        t = -1
        if frame_col:
            t_val = int(row[frame_col])
            t = t_val - base
            meta["frame_base"] = base
        z = -1
        if z_col:
            z = int(row[z_col])
        points.append(
            Keypoint(
                image_id=-1,
                image_name=name,
                t=t,
                z=z,
                y=y_px,
                x=x_px,
                label=default_label,
                image_key=name,
                source="thunderstorm_csv",
                meta=meta,
            )
        )
    return points


def _build_thunderstorm_mapping(columns: Iterable[str]) -> Dict[str, str]:
    """Build thunderstorm mapping for the current workflow."""
    cols = {c.strip().lower(): c for c in columns}
    mapping: Dict[str, str] = {}
    for key in ("x [nm]", "x(nm)", "x_nm"):
        if key in cols:
            mapping["x"] = cols[key]
            mapping["x_unit"] = "nm"
            break
    for key in ("x [px]", "x(px)", "x_px", "x"):
        if "x" not in mapping and key in cols:
            mapping["x"] = cols[key]
            mapping["x_unit"] = "px"
            break
    for key in ("y [nm]", "y(nm)", "y_nm"):
        if key in cols:
            mapping["y"] = cols[key]
            mapping["y_unit"] = "nm"
            break
    for key in ("y [px]", "y(px)", "y_px", "y"):
        if "y" not in mapping and key in cols:
            mapping["y"] = cols[key]
            mapping["y_unit"] = "px"
            break
    if "frame" in cols:
        mapping["frame"] = cols["frame"]
    elif "frame number" in cols:
        mapping["frame"] = cols["frame number"]
    if "z" in cols:
        mapping["z"] = cols["z"]
    return mapping


def _frame_base(series: Optional[pd.Series]) -> int:
    """Handle the frame base helper flow."""
    if series is None or series.empty:
        return 0
    vals = series.dropna().astype(int)
    if vals.empty:
        return 0
    if vals.min() == 1 and 0 not in set(vals.values):
        return 1
    return 0
