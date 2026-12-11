"""Annotated training data for the spot classifier.

Two sources are supported:

* **Sidecar CSVs** next to the raw movies (``movie.tif`` + ``movie.csv`` with
  columns ``x px`` and ``y px``). The points were clicked on a centred crop of
  the field of view (600 x 600 px in the 1200 x 1200 TIRF movies), so they
  must be shifted by the crop offset. The offset is not stored anywhere, so it
  is estimated from the image: the shift that puts the points on the brightest
  spot evidence wins (see :func:`estimate_offset`).
* **Patch datasets** (``*.npy`` object arrays written by the earlier
  TensorFlow/U-Net training code): records of
  ``[patch, density_map, count, ..., x_list, y_list, ...]``. They are pickled,
  so they are read with a restricted unpickler that only rebuilds numpy arrays
  and builtin containers (:func:`safe_load_npy`).
"""

from __future__ import annotations

import glob
import os
import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, List, Optional, Sequence, Tuple

import numpy as np
from scipy import ndimage as ndi

ANNOTATION_CROP_PX = 600


# --------------------------------------------------------------------------- CSV sidecars
def read_xy_csv(path: str | os.PathLike) -> np.ndarray:
    """Read ``x px``/``y px`` (or ``x``/``y``) columns as an ``(N, 2)`` float array of (x, y)."""
    import pandas as pd

    df = pd.read_csv(path)
    cols = {c.strip().lower(): c for c in df.columns}
    for xk, yk in (("x px", "y px"), ("x", "y"), ("x [px]", "y [px]")):
        if xk in cols and yk in cols:
            xy = df[[cols[xk], cols[yk]]].to_numpy(dtype=float)
            return xy[np.all(np.isfinite(xy), axis=1)]
    raise ValueError(f"{path}: no x/y pixel columns (found {list(df.columns)})")


def is_xy_sidecar(path: str | os.PathLike) -> bool:
    """True when ``path`` is a CSV whose header has ``x px`` and ``y px`` columns."""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as fh:
            header = fh.readline().lower()
    except OSError:
        return False
    return "x px" in header and "y px" in header


def drop_placeholders(xy: np.ndarray, margin: float = 3.0) -> np.ndarray:
    """Remove placeholder clicks in the crop's top-left corner (e.g. ``(1, 0)`` in empty movies)."""
    xy = np.asarray(xy, dtype=float).reshape(-1, 2)
    keep = ~((xy[:, 0] < margin) & (xy[:, 1] < margin))
    return xy[keep]


def spot_evidence_map(mean_image: np.ndarray, sigma: float = 1.5) -> np.ndarray:
    """Local spot evidence: difference-of-Gaussians in robust z units, max-filtered over 3x3.

    A DoG is insensitive to uneven illumination, and the 3x3 maximum tolerates
    a one-pixel click error. Spots score >> 5; background scores ~1.
    """
    img = np.asarray(mean_image, dtype=np.float32)
    dog = ndi.gaussian_filter(img, sigma) - ndi.gaussian_filter(img, 1.6 * sigma)
    med = float(np.median(dog))
    mad = float(np.median(np.abs(dog - med))) * 1.4826 + 1e-6
    return ndi.maximum_filter((dog - med) / mad, size=3)


