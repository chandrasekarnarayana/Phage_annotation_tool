"""Physics-based phage quantification in a user ROI: photobleaching correction, 2-D ALS background,
PSF-matched spot detection and single-phage-brightness (intensity) counting.

Pipeline for one movie ``(T, H, W)``
------------------------------------
1. **Camera offset** ``b0`` (dark level, counts) is subtracted from every frame.
2. **Photobleaching**: the ROI signal ``s_t = mean_ROI(I_t) - b0`` is fitted with ``s_0 exp(-k t)`` (frames).
   When the decay over the movie is significant (default > 2 % and > 3 standard errors) every frame is
   rescaled to frame 0: ``I_t <- I_t * exp(+k t)``. The temporal mean of the corrected stack is used below.
3. **2-D ALS background** (asymmetric least squares, Eilers' 2-D Whittaker smoother with asymmetric weights)
   on a block-percentile down-sampled copy of the mean image; the baseline runs *under* the phage spots and
   follows the illumination / auto-fluorescence profile. It is up-sampled back to full resolution.
4. **Spots**: the background-corrected image is filtered with a Gaussian matched to the PSF; local maxima above
   ``k_snr`` x the filtered noise are candidates. Each spot gets an aperture photometry intensity (local annulus
   background removed), a peak SNR and a second-moment width.
5. **Counting**
   * ``spot_count``: spots inside the ROI (resolved regime);
   * ``intensity_count``: ``sum_ROI(I - B) / (I1 * F(x, y))`` - the integrated fluorescence divided by the
     brightness of one phage ``I1`` (calibrated from isolated spots imaged with the same settings) corrected by
     the relative illumination ``F`` (flat field). This stays valid when spots overlap (dense regime).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import ndimage as ndi

PIXEL_UM = 0.069


# --------------------------------------------------------------------------- ROI geometry
@dataclass
class ROI:
    """``square``: top-left ``(x, y)`` and size ``(w, h)``; ``circle``: bounding box of the same, radius ``w / 2``."""

    x: float
    y: float
    w: float
    h: float
    shape: str = "square"

    def mask(self, shape_hw: Sequence[int]) -> np.ndarray:
        H, W = int(shape_hw[0]), int(shape_hw[1])
        yy, xx = np.mgrid[:H, :W]
        if self.shape == "circle":
            cx, cy, r = self.x + self.w / 2.0, self.y + self.h / 2.0, self.w / 2.0
            return (xx + 0.5 - cx) ** 2 + (yy + 0.5 - cy) ** 2 <= r * r
        x0, y0 = int(round(self.x)), int(round(self.y))
        m = np.zeros((H, W), bool)
        m[max(0, y0): y0 + int(round(self.h)), max(0, x0): x0 + int(round(self.w))] = True
        return m

    def box(self, pad: int = 0, shape_hw: Optional[Sequence[int]] = None) -> Tuple[int, int, int, int]:
        x0, y0 = int(np.floor(self.x)) - pad, int(np.floor(self.y)) - pad
        x1, y1 = int(np.ceil(self.x + self.w)) + pad, int(np.ceil(self.y + self.h)) + pad
        if shape_hw is not None:
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(int(shape_hw[1]), x1), min(int(shape_hw[0]), y1)
        return x0, y0, x1, y1


# --------------------------------------------------------------------------- photobleaching
def bleaching_fit(signal: np.ndarray) -> Dict[str, float]:
    """Fit ``s_t = s0 exp(-k t)`` (t in frames) by weighted log-linear least squares.

    Returns ``k`` (per frame), its standard error, the fractional decay over the movie and ``s0``.
    """
    s = np.asarray(signal, float)
    t = np.arange(len(s), dtype=float)
    ok = s > 0
    if ok.sum() < 3:
        return {"k": 0.0, "k_se": np.inf, "decay": 0.0, "s0": float(s[0]) if len(s) else 0.0}
    tt, ls = t[ok], np.log(s[ok])
    A = np.vstack([np.ones_like(tt), -tt]).T
    coef, res, *_ = np.linalg.lstsq(A, ls, rcond=None)
    resid = ls - A @ coef
    dof = max(1, len(tt) - 2)
    cov = np.linalg.pinv(A.T @ A) * float(resid @ resid) / dof
    k, k_se = float(coef[1]), float(np.sqrt(max(cov[1, 1], 0)))
    return {"k": k, "k_se": k_se, "decay": float(1 - np.exp(-k * (len(s) - 1))), "s0": float(np.exp(coef[0]))}


def bleach_correct(stack: np.ndarray, roi_mask: np.ndarray, offset: float, min_decay: float = 0.02,
                   min_sigma: float = 3.0) -> Tuple[np.ndarray, Dict[str, float]]:
    """Offset-subtracted stack, rescaled to frame 0 when bleaching is significant. Returns ``(stack, info)``."""
    s = np.asarray(stack, np.float32) - np.float32(offset)
    sig = s[:, roi_mask].mean(axis=1)
    fit = bleaching_fit(sig)
    fit["signal"] = sig.tolist()
    apply = fit["k"] > 0 and fit["decay"] >= min_decay and fit["k"] >= min_sigma * fit["k_se"]
    fit["applied"] = bool(apply)
    if apply:
        g = np.exp(fit["k"] * np.arange(len(s), dtype=np.float32)).astype(np.float32)
        s *= g[:, None, None]
    return s, fit


# --------------------------------------------------------------------------- 2-D asymmetric least squares
def _second_diff(n: int):
    import scipy.sparse as sp

    return sp.diags([1.0, -2.0, 1.0], [0, 1, 2], shape=(max(n - 2, 1), n), format="csr")


def als_background_2d(img: np.ndarray, lam: float = 30.0, p: float = 0.02, n_iter: int = 12, down: int = 8,
                      block_q: float = 30.0) -> np.ndarray:
    """2-D asymmetric least-squares baseline (Eilers & Boelens; 2-D Whittaker smoother).

    The image is reduced to ``down`` x ``down`` blocks (their ``block_q`` percentile, which already discounts spots),
    then ``z`` minimises ``sum w (y - z)^2 + lam (|D_x z|^2 + |D_y z|^2)`` with weights ``p`` where ``y > z``
    (signal: phages) and ``1 - p`` where ``y <= z``; iterated. The baseline is up-sampled (cubic) to full size.
    """
    import scipy.sparse as sp
    from scipy.sparse.linalg import spsolve

    a = np.asarray(img, np.float64)
    H, W = a.shape
    d = max(1, int(down))
    hh, ww = int(np.ceil(H / d)), int(np.ceil(W / d))
    pad = np.pad(a, ((0, hh * d - H), (0, ww * d - W)), mode="reflect")
    y = np.percentile(pad.reshape(hh, d, ww, d).transpose(0, 2, 1, 3).reshape(hh, ww, d * d), block_q, axis=2).ravel()
    Dh, Dw = _second_diff(hh), _second_diff(ww)
    P = lam * (sp.kron(sp.identity(hh), Dw.T @ Dw) + sp.kron(Dh.T @ Dh, sp.identity(ww))).tocsc()
    from scipy.sparse.linalg import cg

    w = np.ones_like(y)
    z = y.copy()
    for _ in range(int(n_iter)):
        Wm = sp.diags(w, 0, format="csr")
        A = (Wm + P).tocsr()
        M = sp.diags(1.0 / A.diagonal(), 0)
        try:  # memory-light conjugate gradient (A is symmetric positive definite), warm-started
            z_new, info = cg(A, w * y, x0=z, rtol=1e-8, maxiter=5000, M=M)
        except TypeError:  # scipy < 1.12
            z_new, info = cg(A, w * y, x0=z, tol=1e-8, maxiter=5000, M=M)
        z = z_new if info == 0 else spsolve(A.tocsc(), w * y)
        w_new = np.where(y > z, p, 1.0 - p)
        if np.array_equal(w_new, w):
            break
        w = w_new
    zs = z.reshape(hh, ww)
    # cell centres -> pixel grid
    yy = (np.arange(H) + 0.5) / d - 0.5
    xx = (np.arange(W) + 0.5) / d - 0.5
    gy, gx = np.meshgrid(np.clip(yy, 0, hh - 1), np.clip(xx, 0, ww - 1), indexing="ij")
    return ndi.map_coordinates(zs, [gy, gx], order=3, mode="nearest").astype(np.float32)


# --------------------------------------------------------------------------- spots
@dataclass
class Spots:
    xy: np.ndarray  # (N, 2) x, y (px, sub-pixel centroid)
    peak_snr: np.ndarray  # matched-filter SNR at the maximum
    intensity: np.ndarray  # aperture photometry (counts * px) above the local annulus
    width: np.ndarray  # RMS radius (px)
    noise: float  # sigma of the background-corrected mean image (counts)

    def select(self, keep: np.ndarray) -> "Spots":
        return Spots(self.xy[keep], self.peak_snr[keep], self.intensity[keep], self.width[keep], self.noise)

    def __len__(self) -> int:
        return len(self.xy)


def robust_sigma(v: np.ndarray) -> float:
    v = np.asarray(v, float).ravel()
    v = v[np.isfinite(v)]
    if not v.size:
        return 1.0
    s = 1.4826 * float(np.median(np.abs(v - np.median(v))))
    return s if s > 0 else (float(np.std(v)) or 1.0)


def detect_spots(corr: np.ndarray, region: Optional[np.ndarray] = None, psf_sigma: float = 1.5, k_snr: float = 5.0,
                 min_distance: int = 3, ap_r: int = 3, ann: Tuple[int, int] = (5, 8)) -> Spots:
    """PSF-matched local maxima of a background-corrected image; photometry for each.

    ``region`` limits where maxima are kept and where the noise is measured.
    """
    a = np.asarray(corr, np.float32)
    f = ndi.gaussian_filter(a, psf_sigma)
    reg = region if region is not None else np.ones(a.shape, bool)
    # noise of the matched filter output, measured where there is little signal (robust)
    nf = robust_sigma(f[reg])
    na = robust_sigma(a[reg])
    mx = ndi.maximum_filter(f, size=2 * min_distance + 1, mode="nearest")
    cand = (f == mx) & (f > k_snr * nf) & reg
    ys, xs = np.nonzero(cand)
    H, W = a.shape
    R = ann[1]
    yy, xx = np.mgrid[-R: R + 1, -R: R + 1]
    rr = np.hypot(yy, xx)
    ap, an = rr <= ap_r, (rr >= ann[0]) & (rr <= ann[1])
    out_xy, snr, inten, wid = [], [], [], []
    pa = np.pad(a, R, mode="reflect")
    for y, x in zip(ys, xs):
        win = pa[y: y + 2 * R + 1, x: x + 2 * R + 1]
        bg = float(np.median(win[an]))
        v = win - bg
        I = float(v[ap].sum())
        vp = np.clip(v * ap, 0, None)
        tot = vp.sum()
        if tot <= 0:
            continue
        cy = float((vp * yy).sum() / tot)
        cx = float((vp * xx).sum() / tot)
        w2 = float((vp * ((yy - cy) ** 2 + (xx - cx) ** 2)).sum() / tot)
        out_xy.append((x + cx, y + cy))
        snr.append(float(f[y, x] / nf))
        inten.append(I)
        wid.append(np.sqrt(max(w2, 0) / 2.0))
    n = len(out_xy)
    return Spots(np.asarray(out_xy, float).reshape(n, 2), np.asarray(snr), np.asarray(inten), np.asarray(wid), na)


# --------------------------------------------------------------------------- per-movie result
@dataclass
class MovieQuant:
    path: str
    roi: ROI
    roi_area_px: float
    offset: float
    bleach: dict
    mean_raw_roi: float  # mean raw intensity in the ROI (as in the CSV)
    bg_roi: float  # mean ALS background (offset-subtracted) in the ROI
    noise: float
    signal_sum: float  # sum over ROI of (bleach-corrected mean - ALS background), counts*px
    flat_roi: float  # mean relative illumination in the ROI
    spots_roi: int
    spots_all: int
    spot_I_median: float
    occupancy: float  # fraction of ROI pixels above 3 sigma (corrected image)
    info: dict = field(default_factory=dict)

    def to_row(self) -> dict:
        d = asdict(self)
        d.pop("roi"); d.pop("bleach"); d.pop("info")
        d.update({f"roi_{k}": v for k, v in asdict(self.roi).items()})
        d.update({"bleach_decay": self.bleach.get("decay"), "bleach_k_per_frame": self.bleach.get("k"),
                  "bleach_applied": self.bleach.get("applied")})
        return d
