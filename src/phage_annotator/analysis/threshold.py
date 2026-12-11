"""Thresholding helpers for preview and masks (no Qt)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np

try:  # Optional dependencies
    from skimage import filters as sk_filters
    from skimage import morphology as sk_morph
except Exception:  # pragma: no cover - optional import
    sk_filters = None
    sk_morph = None

try:  # Optional dependency
    from scipy import ndimage as ndi
except Exception:  # pragma: no cover - optional import
    ndi = None


AUTO_METHODS = [
    "Otsu",
    "Yen",
    "Li",
    "Triangle",
    "IsoData",
    "Minimum",
    "Mean",
    "Moments",
    "RenyiEntropy",
    "Percentile",
    "Intermodes",
]


@dataclass(frozen=True)
class PostprocessOptions:
    """Post-processing parameters for binary masks."""

    min_area_px: int = 5
    fill_holes: bool = False
    open_radius_px: int = 1
    close_radius_px: int = 1
    invert: bool = False
    despeckle: bool = False
    watershed_split: bool = False


def compute_threshold(pixels: np.ndarray, method: str, *, background: str = "dark") -> float:
    """Compute a scalar threshold value for the given pixels."""
    data = np.asarray(pixels).astype(np.float32, copy=False)
    if data.size == 0:
        return float("nan")
    if background == "bright":
        max_val = float(np.max(data))
        data = max_val - data
    if method.lower() == "mean":
        return float(np.mean(data))
    if method.lower() == "manual":
        return float("nan")
    if sk_filters is None:
        if method.lower() == "otsu":
            return _otsu_threshold(data)
        return float("nan")
    fn = _skimage_threshold_fn(method)
    if fn is None:
        return float("nan")
    return float(fn(data))


def make_mask(
    image2d: np.ndarray,
    thr_low: float,
    thr_high: Optional[float] = None,
    invert: bool = False,
) -> np.ndarray:
    """Create a binary mask from a 2D image using low/high thresholds."""
    data = np.asarray(image2d)
    if thr_high is None or np.isnan(thr_high):
        mask = data >= thr_low
    else:
        mask = (data >= thr_low) & (data <= thr_high)
    if invert:
        mask = ~mask
    return mask


def postprocess_mask(mask: np.ndarray, opts: PostprocessOptions) -> np.ndarray:
    """Apply optional post-processing to a binary mask."""
    out = mask.astype(bool, copy=False)
    if opts.invert:
        out = ~out
    if opts.despeckle and opts.min_area_px > 0:
        out = remove_small_objects(out, opts.min_area_px)
    if opts.fill_holes:
        out = fill_holes(out)
    if opts.open_radius_px > 0:
        out = binary_open(out, opts.open_radius_px)
    if opts.close_radius_px > 0:
        out = binary_close(out, opts.close_radius_px)
    if opts.watershed_split:
        out = watershed_split(out)
    return out


def remove_small_objects(mask: np.ndarray, min_area: int) -> np.ndarray:
    """Remove connected components smaller than min_area."""
    if min_area <= 0:
        return mask
    if sk_morph is not None:
        return sk_morph.remove_small_objects(mask, min_size=min_area)
    if ndi is None:
        return mask
    labeled, num = ndi.label(mask)
    if num == 0:
        return mask
    counts = np.bincount(labeled.ravel())
    keep = counts >= min_area
    keep[0] = False
    return keep[labeled]


def fill_holes(mask: np.ndarray) -> np.ndarray:
    """Fill holes in a binary mask."""
    if sk_morph is not None:
        return sk_morph.remove_small_holes(mask, area_threshold=16)
    if ndi is None:
        return mask
    return ndi.binary_fill_holes(mask)


def binary_open(mask: np.ndarray, radius: int) -> np.ndarray:
    """Binary opening with a disk footprint."""
    if radius <= 0:
        return mask
    if sk_morph is not None:
        return sk_morph.binary_opening(mask, sk_morph.disk(radius))
    if ndi is None:
        return mask
    return ndi.binary_opening(mask, structure=_disk(radius))


def binary_close(mask: np.ndarray, radius: int) -> np.ndarray:
    """Binary closing with a disk footprint."""
    if radius <= 0:
        return mask
    if sk_morph is not None:
        return sk_morph.binary_closing(mask, sk_morph.disk(radius))
    if ndi is None:
        return mask
    return ndi.binary_closing(mask, structure=_disk(radius))


def smooth_image(image2d: np.ndarray, sigma: float) -> np.ndarray:
    """Gaussian smoothing for threshold preview."""
    if sigma <= 0:
        return image2d
    if ndi is not None:
        return ndi.gaussian_filter(image2d, sigma=float(sigma))
    return image2d


def watershed_split(mask: np.ndarray) -> np.ndarray:
    """Split touching blobs using distance-transform watershed."""
    if mask.size == 0:
        return mask
    if sk_filters is None or sk_morph is None:
        return mask
    dist = sk_morph.distance_transform_edt(mask)
    if dist.max() <= 0:
        return mask
    markers = sk_morph.label(dist > np.percentile(dist[dist > 0], 70))
    if markers.max() == 0:
        return mask
    try:
        from skimage.segmentation import watershed
    except Exception:
        return mask
    labels = watershed(-dist, markers, mask=mask)
    return labels > 0


_SKIMAGE_METHODS = {
    "otsu": "threshold_otsu",
    "yen": "threshold_yen",
    "li": "threshold_li",
    "triangle": "threshold_triangle",
    "isodata": "threshold_isodata",
    "minimum": "threshold_minimum",
    "mean": "threshold_mean",
}


def _skimage_threshold_fn(name: str):
    """Return the threshold function for ``name``.

    Methods are resolved lazily, one at a time: scikit-image has no Moments,
    RenyiEntropy, Percentile or Intermodes, and building the whole table eagerly
    (as earlier versions did) raised AttributeError for *every* method. The
    ImageJ methods missing from scikit-image are implemented here on a 256-bin
    histogram, following ImageJ's AutoThresholder.
    """
    key = str(name).lower()
    numpy_impl = {
        "moments": _moments_threshold,
        "renyientropy": _renyi_entropy_threshold,
        "percentile": _percentile_threshold,
        "intermodes": _intermodes_threshold,
    }
    if key in numpy_impl:
        return numpy_impl[key]
    if sk_filters is None:
        return _otsu_threshold if key == "otsu" else None
    attr = _SKIMAGE_METHODS.get(key)
    return getattr(sk_filters, attr, None) if attr else None


def _histogram(data: np.ndarray, bins: int = 256) -> tuple[np.ndarray, np.ndarray]:
    """256-bin histogram of finite values (ImageJ works on 8-bit histograms)."""
    vals = np.asarray(data, dtype=np.float64).ravel()
    vals = vals[np.isfinite(vals)]
    if vals.size == 0:
        return np.zeros(bins), np.linspace(0.0, 1.0, bins + 1)
    lo, hi = float(vals.min()), float(vals.max())
    if hi <= lo:
        hi = lo + 1.0
    hist, edges = np.histogram(vals, bins=bins, range=(lo, hi))
    return hist.astype(np.float64), edges


def _bin_value(edges: np.ndarray, idx: int) -> float:
    """Intensity at the upper edge of histogram bin ``idx`` (pixels > value are foreground)."""
    idx = int(np.clip(idx, 0, len(edges) - 2))
    return float(edges[idx + 1])


def _moments_threshold(data: np.ndarray) -> float:
    """Tsai's moment-preserving threshold (ImageJ "Moments")."""
    hist, edges = _histogram(data)
    total = hist.sum()
    if total <= 0:
        return float("nan")
    p = hist / total
    i = np.arange(len(p), dtype=np.float64)
    m1, m2, m3 = float((i * p).sum()), float((i**2 * p).sum()), float((i**3 * p).sum())
    cd = m2 - m1 * m1
    if cd == 0:
        return _bin_value(edges, int(round(m1)))
    c0 = (-m2 * m2 + m1 * m3) / cd
    c1 = (m1 * m2 - m3) / cd
    disc = c1 * c1 - 4.0 * c0
    if disc < 0:
        return _bin_value(edges, int(round(m1)))
    z0 = 0.5 * (-c1 - np.sqrt(disc))
    z1 = 0.5 * (-c1 + np.sqrt(disc))
    if z1 == z0:
        return _bin_value(edges, int(round(m1)))
    p0 = (z1 - m1) / (z1 - z0)  # fraction of object pixels below the threshold
    cum = np.cumsum(p)
    idx = int(np.argmax(cum >= p0)) if np.any(cum >= p0) else len(p) - 1
    return _bin_value(edges, idx)