def centred_offset(shape_hw: Sequence[int], crop: int = ANNOTATION_CROP_PX) -> Tuple[int, int]:
    """(x, y) offset of a centred ``crop`` x ``crop`` window."""
    h, w = int(shape_hw[0]), int(shape_hw[1])
    return max(0, (w - crop) // 2), max(0, (h - crop) // 2)


def estimate_offset(
    mean_image: np.ndarray,
    xy: np.ndarray,
    *,
    bases: Optional[Sequence[Tuple[int, int]]] = None,
    search: int = 3,
    n_peaks: int = 5,
) -> Tuple[int, int, float]:
    """Find the (x, y) shift that best places ``xy`` on spots in ``mean_image``.

    Every possible shift is scored at once by cross-correlating the click
    pattern with the spot evidence map (FFT); the best few correlation peaks,
    plus the conventional crops (none, centred 600 px, centred 664 px), are
    then refined by +-``search`` px with a robust score: the median evidence
    at the shifted clicks (aligned >> 5, misaligned ~1). The conventional
    offset wins ties. Returns ``(ox, oy, score)``.
    """
    from scipy.signal import fftconvolve

    xy = np.asarray(xy, dtype=float).reshape(-1, 2)
    z = spot_evidence_map(mean_image)
    h, w = z.shape
    if len(xy) == 0:
        ox, oy = centred_offset((h, w))
        return ox, oy, float("nan")
    conventional = sorted({(0, 0), centred_offset((h, w), 600), centred_offset((h, w), 664)}) if bases is None else list(bases)
    starts = list(conventional)
    xi = np.round(xy[:, 0]).astype(int)
    yi = np.round(xy[:, 1]).astype(int)
    if xi.min() >= 0 and yi.min() >= 0 and xi.max() < w and yi.max() < h and bases is None:
        kern = np.zeros((yi.max() + 1, xi.max() + 1), np.float32)
        np.add.at(kern, (yi, xi), 1.0)
        corr = fftconvolve(np.clip(z, -2, 20), kern[::-1, ::-1], mode="valid")  # corr[oy, ox]
        peaks = ndi.maximum_filter(corr, size=7) == corr
        cand = np.argwhere(peaks)
        top = cand[np.argsort(corr[peaks])[::-1][:n_peaks]]
        starts += [(int(c[1]), int(c[0])) for c in top]

    def score(ox: int, oy: int) -> float:
        xx, yy = xi + ox, yi + oy
        ok = (xx >= 0) & (yy >= 0) & (xx < w) & (yy < h)
        if ok.mean() < 0.95:
            return -np.inf
        return float(np.median(z[yy[ok], xx[ok]]))

    # nearest shifts first, so ties (3x3 max filter) keep the starting offset
    shifts = sorted(((dx, dy) for dy in range(-search, search + 1) for dx in range(-search, search + 1)),
                    key=lambda d: (abs(d[0]) + abs(d[1]), d))
    results = []
    for k, (bx, by) in enumerate(dict.fromkeys(starts)):
        best = max(((score(bx + dx, by + dy), -i, bx + dx, by + dy) for i, (dx, dy) in enumerate(shifts)))
        results.append((best[0], (bx, by) in conventional, best[2], best[3]))
    top_score = max(r[0] for r in results)
    # prefer a conventional crop if it is (nearly) as good as the best correlation peak
    pick = max(results, key=lambda r: (r[0] >= 0.9 * top_score and r[1], r[0]))
    return int(pick[2]), int(pick[3]), float(pick[0])


@dataclass
class AnnotatedMovie:
    """A raw movie with point annotations in absolute image coordinates."""

    tif: str
    csv: str
    points_xy: np.ndarray
    region: Tuple[int, int, int, int]  # x0, y0, x1, y1 of the annotated area
    offset: Tuple[int, int] = (0, 0)
    offset_score: float = float("nan")
    shape: Tuple[int, ...] = ()
    group: str = ""
    meta: dict = field(default_factory=dict)

    @property
    def name(self) -> str:
        return Path(self.tif).name


def load_stack(tif: str | os.PathLike, max_frames: Optional[int] = None) -> np.ndarray:
    """Load a movie as ``(T, H, W)`` float32 (leading axes flattened)."""
    import tifffile

    with tifffile.TiffFile(str(tif)) as tf:
        n = len(tf.pages)
        keys = range(min(n, max_frames)) if max_frames else None
        arr = tf.asarray(key=keys) if keys is not None else tf.asarray()
    arr = np.asarray(arr)
    if arr.ndim == 2:
        arr = arr[None]
    return arr.reshape(-1, *arr.shape[-2:]).astype(np.float32, copy=False)


def implied_crop_fraction(xy: np.ndarray, offset: Tuple[int, int], shape_hw: Sequence[int]) -> float:
    """Fraction of clicks inside the centred crop implied by ``offset`` (crop = size - 2 * offset)."""
    xy = np.asarray(xy, float).reshape(-1, 2)
    if not len(xy):
        return 1.0
    h, w = int(shape_hw[0]), int(shape_hw[1])
    cw, ch = w - 2 * int(offset[0]), h - 2 * int(offset[1])
    if (int(offset[0]), int(offset[1])) == (0, 0):
        cw, ch = w, h
    return float(np.mean((xy[:, 0] >= 0) & (xy[:, 1] >= 0) & (xy[:, 0] <= cw) & (xy[:, 1] <= ch)))


def annotate_movie(
    tif: str,
    csv: str,
    *,
    crop: int = ANNOTATION_CROP_PX,
    stack: Optional[np.ndarray] = None,
    min_offset_score: float = 6.0,
    group: str = "",
) -> AnnotatedMovie:
    """Pair a movie with its sidecar CSV and convert the points to absolute coordinates.

    The offset is accepted (``meta["aligned"]``) when the clicks land on spots
    (median evidence >= ``min_offset_score``) *and* at least 95% of them lie
    inside the centred crop that the offset implies; the annotated region is
    that crop. Otherwise the centred ``crop`` convention is kept and the movie
    is flagged as not aligned (it should not be used for training).
    """
    xy = drop_placeholders(read_xy_csv(csv))
    if stack is None:
        stack = load_stack(tif)
    mean = stack.mean(axis=0)
    h, w = mean.shape
    aligned = True
    if len(xy):
        ox, oy, score = estimate_offset(mean, xy)
        inside = implied_crop_fraction(xy, (ox, oy), (h, w))
        if not np.isfinite(score) or score < min_offset_score or inside < 0.95:
            ox, oy = centred_offset((h, w), crop)
            aligned = False
    else:
        (ox, oy), score, inside = centred_offset((h, w), crop), float("nan"), 1.0
    if (ox, oy) == (0, 0):
        region = (0, 0, w, h)
    else:
        region = (ox, oy, w - ox, h - oy) if aligned else (ox, oy, min(w, ox + crop), min(h, oy + crop))
    return AnnotatedMovie(
        tif=str(tif), csv=str(csv), points_xy=xy + np.array([ox, oy], dtype=float), region=region,
        offset=(int(ox), int(oy)), offset_score=float(score), shape=tuple(stack.shape), group=group,
        meta={"aligned": aligned, "empty": len(xy) == 0, "inside_crop": inside},
    )


def discover_sidecar_pairs(root: str | os.PathLike, exclude: Sequence[str] = ("Outputtest",)) -> List[Tuple[str, str]]:
    """All ``movie.tif`` + ``movie.csv`` pairs under ``root`` whose CSV has x px / y px columns."""
    pairs = []
    for csv in sorted(glob.glob(os.path.join(str(root), "**", "*.csv"), recursive=True)):
        if any(e in csv for e in exclude):
            continue
        stem = os.path.splitext(csv)[0]
        tif = next((stem + ext for ext in (".tif", ".tiff", ".TIF") if os.path.exists(stem + ext)), None)
        if tif and is_xy_sidecar(csv):
            pairs.append((tif, csv))
    return pairs


def movie_group(tif: str, root: str | os.PathLike) -> str:
    """Grouping key for train/test splits: the movie's folder relative to ``root``."""
    rel = os.path.relpath(os.path.dirname(tif), str(root))
    return rel.replace("\\", "/")


# --------------------------------------------------------------------------- npy patch datasets
_ALLOWED_GLOBALS = {
    ("numpy.core.multiarray", "_reconstruct"),
    ("numpy._core.multiarray", "_reconstruct"),
    ("numpy.core.multiarray", "scalar"),
    ("numpy._core.multiarray", "scalar"),
    ("numpy", "ndarray"),
    ("numpy", "dtype"),
    ("builtins", "list"),
    ("builtins", "tuple"),
    ("builtins", "dict"),
    ("builtins", "set"),
    ("builtins", "complex"),
    ("collections", "OrderedDict"),
    ("_codecs", "encode"),
}


class _SafeUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str):  # noqa: D401 - pickle hook
        if (module, name) in _ALLOWED_GLOBALS:
            return super().find_class(module, name)
        raise pickle.UnpicklingError(f"refusing to load {module}.{name} from a .npy file")


