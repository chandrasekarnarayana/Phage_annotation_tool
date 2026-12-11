"""Extra physics checks for the paper-ROI data set (run after the analyse stage).

1. Same field of view over time? (high-pass cross-correlation of every pair of movies of one condition)
2. Within-movie x-y-t: do phage spots persist over the 20 frames (bound) or appear/disappear (transient/blinking)?
3. Super-resolution feasibility: camera photon transfer (gain), PSF width, photons per phage, localisation
   precision (Thompson et al. 2002) and blinking statistics (needed for SMLM / SOFI).
4. Is intensity useful? raw ROI mean intensity vs calibrated density.

    python -m phage_annotator.roi_pipeline extras SHEET.csv --root "D:/path/to/raw_data" --work WORK --out OUT
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import numpy as np
import pandas as pd
from scipy import ndimage as ndi


OFFSET = 100.0
PIX_NM = 69.0


def _hp(z, s=6):
    a = z["mean_small"].astype(float)
    a = a - ndi.gaussian_filter(a, s)
    a = a[20:-20, 20:-20]
    return (a - a.mean()) / a.std()


def _ncc(a, b, maxs=20):
    c = np.fft.fftshift(np.real(np.fft.ifft2(np.fft.fft2(a) * np.conj(np.fft.fft2(b))))) / a.size
    h, w = c.shape
    sub = c[h // 2 - maxs: h // 2 + maxs + 1, w // 2 - maxs: w // 2 + maxs + 1]
    k = np.unravel_index(sub.argmax(), sub.shape)
    return float(sub.max()), (int(k[0] - maxs), int(k[1] - maxs))


def fov_identity(d, work):
    rows = []
    d = d.assign(cond=d["Nef (nM)"].astype(str) + "|" + d["Nef19 (nM)"].astype(str))
    cache = {}
    for _, g in d.groupby("cond"):
        rr = g.row.tolist()
        t = g.set_index("row")["Time (Sec)"]
        mod = g.set_index("row")["Modality"]
        for r in rr:
            cache[r] = _hp(np.load(os.path.join(work, "measure", f"{r:04d}.npz")))
        for i in range(len(rr)):
            for j in range(i + 1, len(rr)):
                if cache[rr[i]].shape != cache[rr[j]].shape:  # different camera frame: not the same pixel grid
                    continue
                v, sh = _ncc(cache[rr[i]], cache[rr[j]])
                rows.append({"a": rr[i], "b": rr[j], "dt_s": abs(t[rr[i]] - t[rr[j]]), "ncc": v, "shift_small_px": str(sh),
                             "zero_shift": sh == (0, 0), "mod_a": mod[rr[i]], "mod_b": mod[rr[j]]})
    return pd.DataFrame(rows)


def gaussian_psf(img, xy, half=5):
    from scipy.optimize import curve_fit

    yy, xx = np.mgrid[-half: half + 1, -half: half + 1]

    def g(c, A, x0, y0, s, B):
        return (A * np.exp(-((c[1] - x0) ** 2 + (c[0] - y0) ** 2) / (2 * s * s)) + B).ravel()

    out = []
    for x, y in xy:
        x, y = int(round(x)), int(round(y))
        if x < half or y < half or x >= img.shape[1] - half or y >= img.shape[0] - half:
            continue
        w = img[y - half: y + half + 1, x - half: x + half + 1]
        try:
            p, _ = curve_fit(g, (yy, xx), w.ravel(), p0=(w.max() - np.median(w), 0, 0, 1.5, np.median(w)), maxfev=4000)
            if 0.5 < p[3] < 5:
                out.append(p)
        except Exception:
            pass
    return np.array(out)


def single_molecule_physics(path, roi_xy=None):
    """Photon transfer, PSF, photons per phage, localisation precision and blinking statistics of one movie."""
    import tifffile

    from phage_annotator.analysis.roi_quant import als_background_2d, detect_spots

    s = tifffile.imread(path).astype(np.float32) - OFFSET
    T = s.shape[0]
    fm = s.reshape(T, -1).mean(1)
    sc = (fm / fm[0])[:, None, None]
    sn = s / sc  # remove the global bleaching trend before computing temporal variances
    mean = sn.mean(0)
    var = sn.var(0, ddof=1)
    bg = als_background_2d(mean)
    corr = mean - bg
    sp = detect_spots(corr, k_snr=8)
    # photon transfer on background pixels (far from spots): var = g * mean + read^2
    mask = np.ones(mean.shape, bool)
    if len(sp):
        mm = np.zeros(mean.shape, bool)
        ix = np.clip(np.rint(sp.xy).astype(int), 0, mean.shape[0] - 1)
        mm[ix[:, 1], ix[:, 0]] = True
        mask = ~ndi.binary_dilation(mm, iterations=6)
    mv, vv = mean[mask].ravel(), var[mask].ravel()
    bins = np.quantile(mv, np.linspace(0.02, 0.98, 25))
    bx, by = [], []
    for a, b in zip(bins[:-1], bins[1:]):
        sel = (mv >= a) & (mv < b)
        if sel.sum() > 200:
            bx.append(np.median(mv[sel])); by.append(np.median(vv[sel]))
    g, read2 = np.polyfit(bx, by, 1) if len(bx) > 3 else (np.nan, np.nan)
    # PSF on bright isolated spots
    iso = []
    if len(sp):
        from scipy.spatial import cKDTree

        tr = cKDTree(sp.xy)
        dnn, _ = tr.query(sp.xy, k=2)
        order = np.argsort(-sp.intensity)
        iso = [sp.xy[i] for i in order if dnn[i, 1] > 10][:80]
    P = gaussian_psf(corr, iso)
    s_px = float(np.median(P[:, 3])) if len(P) else np.nan
    # photons per phage (sum over all frames) and background photons per pixel (sum over frames)
    I_sp = sp.intensity[sp.intensity > 0]
    N_ph = float(np.median(I_sp) * T / g) if np.isfinite(g) and g > 0 else np.nan
    b_ph = float(np.median(bg) * T / g) if np.isfinite(g) and g > 0 else np.nan
    s_nm, a = s_px * PIX_NM, PIX_NM
    prec = np.sqrt((s_nm ** 2 + a * a / 12) / N_ph + 8 * np.pi * s_nm ** 4 * b_ph / (a * a * N_ph ** 2)) if np.isfinite(N_ph) else np.nan
    # blinking: per-spot frame-to-frame intensity fluctuations vs shot-noise expectation
    fl = []
    for (x, y), _ in zip(iso[:60], range(60)):
        x, y = int(round(x)), int(round(y))
        tr_ = sn[:, y - 2: y + 3, x - 2: x + 3].sum(axis=(1, 2)) - bg[y - 2: y + 3, x - 2: x + 3].sum()
        if tr_.mean() <= 0:
            continue
        expected = np.sqrt(g * (tr_.mean() + bg[y - 2: y + 3, x - 2: x + 3].sum()) + 25 * max(read2, 0))
        fl.append({"cv": float(tr_.std(ddof=1) / tr_.mean()), "excess": float(tr_.std(ddof=1) / expected),
                   "min_over_mean": float(tr_.min() / tr_.mean())})
    fl = pd.DataFrame(fl)
    return {"gain_counts_per_photon_eq": float(g), "read_var": float(read2), "psf_sigma_px": s_px, "psf_sigma_nm": s_nm,
            "psf_fwhm_nm": 2.355 * s_nm, "n_psf_fits": int(len(P)), "photons_per_phage_movie": N_ph,
            "background_photons_px_movie": b_ph, "localisation_precision_nm": float(prec),
            "photons_per_phage_frame": N_ph / T if np.isfinite(N_ph) else np.nan,
            "localisation_precision_frame_nm": float(np.sqrt((s_nm ** 2 + a * a / 12) / (N_ph / T) + 8 * np.pi * s_nm ** 4 * (b_ph / T) / (a * a * (N_ph / T) ** 2))) if np.isfinite(N_ph) else np.nan,
            "fluct_excess_over_shot_noise_median": float(fl.excess.median()) if len(fl) else np.nan,
            "spots_ever_dark_frac": float((fl.min_over_mean < 0.2).mean()) if len(fl) else np.nan,
            "ptc": {"mean": [float(v) for v in bx], "var": [float(v) for v in by]}}


def persistence(path):
    """Fraction of mean-image phage spots that are detected in each frame (bound phages persist; transient ones don't)."""
    import tifffile

    from phage_annotator.analysis.roi_quant import als_background_2d, detect_spots

    s = tifffile.imread(path).astype(np.float32) - OFFSET
    mean = s.mean(0)
    bg = als_background_2d(mean)
    ref = detect_spots(mean - bg, k_snr=8)
    if len(ref) < 10:
        return None
    from scipy.spatial import cKDTree

    pres = np.zeros((len(s), len(ref)), bool)
    for t in range(len(s)):
        f = ndi.gaussian_filter(s[t] - bg, 1.0)
        sp = detect_spots(f, k_snr=4)
        if len(sp):
            dd, _ = cKDTree(sp.xy).query(ref.xy)
            pres[t] = dd < 2.5
    frac = pres.mean(0)
    return {"n_spots": int(len(ref)), "present_all_frames": float((frac >= 0.9).mean()),
            "present_half": float(((frac >= 0.5) & (frac < 0.9)).mean()), "transient": float((frac < 0.5).mean()),
            "first_last_retained": float((pres[0] & pres[-1]).sum() / max(pres[0].sum(), 1))}


def main(argv=None):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    ap = argparse.ArgumentParser()
    ap.add_argument("sheet"); ap.add_argument("--root", required=True); ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    pred = pd.read_csv(os.path.join(a.out, "phage_roi_predictions.csv"))
    pred["row"] = np.arange(len(pred))
    d = pred[pred.mean_raw_roi.notna()]
    res = {}
    # 1 FOV identity
    fov = fov_identity(d, a.work)
    fov.to_csv(os.path.join(a.out, "fov_identity_pairs.csv"), index=False)
    same = fov[fov.ncc > 0.4]
    res["fov"] = {"pairs": int(len(fov)), "matching_pairs": int(len(same)),
                  "matching_over_1h": int((same.dt_s > 3600).sum()),
                  "matching_over_1h_zero_shift": int(((same.dt_s > 3600) & same.zero_shift).sum()),
                  "same_position_depth_pairs_<5min": int(((same.dt_s < 300) & (same.mod_a != same.mod_b)).sum())}
    # 2/3 single-molecule physics + persistence on resolved movies (95 nm, 200 ms)
    sel = d[d.resolved & (d.Modality == "95nm") & (d.exposure_ms == 200)]
    sel = sel.groupby(["Nef (nM)", "Nef19 (nM)"]).head(2).head(10)
    sm, per = [], []
    for _, r in sel.iterrows():
        p = os.path.join(a.root, r.Location)
        x = single_molecule_physics(p)
        x.update({"row": int(r.row), "Nef": r["Nef (nM)"], "Nef19": r["Nef19 (nM)"]})
        sm.append(x)
        q = persistence(p)
        if q:
            q.update({"row": int(r.row), "Nef": r["Nef (nM)"], "Nef19": r["Nef19 (nM)"]})
            per.append(q)
        print("row", r.row, {k: (round(v, 3) if isinstance(v, float) else None) for k, v in x.items() if k != "ptc"}, q, flush=True)
    smd = pd.DataFrame([{k: v for k, v in x.items() if k != "ptc"} for x in sm])
    perd = pd.DataFrame(per)
    smd.to_csv(os.path.join(a.out, "superresolution_feasibility.csv"), index=False)
    perd.to_csv(os.path.join(a.out, "within_movie_persistence.csv"), index=False)
    res["superres_median"] = smd.drop(columns=["row", "Nef", "Nef19"]).median().to_dict() if len(smd) else {}
    res["persistence_median"] = perd.drop(columns=["row", "Nef", "Nef19"]).median().to_dict() if len(perd) else {}
    # figure
    fig, ax = plt.subplots(2, 3, figsize=(17, 10))
    ax[0, 0].semilogx(fov.dt_s.clip(lower=10), fov.ncc, "o", ms=3, alpha=0.5, color="#257de0")
    z = fov[fov.zero_shift & (fov.ncc > 0.4)]
    ax[0, 0].semilogx(z.dt_s.clip(lower=10), z.ncc, "o", ms=4, mfc="none", color="#f47230", label="zero shift (fixed optics pattern / no stage move)")
    ax[0, 0].axhline(0.4, color="k", ls="--", lw=0.8); ax[0, 0].legend(fontsize=8, frameon=False)
    ax[0, 0].set_xlabel("time between the two movies (s)"); ax[0, 0].set_ylabel("image cross-correlation")
    ax[0, 0].set_title("A  is the same field re-imaged over time?", fontsize=9, loc="left")
    if sm:
        p = sm[0]["ptc"]
        ax[0, 1].plot(p["mean"], p["var"], "o", color="#257de0")
        g = sm[0]["gain_counts_per_photon_eq"]
        xx = np.array([min(p["mean"]), max(p["mean"])])
        ax[0, 1].plot(xx, g * xx + sm[0]["read_var"], "k--", label=f"slope = {g:.2f} counts per photon-eq.")
        ax[0, 1].legend(fontsize=8, frameon=False)
    ax[0, 1].set_xlabel("pixel mean (counts above offset)"); ax[0, 1].set_ylabel("temporal variance")
    ax[0, 1].set_title("B  photon transfer curve (background pixels)", fontsize=9, loc="left")
    if len(smd):
        ax[0, 2].bar(["PSF FWHM", "loc. precision\n(20-frame mean)", "loc. precision\n(1 frame)"],
                     [smd.psf_fwhm_nm.median(), smd.localisation_precision_nm.median(), smd.localisation_precision_frame_nm.median()],
                     color=["#a05ad0", "#00b894", "#f47230"])
        ax[0, 2].set_ylabel("nm")
    ax[0, 2].set_title("C  resolution vs localisation precision of one phage", fontsize=9, loc="left")
    if len(perd):
        perd[["present_all_frames", "present_half", "transient"]].plot.bar(stacked=True, ax=ax[1, 0], color=["#257de0", "#f2a600", "#e0457b"])
        ax[1, 0].set_xticklabels([f"Nef{a_}/Ab{b_}" for a_, b_ in zip(perd.Nef, perd.Nef19)], rotation=45, fontsize=7)
    ax[1, 0].set_title("D  within-movie x-y-t: spots present in ≥90 % / 50-90 % / <50 % of frames", fontsize=9, loc="left")
    ax[1, 1].loglog(d.mean_intensity, d.Density.clip(lower=1e-3), "o", ms=3, alpha=0.6, color="#257de0")
    ax[1, 1].set_xlabel("raw ROI mean intensity (sheet)"); ax[1, 1].set_ylabel("calibrated density (phage eq. µm⁻²)")
    ax[1, 1].set_title("E  raw intensity vs calibrated density (≤ 0 shown at 1e-3):" + chr(10) + "raw intensity is NOT proportional (background, illumination)", fontsize=9, loc="left")
    # F: independent validation of the intensity count: in resolved fields spots can be counted one by one
    rs, dn = d[d.resolved & (d.n_spot_equiv > 0)], d[~d.resolved & (d.n_spots > 0)]
    ax[1, 2].loglog(rs.n_spot_equiv, rs.n_intensity.clip(lower=0.1), "o", ms=3, alpha=0.6, color="#257de0",
                    label=f"resolved fields (n = {len(rs)}): spot count vs intensity count")
    ax[1, 2].loglog(dn.n_spots, dn.n_intensity.clip(lower=0.1), "^", ms=3, alpha=0.6, color="#f47230",
                    label=f"dense fields (n = {len(dn)}): spots saturate, intensity keeps rising")
    lim = [0.5, max(d.n_intensity.max(), 10) * 1.5]
    ax[1, 2].plot(lim, lim, "k--", lw=0.8, label="1 : 1")
    ok = rs.n_intensity > 0
    rr = (rs.n_intensity[ok] / rs.n_spot_equiv[ok])
    res["intensity_vs_spots_resolved"] = {"n": int(ok.sum()), "median_ratio": float(rr.median()),
                                          "iqr": [float(rr.quantile(0.25)), float(rr.quantile(0.75))],
                                          "spearman": float(rs[["n_spot_equiv", "n_intensity"]].corr("spearman").iloc[0, 1])}
    ax[1, 2].set_xlabel("phages counted as spots in the ROI"); ax[1, 2].set_ylabel("phages from intensity (I / I1)")
    ax[1, 2].legend(fontsize=7, frameon=False)
    ax[1, 2].set_title(f"F  intensity vs spot count: sparse fields ratio {rr.median():.1f} (IQR {rr.quantile(0.25):.1f}-{rr.quantile(0.75):.1f})" + chr(10) + "intensity counts all surface fluorescence; use spots where resolvable", fontsize=9, loc="left")
    fig.tight_layout(); fig.savefig(os.path.join(a.out, "extras.png"), dpi=100)
    with open(os.path.join(a.out, "extras_summary.json"), "w") as fh:
        json.dump(res, fh, indent=1, default=float)
    print(json.dumps(res, indent=1, default=float))
    _inject_html(a.out, res, smd, perd)


def _inject_html(out, res, smd, perd):
    """Put the extras section into index.html (placeholder written by the analyse stage)."""
    import html as H_

    p = os.path.join(out, "index.html")
    if not os.path.exists(p):
        return
    doc = open(p, encoding="utf-8").read()
    t = lambda df: df.to_html(index=False, float_format=lambda v: f"{v:.4g}", border=0, classes="t") if len(df) else ""
    sec = (f"<h2>Extra physics checks: 3-D/time, intensity, super-resolution</h2><img src='extras.png'>"
           f"<h3>Same field over time?</h3><pre>{H_.escape(json.dumps(res.get('fov', {}), indent=1))}</pre>"
           f"<h3>Super-resolution feasibility (per movie)</h3>{t(smd)}<h3>Within-movie persistence</h3>{t(perd)}")
    start, end = "<!--EXTRAS-->", "<!--/EXTRAS-->"
    if start in doc:
        pre, rest = doc.split(start, 1)
        post = rest.split(end, 1)[1] if end in rest else rest
        doc = pre + start + sec + end + post
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(doc)


if __name__ == "__main__":
    main()