def _maximum_entropy_index(p: np.ndarray, alpha: float) -> int:
    """Threshold index maximising the Renyi entropy of order ``alpha`` (alpha=1: Shannon)."""
    cum = np.cumsum(p)
    best, best_idx = -np.inf, 0
    for t in range(len(p) - 1):
        pb, pf = cum[t], 1.0 - cum[t]
        if pb <= 0 or pf <= 0:
            continue
        b = p[: t + 1] / pb
        f = p[t + 1 :] / pf
        b, f = b[b > 0], f[f > 0]
        if alpha == 1.0:
            h = -(b * np.log(b)).sum() - (f * np.log(f)).sum()
        else:
            h = (np.log((b**alpha).sum()) + np.log((f**alpha).sum())) / (1.0 - alpha)
        if h > best:
            best, best_idx = h, t
    return best_idx


def _renyi_entropy_threshold(data: np.ndarray) -> float:
    """Kapur-Sahoo-Wong Renyi entropy threshold (ImageJ "RenyiEntropy").

    ImageJ combines the thresholds for alpha = 0.5, 1 and 2, weighting them by
    their spread; the same rule is used here.
    """
    hist, edges = _histogram(data)
    total = hist.sum()
    if total <= 0:
        return float("nan")
    p = hist / total
    t = sorted([_maximum_entropy_index(p, 0.5), _maximum_entropy_index(p, 1.0), _maximum_entropy_index(p, 2.0)])
    t1, t2, t3 = t
    beta = (1, 2, 1) if abs(t1 - t2) <= 5 and abs(t2 - t3) <= 5 else (
        (0, 1, 3) if abs(t1 - t2) <= 5 else ((3, 1, 0) if abs(t2 - t3) <= 5 else (1, 2, 1))
    )
    omega = float(p[t3:].sum() - p[: t1 + 1].sum()) if t3 > t1 else 0.0
    idx = t1 * (p[t1] + 0.25 * omega * beta[0]) + 0.25 * t2 * omega * beta[1] + t3 * (1.0 - p[: t3 + 1].sum() + 0.25 * omega * beta[2])
    norm = (p[t1] + 0.25 * omega * beta[0]) + 0.25 * omega * beta[1] + (1.0 - p[: t3 + 1].sum() + 0.25 * omega * beta[2])
    return _bin_value(edges, int(round(idx / norm)) if norm > 0 else t2)