def safe_load_npy(path: str | os.PathLike):
    """Load a ``.npy`` file; object arrays are unpickled with numpy/builtin types only."""
    with open(path, "rb") as fh:
        version = np.lib.format.read_magic(fh)
        reader = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
        shape, fortran, dtype = reader(fh)
        if not dtype.hasobject:
            count = int(np.prod(shape)) if shape else 1
            arr = np.fromfile(fh, dtype=dtype, count=count)
            return arr.reshape(shape, order="F" if fortran else "C")
        return _SafeUnpickler(fh, encoding="latin1").load()


@dataclass
class PatchSample:
    """One annotated patch from a ``.npy`` training dataset."""

    image: np.ndarray  # (H, W) float32 (temporal mean if the patch had frames)
    points_xy: np.ndarray  # (N, 2) patch-local x, y
    source: str = ""
    split: int = 0
    origin: Optional[Tuple[int, int]] = None
    stack: Optional[np.ndarray] = None  # (T, H, W) when the patch kept its frames


def _is_coord_list(v) -> bool:
    if isinstance(v, np.ndarray):
        return v.ndim == 1 and (v.size == 0 or v.dtype.kind in "iuf")
    return isinstance(v, list) and all(isinstance(e, (int, float, np.integer, np.floating)) for e in v)


