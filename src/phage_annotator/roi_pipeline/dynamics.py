"""Stage 4a: frame-by-frame measurements of every movie for the crowding and dynamics analysis.

For each sheet row the raw movie is read once and the following is cached in ``<work>/dynamics/<row>.npz``:

* frame traces: whole-field and ROI mean per frame (bleaching), empty-aperture noise per frame;
* pixel temporal statistics (after removing the global bleaching trend): binned photon-transfer points (mean vs
  variance) for background pixels and for ROI pixels, lag-1..5 temporal autocorrelation of pixel fluctuations
  (shot noise is white, so a positive lag-1 correlation means slower intensity changes: wobble or exchange);
  the ROI-summed trace (number fluctuations of bound phages);
* per-spot traces: aperture photometry (r = 3 px, local annulus) and Gaussian-weighted sub-pixel centroids in every
  frame for the spots of the temporal-mean image (landing, departure, mobility, intensity fluctuations);
* spatial autocorrelation (image correlation spectroscopy, ICS) of the high-passed temporal-mean image in the ROI and
  in the central 600 x 600 px of the field: the zero-lag amplitude gives the number of independent emitters per
  PSF area without using the single-phage brightness.

    python -m phage_annotator.roi_pipeline dynamics SHEET.csv --root RAW --work WORK [--rows 1,2,3]
"""

from __future__ import annotations

import argparse
import gc
import json
import os
import sys
import time

import numpy as np
from scipy import ndimage as ndi

OFFSET = 100.0
HP_SIGMA = 8.0  # px, high-pass for ICS
ACF_HALF = 12  # px, half-size of the stored 2-D autocorrelation
CENTRE = 600  # px, side of the central region for whole-field ICS
MAX_TRACK = 8000
PATCH = 5  # half-size of the per-spot patch (11 x 11)


def acf2d(img: np.ndarray, half: int = ACF_HALF) -> np.ndarray:
    """Unbiased 2-D autocovariance (lags -half..half) of a zero-mean image, by FFT with overlap normalisation."""
    a = np.asarray(img, np.float64)
    a = a - a.mean()
    H, W = a.shape
    sh = (2 * H, 2 * W)
    F = np.fft.rfft2(a, sh)
    c = np.fft.irfft2(F * np.conj(F), sh)
    one = np.fft.rfft2(np.ones_like(a), sh)
    n = np.fft.irfft2(one * np.conj(one), sh)
    c = np.fft.fftshift(c)
    n = np.fft.fftshift(n)
    cy, cx = H, W
    sl = (slice(cy - half, cy + half + 1), slice(cx - half, cx + half + 1))
    return (c[sl] / np.maximum(n[sl], 1)).astype(np.float32)


def ptc_bins(m: np.ndarray, v: np.ndarray, nb: int = 25):
    if m.size < 500:
        return np.zeros(0, np.float32), np.zeros(0, np.float32), np.zeros(0, np.int32)
    q = np.quantile(m, np.linspace(0.02, 0.98, nb + 1))
    bx, by, bn = [], [], []
    for a, b in zip(q[:-1], q[1:]):
        s = (m >= a) & (m < b)
        if s.sum() >= 100:
            bx.append(np.median(m[s]))
            by.append(np.median(v[s]) / (1 - 2 / (9 * 19)) ** 3)  # median of a chi2(19)/19 -> mean (Wilson-Hilferty)
            bn.append(int(s.sum()))
    return np.asarray(bx, np.float32), np.asarray(by, np.float32), np.asarray(bn, np.int32)


def lag_corr(F: np.ndarray, maxlag: int = 5) -> np.ndarray:
    """Mean temporal autocorrelation of pixel fluctuations F (T, n) at lags 1..maxlag (per-pixel linear trend removed)."""
    T = F.shape[0]
    t = np.arange(T, dtype=np.float64) - (T - 1) / 2
    F = F - F.mean(0)
    F = F - np.outer(t, (t @ F) / (t @ t))
    den = (F * F).sum(0)
    ok = den > 0
    out = []
    for L in range(1, maxlag + 1):
        num = (F[:-L] * F[L:]).sum(0)
        out.append(float(np.mean(num[ok] / den[ok]) * T / (T - L)))
    return np.asarray(out, np.float32)


