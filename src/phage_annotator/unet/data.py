"""Pre-processing and training data for the thesis U-Net.

Normalisation (thesis section 4.1.1, checked against the original patch
datasets): within the central circular ROI (radius 300 px, centred in the
field of view) take the minimum and the 99.99th percentile of the whole
stack and rescale ``(I - min) / (p99.99 - min)``. No clipping.

Ground truth (section 4.1.3): a Gaussian (sigma = 2 px) of unit mass on every
annotated phage, so the map sums to the count.

Two training sources:

* the original patch datasets (``Dataset_*_Validfold_v_Testfold_t_crossfold.npy``),
  converted once into a compact bank (:func:`convert_crossfold`);
* movies with sidecar CSVs, stored as normalised crops in on-disk arrays
  (:func:`build_movie_store`) from which random 64 x 64 windows are cut.
"""

from __future__ import annotations

import gc
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import ndimage as ndi


@dataclass
class NormConfig:
    p_high: float = 99.99
    roi_radius: int = 300

    def to_dict(self) -> dict:
        return asdict(self)


def roi_geometry(shape_hw: Sequence[int], radius: float = 300) -> Tuple[float, float, float]:
    """Centre ``(cx, cy)`` and radius of the analysis circle: centred in the image, at most ``radius``."""
    h, w = int(shape_hw[0]), int(shape_hw[1])
    return w / 2.0, h / 2.0, float(min(radius, h / 2.0, w / 2.0))


def roi_mask(shape_hw: Sequence[int], cx: float, cy: float, r: float) -> np.ndarray:
    yy, xx = np.mgrid[: int(shape_hw[0]), : int(shape_hw[1])]
    return np.hypot(yy - cy, xx - cx) <= r


def normalization_bounds(stack: np.ndarray, radius: float = 300, p_high: float = 99.99,
                         roi: Optional[Tuple[float, float, float]] = None) -> Tuple[float, float]:
    """``(min, p_high percentile)`` of a ``(T, H, W)`` stack inside the analysis circle."""
    s = np.asarray(stack)
    if s.ndim == 2:
        s = s[None]
    cx, cy, r = roi if roi is not None else roi_geometry(s.shape[-2:], radius)
    vals = s[:, roi_mask(s.shape[-2:], cx, cy, r)]
    lo = float(vals.min())
    hi = float(np.percentile(vals, p_high))
    return lo, (hi if hi > lo else lo + 1.0)


def normalize_stack(stack: np.ndarray, radius: float = 300, p_high: float = 99.99,
                    roi: Optional[Tuple[float, float, float]] = None,
                    inplace: bool = False) -> Tuple[np.ndarray, Tuple[float, float]]:
    """Thesis image-level normalisation of a ``(T, H, W)`` stack; returns ``(normalised, (lo, hi))``.

    With ``inplace`` a float32 input is overwritten instead of copied.
    """
    s = np.asarray(stack, np.float32)
    if s.ndim == 2:
        s = s[None]
    lo, hi = normalization_bounds(s, radius, p_high, roi)
    if not inplace or s is not stack:
        s = s.copy() if s is stack else s
    s -= lo
    s /= hi - lo
    return s, (lo, hi)


# --------------------------------------------------------------------------- local signal-to-noise normalisation
#: defaults of the ``local_snr`` input normalisation (stored in the model config so inference matches training)
LOCAL_SNR_DEFAULTS = {"method": "local_snr", "bg_size": 31, "scale": 10.0, "clip": 30.0, "roi_radius": 300}