def _percentile_threshold(data: np.ndarray, fraction: float = 0.5) -> float:
    """ImageJ "Percentile": the threshold that puts ``fraction`` of pixels in the foreground."""
    vals = np.asarray(data, dtype=np.float64).ravel()
    vals = vals[np.isfinite(vals)]
    return float(np.percentile(vals, 100.0 * (1.0 - fraction))) if vals.size else float("nan")


def _intermodes_threshold(data: np.ndarray) -> float:
    """Prewitt-Mendelsohn intermodes (ImageJ "Intermodes").

    The histogram is smoothed with a 3-point mean until it has exactly two
    local maxima; the threshold is the midpoint of the two modes.
    """
    hist, edges = _histogram(data)
    h = hist.copy()
    for _ in range(10000):
        peaks = [i for i in range(1, len(h) - 1) if h[i - 1] < h[i] and h[i + 1] < h[i]]
        if len(peaks) <= 2:
            break
        padded = np.concatenate([[h[0]], h, [h[-1]]])
        h = (padded[:-2] + padded[1:-1] + padded[2:]) / 3.0
    else:
        return float("nan")
    if len(peaks) != 2:
        return float("nan")
    return _bin_value(edges, int(np.floor((peaks[0] + peaks[1]) / 2.0)))


def _otsu_threshold(data: np.ndarray) -> float:
    """Handle the otsu threshold helper flow."""
    hist, bin_edges = np.histogram(data.ravel(), bins=256)
    hist = hist.astype(np.float64)
    prob = hist / hist.sum()
    omega = np.cumsum(prob)
    mu = np.cumsum(prob * np.arange(len(hist)))
    mu_t = mu[-1]
    sigma_b = (mu_t * omega - mu) ** 2 / (omega * (1 - omega) + 1e-12)
    idx = int(np.argmax(sigma_b))
    return float(bin_edges[idx])


def _disk(radius: int) -> np.ndarray:
    """Handle the disk helper flow."""
    r = int(max(1, radius))
    y, x = np.ogrid[-r : r + 1, -r : r + 1]
    return (x * x + y * y) <= r * r