def track_patches(sn: np.ndarray, bg: np.ndarray, xy: np.ndarray):
    """Per-frame aperture photometry and Gaussian-weighted centroids at fixed reference positions."""
    T, H, W = sn.shape
    R = PATCH
    dy, dx = np.mgrid[-R: R + 1, -R: R + 1]
    rr = np.hypot(dy, dx)
    ap, an = rr <= 3, (rr >= 4) & (rr <= 5.5)
    ix = np.rint(xy[:, 0]).astype(int)
    iy = np.rint(xy[:, 1]).astype(int)
    N = len(xy)
    I = np.zeros((T, N), np.float32)
    B = np.zeros((T, N), np.float32)
    X = np.zeros((T, N), np.float32)
    Y = np.zeros((T, N), np.float32)
    YY, XX = iy[:, None, None] + dy[None], ix[:, None, None] + dx[None]
    for t in range(T):
        P = sn[t][YY, XX] - bg[YY, XX]  # (N, 11, 11)
        b = np.median(P[:, an], axis=1)
        V = P - b[:, None, None]
        I[t] = (V * ap).sum(axis=(1, 2))
        B[t] = b
        cx = (xy[:, 0] - ix).astype(np.float64)
        cy = (xy[:, 1] - iy).astype(np.float64)
        Vp = np.clip(V, 0, None)
        for _ in range(3):
            w = np.exp(-((dx[None] - cx[:, None, None]) ** 2 + (dy[None] - cy[:, None, None]) ** 2) / (2 * 1.5 ** 2)) * Vp
            s = w.sum(axis=(1, 2))
            s = np.where(s > 0, s, 1)
            cx = np.clip((w * dx[None]).sum(axis=(1, 2)) / s, -2.5, 2.5)
            cy = np.clip((w * dy[None]).sum(axis=(1, 2)) / s, -2.5, 2.5)
        X[t] = ix + cx
        Y[t] = iy + cy
    return I, B, X, Y


def empty_aperture_noise(sn: np.ndarray, bg: np.ndarray, free: np.ndarray, n: int = 1500, seed: int = 0) -> np.ndarray:
    T, H, W = sn.shape
    ys, xs = np.nonzero(free[8:-8, 8:-8])
    if len(ys) < 50:
        return np.full(T, np.nan, np.float32)
    rng = np.random.default_rng(seed)
    k = rng.choice(len(ys), size=min(n, len(ys)), replace=False)
    xy = np.stack([xs[k] + 8, ys[k] + 8], axis=1).astype(np.float64)
    I, _, _, _ = track_patches(sn, bg, xy)
    return np.asarray([1.4826 * np.median(np.abs(I[t] - np.median(I[t]))) for t in range(T)], np.float32)