def decode_patch_record(record: Sequence, with_stack: bool = False) -> Optional[tuple]:
    """Decode one record into ``(image2d, points_xy, origin, source_name[, stack])``.

    The image is the first 2-D/3-D array (``(H, W, T)`` patches are averaged
    over T). Points are the first adjacent pair of equal-length numeric lists
    (x list, then y list); lists in ``[-P, -1]`` are offsets from the patch's
    far edge and are shifted by the patch size ``P``.
    """
    rec = list(record)
    img = next((v for v in rec if isinstance(v, np.ndarray) and v.ndim in (2, 3) and v.dtype != object), None)
    if img is None:
        return None
    image = np.asarray(img, dtype=np.float32)
    stack = None
    if image.ndim == 3:
        stack = np.moveaxis(image, -1, 0) if image.shape[-1] < image.shape[0] else image  # (T, H, W)
        image = stack.mean(axis=0)
    h, w = image.shape
    xs = ys = None
    for i in range(len(rec) - 1):
        a, b = rec[i], rec[i + 1]
        if isinstance(a, tuple) or isinstance(b, tuple):  # tuples hold the patch origin
            continue
        if _is_coord_list(a) and _is_coord_list(b) and len(a) == len(b):
            xs, ys = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
            break
    if xs is None:
        xs = ys = np.zeros(0)
    if xs.size and xs.max() < 0 and ys.max() < 0:
        xs, ys = xs + w, ys + h
    ok = (xs >= 0) & (ys >= 0) & (xs < w) & (ys < h)
    origin = next(
        (tuple(int(e) for e in v) for v in rec if isinstance(v, tuple) and len(v) == 2 and all(isinstance(e, (int, np.integer)) for e in v)),
        None,
    )
    source = next((v for v in rec if isinstance(v, str) and v.lower().endswith((".tif", ".tiff"))), "")
    pts = np.stack([xs[ok], ys[ok]], axis=1) if ok.any() else np.zeros((0, 2))
    if with_stack:
        return image, pts, origin, source, stack
    return image, pts, origin, source


def iter_patch_dataset(path: str | os.PathLike, max_records: Optional[int] = None) -> Iterator[PatchSample]:
    """Yield :class:`PatchSample` objects from a ``.npy`` dataset.

    Handles both layouts found in the old training data: an ``(N, k)`` object
    array of records, and a ``(3,)`` array of train/valid/test record lists.
    """
    obj = safe_load_npy(path)
    if isinstance(obj, np.ndarray) and obj.dtype == object and obj.ndim == 2:
        splits = [list(obj)]
    elif isinstance(obj, np.ndarray) and obj.dtype == object and obj.ndim == 1 and len(obj) and isinstance(obj[0], (list, np.ndarray)):
        splits = [list(s) for s in obj]
    else:
        raise ValueError(f"{path}: not a patch dataset")
    n = 0
    for split, records in enumerate(splits):
        for rec in records:
            out = decode_patch_record(rec, with_stack=True)
            if out is None:
                continue
            image, pts, origin, source, stack = out
            yield PatchSample(image=image, points_xy=pts, source=source or str(path), split=split, origin=origin,
                              stack=stack)
            n += 1
            if max_records and n >= max_records:
                return