def local_background(img: np.ndarray, size: int = 31) -> np.ndarray:
    """Slowly varying background of a 2-D image: median over ``size`` px (computed at half resolution), smoothed.

    Diffraction-limited spots (a few px wide) occupy a small fraction of any ``size`` x ``size`` box, so the
    median follows the illumination profile and the surface background, not the phages.
    """
    a = np.asarray(img, np.float32)
    h, w = a.shape
    f = 2 if min(h, w) >= 64 else 1
    hh, ww = (h // f) * f, (w // f) * f
    small = a[:hh, :ww].reshape(hh // f, f, ww // f, f).mean(axis=(1, 3)) if f > 1 else a
    k = max(3, int(round(size / f)) | 1)
    bg = ndi.median_filter(small, size=k, mode="reflect")
    bg = ndi.gaussian_filter(bg, max(1.0, k / 6.0), mode="reflect")
    if f > 1:
        bg = ndi.zoom(bg, (h / bg.shape[0], w / bg.shape[1]), order=1, mode="nearest")
        bg = bg[:h, :w]
        if bg.shape != a.shape:  # zoom rounding
            bg = np.pad(bg, ((0, h - bg.shape[0]), (0, w - bg.shape[1])), mode="edge")
    return bg.astype(np.float32)


def robust_noise(residual: np.ndarray, mask: Optional[np.ndarray] = None) -> float:
    """Gaussian-equivalent noise of a background-subtracted image: 1.4826 x median absolute deviation."""
    v = np.asarray(residual, np.float32)
    v = v[mask] if mask is not None and mask.any() else v.ravel()
    v = v[np.isfinite(v)]
    if not v.size:
        return 1.0
    s = 1.4826 * float(np.median(np.abs(v - np.median(v))))
    return s if s > 0 else float(np.std(v)) or 1.0


def local_snr(img: np.ndarray, mask: Optional[np.ndarray] = None, bg_size: int = 31, scale: float = 10.0,
              clip: float = 30.0, noise: Optional[float] = None) -> np.ndarray:
    """``(I - B) / (scale * noise)``: each pixel in units of ``scale`` x the background noise.

    Invariant to the camera offset and gain, the dye brightness and the illumination profile; a few very bright
    objects (aggregates, dust) no longer rescale the rest of the image as the thesis p99.99 normalisation does.
    Values are clipped at ``clip`` (i.e. ``clip * scale`` sigma). ``noise`` overrides the estimate (e.g. a value
    pooled over several patches of one movie).
    """
    a = np.asarray(img, np.float32)
    r = a - local_background(a, bg_size)
    s = float(noise) if noise is not None else robust_noise(r, mask)
    out = r / (float(scale) * max(s, 1e-12))
    if clip:
        np.clip(out, -float(clip), float(clip), out=out)
    return out.astype(np.float32)


def density_map(points_xy: np.ndarray, shape_hw: Sequence[int], sigma: float = 2.0) -> np.ndarray:
    """Unit-mass Gaussians at the (rounded) points; sums to the number of points inside the image."""
    h, w = int(shape_hw[0]), int(shape_hw[1])
    d = np.zeros((h, w), np.float32)
    p = np.asarray(points_xy, float).reshape(-1, 2)
    if len(p):
        x = np.rint(p[:, 0]).astype(int)
        y = np.rint(p[:, 1]).astype(int)
        ok = (x >= 0) & (y >= 0) & (x < w) & (y < h)
        np.add.at(d, (y[ok], x[ok]), 1.0)
    return ndi.gaussian_filter(d, sigma, mode="constant").astype(np.float32)


def resample_frames(stack: np.ndarray, frames: int) -> np.ndarray:
    """Exactly ``frames`` frames: evenly spaced picks (or repeats) along time."""
    t = stack.shape[0]
    if t == frames:
        return stack
    idx = np.round(np.linspace(0, t - 1, frames)).astype(int)
    return stack[idx]


# --------------------------------------------------------------------------- thesis patch bank
def convert_crossfold(src_dir: str, out_dir: str, prefix: str = "Dataset_percentile_negposdata",
                      pairs: Sequence[Tuple[int, int]] = ((1, 0), (2, 1), (3, 2), (4, 3), (0, 4))) -> dict:
    """Merge the crossfold ``.npy`` files into ``X.npy`` (N, T, 64, 64) float16, ``D.npy`` and ``bank.json``.

    Every patch is stored once (keyed by source movie and patch centre); each
    ``(valid, test)`` pair keeps its train/valid/test index lists.
    """
    from phage_annotator.spotnet.data import safe_load_npy

    os.makedirs(out_dir, exist_ok=True)
    X, D, meta, key2i, splits = [], [], [], {}, {}
    for v, t in pairs:
        fn = os.path.join(src_dir, f"{prefix}_Validfold_{v}_Testfold_{t}_crossfold.npy")
        if not os.path.exists(fn):
            continue
        obj = safe_load_npy(fn)
        idx = []
        for s in obj:
            ii = []
            for r in s:
                cx, cy = int(r[8][0]), int(r[8][1])
                k = (r[9], cx, cy)
                if k not in key2i:
                    key2i[k] = len(meta)
                    X.append(np.ascontiguousarray(np.asarray(r[0], np.float32).transpose(2, 0, 1)).astype(np.float16))
                    D.append(np.asarray(r[1], np.float32))
                    xs, ys = np.asarray(r[6], float), np.asarray(r[7], float)
                    xs, ys = np.where(xs < 0, xs + 64, xs), np.where(ys < 0, ys + 64, ys)
                    meta.append(dict(file=r[9], cond=r[10], ab_nM=float(r[3]), ag_nM=float(r[4]), t_s=float(r[5]),
                                     count=float(r[2]), cx=cx, cy=cy, xs=xs.tolist(), ys=ys.tolist()))
                ii.append(key2i[k])
            idx.append(ii)
        splits[f"v{v}_t{t}"] = idx
        del obj
        gc.collect()
    if not meta:
        raise FileNotFoundError(f"no {prefix}_Validfold_*_Testfold_*_crossfold.npy files in {src_dir}")
    np.save(os.path.join(out_dir, "X.npy"), np.stack(X))
    np.save(os.path.join(out_dir, "D.npy"), np.stack(D))
    bank = dict(meta=meta, splits=splits, source=src_dir, prefix=prefix)
    with open(os.path.join(out_dir, "bank.json"), "w") as fh:
        json.dump(bank, fh)
    return bank


@dataclass
class PatchBank:
    X: np.ndarray  # (N, T, 64, 64) float16
    D: np.ndarray  # (N, 64, 64) float32
    meta: List[dict]
    splits: Dict[str, List[List[int]]]

    @classmethod
    def load(cls, folder: str, mmap: bool = True) -> "PatchBank":
        with open(os.path.join(folder, "bank.json")) as fh:
            b = json.load(fh)
        mm = "r" if mmap else None
        return cls(np.load(os.path.join(folder, "X.npy"), mmap_mode=mm), np.load(os.path.join(folder, "D.npy"), mmap_mode=mm),
                   b["meta"], b["splits"])


# --------------------------------------------------------------------------- annotated movies
@dataclass
class MovieStore:
    """Normalised annotated regions of movies: ``S`` (N, T, P, P) float16 and ``G`` (N, P, P) density."""

    S: np.ndarray
    G: np.ndarray
    movies: List[dict]

    @classmethod
    def load(cls, folder: str) -> "MovieStore":
        with open(os.path.join(folder, "movies.json")) as fh:
            movies = json.load(fh)
        return cls(np.load(os.path.join(folder, "S.npy"), mmap_mode="r"), np.load(os.path.join(folder, "G.npy"), mmap_mode="r"),
                   movies)

    def roi_count(self, i: int) -> int:
        """Clicks inside the analysis circle of movie ``i``."""
        m = self.movies[i]
        p = np.asarray(m["points"], float).reshape(-1, 2)
        if not len(p):
            return 0
        return int((np.hypot(p[:, 0] - m["roi"][0], p[:, 1] - m["roi"][1]) <= m["roi"][2]).sum())


def _retry(fn, attempts: int = 6, wait: float = 10.0):
    """Call ``fn`` again after a pause when the machine is short of memory."""
    import time

    for k in range(attempts):
        try:
            return fn()
        except MemoryError:
            gc.collect()
            if k == attempts - 1:
                raise
            time.sleep(wait)


def build_movie_store(pairs: Sequence[Tuple[str, str]], out_dir: str, root: str, *, size: int = 600, frames: int = 20,
                      sigma: float = 2.0, norm: NormConfig = NormConfig(), include_empty: bool = True,
                      log=print) -> MovieStore:
    """Normalise each annotated movie and keep its annotated region (padded to ``size`` x ``size``).

    Movies whose click offset cannot be recovered (``aligned`` false) are skipped,
    as in the spot-classifier training. Empty annotation files are kept (as zero
    counts on the centred crop) when ``include_empty``: on no-antigen controls
    they are real zeros and teach the counter to ignore background.

    Resumable: each movie is written to ``parts/`` as soon as it is done and a
    restart skips movies already processed; the parts are merged at the end.
    """
    from phage_annotator.spotnet import data as SD

    parts = os.path.join(out_dir, "parts")
    os.makedirs(parts, exist_ok=True)
    prog_path = os.path.join(parts, "progress.json")
    prog = json.load(open(prog_path)) if os.path.exists(prog_path) else {"done": {}, "movies": []}
    for n_pair, (tif, csv) in enumerate(pairs):
        key = f"{tif}|{csv}"
        if key in prog["done"]:
            continue

        def _one():
            stack = SD.load_stack(tif)
            mv = SD.annotate_movie(tif, csv, stack=stack, group=SD.movie_group(tif, root))
            if not mv.meta.get("aligned", False):
                return "clicks not aligned with the movie"
            if mv.meta.get("empty") and not include_empty:
                return "empty annotation"
            lo, hi = normalization_bounds(stack, norm.roi_radius, norm.p_high)
            x0, y0, x1, y1 = (int(v) for v in mv.region)
            H, W = stack.shape[-2:]
            x0, y0 = max(0, min(x0, W)), max(0, min(y0, H))
            x1, y1 = min(x1, x0 + size, W), min(y1, y0 + size, H)
            h, w = y1 - y0, x1 - x0
            if h < 64 or w < 64:
                return f"annotated region {w}x{h} smaller than a patch"
            idx = np.round(np.linspace(0, stack.shape[0] - 1, frames)).astype(int) if stack.shape[0] != frames else np.arange(frames)
            crop = np.zeros((frames, size, size), np.float16)
            for k, fi in enumerate(idx):  # frame by frame: small allocations only
                crop[k, :h, :w] = ((stack[fi, y0:y1, x0:x1] - lo) / (hi - lo)).astype(np.float16)
            pts = mv.points_xy - np.array([x0, y0], float)
            g = np.zeros((size, size), np.float32)
            g[:h, :w] = density_map(pts, (h, w), sigma)
            cx, cy, r = roi_geometry(stack.shape[-2:], norm.roi_radius)
            meta = dict(tif=str(tif), csv=str(csv), name=Path(tif).name, group=mv.group, region=[x0, y0, x1, y1],
                        valid_hw=[h, w], points=pts.tolist(), roi=[cx - x0, cy - y0, r], lo=lo, hi=hi,
                        frames_raw=int(stack.shape[0]), shape=list(stack.shape), empty=bool(mv.meta.get("empty")))
            del stack
            return crop, g, meta

        try:
            out = _retry(_one)
        except Exception as exc:  # unreadable movie / CSV, or memory never freed
            out = f"{type(exc).__name__}: {exc}"
        if isinstance(out, str):
            log(f"skip {Path(tif).name}: {out}")
            prog["done"][key] = None
        else:
            crop, g, meta = out
            k = len(prog["movies"])
            np.save(os.path.join(parts, f"S_{k:04d}.npy"), crop)
            np.save(os.path.join(parts, f"G_{k:04d}.npy"), g)
            prog["movies"].append(meta)
            prog["done"][key] = k
            log(f"{k + 1} stored ({n_pair + 1}/{len(pairs)}) {meta['group']} | {meta['name']}: {len(meta['points'])} clicks")
        with open(prog_path + ".tmp", "w") as fh:
            json.dump(prog, fh)
        os.replace(prog_path + ".tmp", prog_path)
        gc.collect()
    movies = prog["movies"]
    n = len(movies)
    S = np.lib.format.open_memmap(os.path.join(out_dir, "S.npy"), "w+", np.float16, (n, frames, size, size))
    G = np.lib.format.open_memmap(os.path.join(out_dir, "G.npy"), "w+", np.float32, (n, size, size))
    for i in range(n):
        S[i] = np.load(os.path.join(parts, f"S_{i:04d}.npy"), mmap_mode="r")
        G[i] = np.load(os.path.join(parts, f"G_{i:04d}.npy"), mmap_mode="r")
    S.flush(); G.flush()
    del S, G
    gc.collect()
    with open(os.path.join(out_dir, "movies.json"), "w") as fh:
        json.dump(movies, fh)
    return MovieStore.load(out_dir)


def window_positions(m: dict, patch: int = 64, inside_roi: bool = True) -> np.ndarray:
    """Top-left corners ``(y, x)`` of every ``patch`` window in the valid region (optionally fully inside the circle)."""
    h, w = m["valid_hw"]
    ys, xs = np.mgrid[: h - patch + 1, : w - patch + 1]
    ys, xs = ys.ravel(), xs.ravel()
    if inside_roi:
        cx, cy, r = m["roi"]
        far = np.maximum(np.hypot(ys - cy, xs - cx), np.hypot(ys + patch - cy, xs - cx))
        far = np.maximum(far, np.maximum(np.hypot(ys - cy, xs + patch - cx), np.hypot(ys + patch - cy, xs + patch - cx)))
        keep = far <= r + 1
        if keep.any():
            ys, xs = ys[keep], xs[keep]
    return np.stack([ys, xs], axis=1)