def dynamics(row: dict, root: str, out_dir: str) -> str:
    import tifffile

    from phage_annotator.analysis.roi_quant import ROI, als_background_2d, detect_spots

    key = int(row["row"])
    out = os.path.join(out_dir, f"{key:04d}.npz")
    if os.path.exists(out):
        return f"{key}: cached"
    t0 = time.time()
    sn = tifffile.imread(os.path.join(root, row["Location"])).astype(np.float32)
    if sn.ndim == 2:
        sn = sn[None]
    sn -= OFFSET
    T, H, W = sn.shape
    roi = ROI(float(row["roi_x"]), float(row["roi_y"]), float(row["roi_w"]), float(row["roi_h"]), str(row["roi_shape"]))
    mask = roi.mask((H, W))
    field_trace = sn.reshape(T, -1).mean(1).astype(np.float32)
    roi_trace = np.asarray([sn[t][mask].mean() for t in range(T)], np.float32)
    scale = field_trace / field_trace.mean()
    for t in range(T):
        sn[t] /= scale[t]
    s1 = sn.sum(0, dtype=np.float64)
    s2 = np.zeros((H, W), np.float64)
    for t in range(T):
        s2 += sn[t].astype(np.float64) ** 2
    mean = (s1 / T).astype(np.float32)
    var = ((s2 - s1 * s1 / T) / max(T - 1, 1)).astype(np.float32)
    del s1, s2
    bg = als_background_2d(mean)
    corr = mean - bg
    sp = detect_spots(corr, k_snr=4.0)
    free = np.ones((H, W), bool)
    if len(sp):
        mm = np.zeros((H, W), bool)
        ii = np.clip(np.rint(sp.xy).astype(int), 0, H - 1)
        mm[ii[:, 1], ii[:, 0]] = True
        free = ~ndi.binary_dilation(mm, iterations=6)
    bgx, bgy, bgn = ptc_bins(mean[free], var[free])
    rx, ry, rn = ptc_bins(mean[mask], var[mask])
    # pixel fluctuations in the ROI, normalised by the ROI's own trace (removes ROI-specific bleaching)
    rs = roi_trace / roi_trace.mean() / scale
    Froi = np.stack([sn[t][mask] / rs[t] for t in range(T)])
    lag_roi = lag_corr(Froi.astype(np.float64)) if T >= 8 else np.zeros(0, np.float32)
    roi_sum = Froi.sum(1).astype(np.float64)
    del Froi
    fr = np.nonzero(free.ravel())[0]
    if len(fr) > 20000:
        fr = np.random.default_rng(1).choice(fr, 20000, replace=False)
    Fbg = sn.reshape(T, -1)[:, fr].astype(np.float64)
    lag_bg = lag_corr(Fbg) if T >= 8 and Fbg.shape[1] > 100 else np.zeros(0, np.float32)
    del Fbg
    # ICS: high-passed temporal mean in the ROI box and the central region
    hp = mean - ndi.gaussian_filter(mean, HP_SIGMA)
    x0, y0, x1, y1 = roi.box(0, (H, W))
    acf_roi = acf2d(hp[y0:y1, x0:x1])
    c0 = (H - CENTRE) // 2
    acf_c = acf2d(hp[c0:c0 + CENTRE, c0:c0 + CENTRE])
    mean_roi_box = float(mean[y0:y1, x0:x1].mean())
    mean_centre = float(mean[c0:c0 + CENTRE, c0:c0 + CENTRE].mean())
    # per-spot traces
    keep = (sp.xy[:, 0] > PATCH + 1) & (sp.xy[:, 0] < W - PATCH - 2) & (sp.xy[:, 1] > PATCH + 1) & (sp.xy[:, 1] < H - PATCH - 2) \
        if len(sp) else np.zeros(0, bool)
    sp = sp.select(keep)
    if len(sp) > MAX_TRACK:
        sp = sp.select(np.argsort(-sp.peak_snr)[:MAX_TRACK])
    if len(sp):
        I, Bl, X, Y = track_patches(sn, bg, sp.xy.astype(np.float64))
    else:
        I = Bl = X = Y = np.zeros((T, 0), np.float32)
    ap_noise = empty_aperture_noise(sn, bg, free)
    np.savez_compressed(
        out, row=key, T=T, exposure_ms=float(row.get("exposure_ms", 200) or 200),
        field_trace=field_trace, roi_trace=roi_trace, roi_sum=roi_sum.astype(np.float64), roi_area_px=float(mask.sum()),
        ptc_bg_mean=bgx, ptc_bg_var=bgy, ptc_bg_n=bgn, ptc_roi_mean=rx, ptc_roi_var=ry, ptc_roi_n=rn,
        lag_roi=lag_roi, lag_bg=lag_bg, n_free_px=int(free.sum()),
        acf_roi=acf_roi, acf_centre=acf_c, mean_roi_box=mean_roi_box, mean_centre=mean_centre,
        roi_box=np.array([x0, y0, x1, y1]), bg_roi_box=float(bg[y0:y1, x0:x1].mean()), bg_centre=float(bg[c0:c0 + CENTRE, c0:c0 + CENTRE].mean()),
        sp_xy=sp.xy.astype(np.float32), sp_snr=np.asarray(sp.peak_snr, np.float32), sp_I=np.asarray(sp.intensity, np.float32),
        sp_in_roi=mask[np.clip(np.rint(sp.xy[:, 1]).astype(int), 0, H - 1), np.clip(np.rint(sp.xy[:, 0]).astype(int), 0, W - 1)] if len(sp) else np.zeros(0, bool),
        tr_I=I.astype(np.float32), tr_bg=Bl.astype(np.float32), tr_x=X.astype(np.float32), tr_y=Y.astype(np.float32),
        ap_noise=ap_noise, noise_mean=float(sp.noise), seconds=time.time() - t0,
    )
    n = len(sp)
    del sn, mean, var, bg, corr, hp
    gc.collect()
    return f"{key}: {n} spots tracked, {time.time() - t0:.1f}s"


def main(argv=None) -> int:
    import pandas as pd

    ap = argparse.ArgumentParser()
    ap.add_argument("sheet")
    ap.add_argument("--root", required=True)
    ap.add_argument("--work", required=True)
    ap.add_argument("--rows", default="")
    a = ap.parse_args(argv)
    d = pd.read_csv(a.sheet)
    d["row"] = np.arange(len(d))
    ex = d.Location.str.extract(r"_(\d+)%_(\d+)ms")
    d["exposure_ms"] = pd.to_numeric(ex[1], errors="coerce").fillna(200)
    if a.rows:
        d = d[d.row.isin([int(v) for v in a.rows.split(",")])]
    out_dir = os.path.join(a.work, "dynamics")
    os.makedirs(out_dir, exist_ok=True)
    for r in d.to_dict("records"):
        for attempt in range(4):
            try:
                print(dynamics(r, a.root, out_dir), flush=True)
                break
            except (MemoryError, RuntimeError) as exc:
                gc.collect()
                print(f"{r['row']}: retry {attempt + 1} after {type(exc).__name__}", flush=True)
                time.sleep(15 * (attempt + 1))
            except Exception as exc:  # keep going; report
                print(f"{r['row']}: ERROR {type(exc).__name__}: {exc}", flush=True)
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
