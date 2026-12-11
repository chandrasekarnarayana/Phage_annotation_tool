"""Stage 2 of the CSV-ROI analysis: calibration, counts, per-image prediction figures, kinetic fits, Excel + HTML report.

    python -m phage_annotator.roi_pipeline analyse SHEET.csv --work WORKDIR --out OUTDIR
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd
from scipy import ndimage as ndi


from phage_annotator.analysis import kinetics_fit as KF  # noqa: E402

PIXEL_UM = 0.069
PX_AREA_UM2 = PIXEL_UM ** 2
H = W = 1200
FF_GLOBAL: dict = {}
BLOCKS = {"2020-11-03": "11-03/04", "2020-11-04": "11-03/04", "2020-11-10": "11-10/11", "2020-11-11": "11-10/11"}
BG_FLOOR_OTHER_DAY = 3.0  # counts/px: day-to-day background spread when no same-day controls exist
RESOLVED_NOISE = 6.0  # counts (200 ms equivalent): ROI noise of a background-corrected mean image with resolved spots
K_SNR = 5.0
PHAGE_FRACTION = 0.2  # thesis: C = 0.2 [Ab]
# Physical ceiling of s_max: hexagonal close packing of 6.5 nm wide M13 rods tethered upright by the pIII tip
# (1 / (0.866 * 0.0065^2) = 2.7e4 µm⁻²). The data never saturate, so kon is a lower bound when s_max reaches it.
SMAX_CEIL_UM2 = 2.5e4
T_DEAD = 60.0
FIT_DEAD = True  # the dead time between injection and Time (Sec) = 0 is fitted (0 - 7200 s)  # s between injection and Time (Sec) = 0 (unknown; sensitivity reported)

INK, INK2, GRID = "#1f1f1f", "#5f5f5f", "#e6e6e6"
COLORS = ["#257de0", "#f47230", "#00b894", "#a05ad0", "#e0457b", "#7a8b00", "#00a3c4", "#c08a00", "#8c564b", "#555555"]


# ============================================================================ loading
def load(sheet: str, work: str) -> Tuple[pd.DataFrame, Dict[int, dict]]:
    d = pd.read_csv(sheet)
    d["row"] = np.arange(len(d))
    m = {}
    for r in d.row:
        f = os.path.join(work, "measure", f"{r:04d}.npz")
        if os.path.exists(f):
            z = np.load(f, allow_pickle=False)
            m[r] = {k: z[k] for k in z.files}
            m[r]["bleach"] = json.loads(str(z["bleach"]))
    d["measured"] = d.row.isin(list(m))
    ex = d.Location.str.extract(r"_(\d+)%_(\d+)ms")
    d["laser_pct"] = pd.to_numeric(ex[0], errors="coerce")
    d["exposure_ms"] = pd.to_numeric(ex[1], errors="coerce").fillna(200)
    d["day"] = d.Date.astype(str)
    d["cal_block"] = d.day.map(BLOCKS).fillna(d.day)
    d["control"] = d["Nef (nM)"] <= 0
    for k in ("noise_roi", "noise_full", "occupancy", "unet_count", "roi_area_px", "sum_corr_roi", "mean_raw_roi"):
        d[k] = [float(m[r][k]) if r in m else np.nan for r in d.row]
    d["noise200"] = d.noise_roi * np.sqrt(200.0 / d.exposure_ms)
    d["bleach_decay"] = [m[r]["bleach"]["decay"] if r in m else np.nan for r in d.row]
    d["bleach_k"] = [m[r]["bleach"]["k"] if r in m else np.nan for r in d.row]
    d["bleach_applied"] = [bool(m[r]["bleach"]["applied"]) if r in m else False for r in d.row]
    d["resolved"] = d.noise200 <= RESOLVED_NOISE
    return d, m


# ============================================================================ calibration
def _poly(u, v):
    return np.stack([u, v, u * u, v * v, u * v], axis=1)


def flat_field(d: pd.DataFrame, m: Dict[int, dict]) -> dict:
    """Relative excitation profile from the position dependence of single-spot brightness (within-movie fit)."""
    X, Y, G = [], [], []
    for r in d[d.resolved & d.measured].row:
        z = m[r]
        ok = (z["spots_I"] > 0) & (z["spots_snr"] >= K_SNR)
        if ok.sum() < 30:
            continue
        xy = z["spots_xy"][ok].astype(float)
        X.append(_poly((xy[:, 0] - W / 2) / (W / 2), (xy[:, 1] - H / 2) / (H / 2)))
        Y.append(np.log(z["spots_I"][ok].astype(float)))
        G.append(np.full(ok.sum(), r))
    X, Y, G = np.concatenate(X), np.concatenate(Y), np.concatenate(G)
    Xd, Yd = X.copy(), Y.copy()
    for g in np.unique(G):  # within-movie demeaning removes the per-movie brightness
        s = G == g
        Xd[s] -= Xd[s].mean(axis=0)
        Yd[s] -= np.median(Yd[s])
    w = np.ones(len(Yd))
    for _ in range(8):  # Huber IRLS
        sw = np.sqrt(w)
        beta, *_ = np.linalg.lstsq(Xd * sw[:, None], Yd * sw, rcond=None)
        r = Yd - Xd @ beta
        s = 1.4826 * np.median(np.abs(r))
        a = np.abs(r) / (1.345 * s)
        w = np.where(a <= 1, 1.0, 1.0 / a)
    return {"beta": beta.tolist(), "n_spots": int(len(Y)), "n_movies": int(len(np.unique(G))), "resid_sd": float(s)}


def F_map(ff: dict, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    u, v = (np.asarray(x, float) - W / 2) / (W / 2), (np.asarray(y, float) - H / 2) / (H / 2)
    return np.exp(_poly(u.ravel(), v.ravel()) @ np.asarray(ff["beta"])).reshape(np.shape(x))


def phage_population(L: np.ndarray) -> dict:
    """Split log spot brightness into a dim non-phage population and the phage population (Gaussian mixture, BIC).

    Returns the phage component's mean/sd (natural log), the cut between the two populations and the dim share.
    """
    from sklearn.mixture import GaussianMixture

    X = np.asarray(L, float).reshape(-1, 1)
    g1 = GaussianMixture(1, random_state=0).fit(X)
    g2 = GaussianMixture(2, random_state=0, n_init=3).fit(X)
    if g2.bic(X) < g1.bic(X) - 10 and abs(np.diff(g2.means_.ravel())[0]) > 1.0:
        mu = g2.means_.ravel()
        sd = np.sqrt(g2.covariances_.ravel())
        hi = int(np.argmax(mu))
        lo = 1 - hi
        grid = np.linspace(mu[lo], mu[hi], 400)
        post = g2.predict_proba(grid.reshape(-1, 1))[:, hi]
        cut = float(grid[np.argmax(post >= 0.5)])
        return {"mu": float(mu[hi]), "sd": float(sd[hi]), "cut": cut, "dim_share": float(g2.weights_[lo]),
                "dim_mu": float(mu[lo]), "components": 2}
    return {"mu": float(g1.means_.ravel()[0]), "sd": float(np.sqrt(g1.covariances_.ravel()[0])), "cut": -np.inf,
            "dim_share": 0.0, "dim_mu": np.nan, "components": 1}


def spot_logI(z: dict, ff: dict) -> Tuple[np.ndarray, np.ndarray]:
    ok = (z["spots_I"] > 0) & (z["spots_snr"] >= K_SNR)
    xy = z["spots_xy"].astype(float)
    L = np.full(len(ok), -np.inf)
    L[ok] = np.log(z["spots_I"][ok] / F_map(ff, xy[ok, 0], xy[ok, 1]))
    return L, ok


def single_phage(d: pd.DataFrame, m: Dict[int, dict], ff: dict) -> pd.DataFrame:
    """Brightness of one phage at the field centre per (day, modality, exposure): the bright (phage) component of a
    two-population mixture of spot brightness in resolved fields; I1 = exp(mu + s^2 / 2)."""
    rows = []
    for key, g in d[d.resolved & d.measured].groupby(["cal_block", "Modality", "exposure_ms"]):
        L = np.concatenate([spot_logI(m[r], ff)[0] for r in g.row]) if len(g) else np.zeros(0)
        L = L[np.isfinite(L)]
        if len(L) < 150:
            continue
        p = phage_population(L)
        n_ph = int((L >= p["cut"]).sum())
        if n_ph < 100:
            continue
        rows.append({"day": key[0], "Modality": key[1], "exposure_ms": key[2], "n_movies": len(g), "n_spots": n_ph,
                     "n_dim_rejected": int(len(L) - n_ph), "I1_median": math.exp(p["mu"]), "log_sd": p["sd"],
                     "I1_mean": math.exp(p["mu"] + p["sd"] ** 2 / 2), "cv": math.sqrt(math.exp(p["sd"] ** 2) - 1),
                     "cut_counts_px": math.exp(p["cut"]) if np.isfinite(p["cut"]) else 0.0, "mixture_components": p["components"]})
    return pd.DataFrame(rows)


def spot_cut(cal: pd.DataFrame, day, mod, exp_ms) -> float:
    """Brightness / F below which a spot is not a phage (same fallback hierarchy as I1)."""
    day = BLOCKS.get(day, day)
    s = cal[(cal.day == day) & (cal.Modality == mod) & (cal.exposure_ms == exp_ms)]
    if not len(s):
        s = cal[cal.Modality == mod]
        if len(s):
            return float(np.median(s.cut_counts_px / s.exposure_ms * exp_ms))
        s = cal[cal.Modality == "95nm"]
        return float(np.median(s.cut_counts_px / s.exposure_ms * exp_ms))
    return float(s.cut_counts_px.iloc[0])


def lookup_I1(cal: pd.DataFrame, day, mod, exp_ms) -> Tuple[float, float, str]:
    """(I1_mean, cv, source) with the fallback hierarchy: same day+modality+exposure > modality (other days, exposure-
    scaled) > 95 nm of the same day (flagged)."""
    day = BLOCKS.get(day, day)
    s = cal[(cal.day == day) & (cal.Modality == mod) & (cal.exposure_ms == exp_ms)]
    if len(s):
        return float(s.I1_mean.iloc[0]), float(s.cv.iloc[0]), f"block {day}, same modality/exposure"
    s = cal[cal.Modality == mod]
    if len(s):
        w = s.n_spots.to_numpy(float)
        v = np.exp(np.average(np.log(s.I1_mean / s.exposure_ms * exp_ms), weights=w))
        return float(v), float(np.average(s.cv, weights=w)), "same modality, other day(s)"
    s = cal[(cal.day == day) & (cal.Modality == "95nm")]
    if not len(s):
        s = cal[cal.Modality == "95nm"]
    w = s.n_spots.to_numpy(float)
    v = np.exp(np.average(np.log(s.I1_mean / s.exposure_ms * exp_ms), weights=w))
    return float(v), float(np.average(s.cv, weights=w)), "UNCALIBRATED modality: 95 nm value used"


def background_maps(d: pd.DataFrame, m: Dict[int, dict]) -> Dict[tuple, dict]:
    """Unbound-phage background per (day, modality, exposure): ``B(x, y; Ab) = A(x, y) + [Ab] S(x, y)``.

    Fitted pixel-wise (300 x 300 maps) to the ALS background of the *resolved control* fields (0 nM antigen, phages
    resolved so the ALS baseline runs under them): surface auto-fluorescence ``A`` plus diffuse fluorescence of the
    phage solution, which grows linearly with the phage concentration. Residual scatter gives the uncertainty.
    """
    out = {}
    src = d[d.resolved & d.measured & d.control]
    for key, g in src.groupby(["day", "Modality", "exposure_ms"]):
        S = np.stack([m[r]["bg_small"] for r in g.row]).reshape(len(g), -1)
        ab = g["Nef19 (nM)"].to_numpy(float)
        if len(np.unique(ab)) >= 2 and len(g) >= 3:
            X = np.stack([np.ones_like(ab), ab], axis=1)
            coef, *_ = np.linalg.lstsq(X, S, rcond=None)
            res = S - X @ coef
            sd = float(np.median(np.sqrt((res ** 2).sum(0) / max(1, len(g) - 2))))
            out[key] = {"A": coef[0].reshape(300, 300), "S": coef[1].reshape(300, 300), "sd": sd, "n": len(g),
                        "ab_range": (float(ab.min()), float(ab.max())), "linear": True}
        else:
            out[key] = {"A": np.median(S, axis=0).reshape(300, 300), "S": np.zeros((300, 300)),
                        "sd": float(np.median(np.std(S, axis=0))) if len(g) > 1 else np.nan, "n": len(g),
                        "ab_range": (float(ab.min()), float(ab.max())), "linear": False}
    return out


def lookup_bg(bgm: Dict[tuple, dict], day, mod, exp_ms, ab: float) -> Tuple[np.ndarray, float, str]:
    def ev(b, scale=1.0):
        extrap = " (extrapolated in [Ab])" if b["linear"] and ab > b["ab_range"][1] * 1.01 else ""
        return (b["A"] + ab * b["S"]) * scale, b["sd"] * scale, extrap

    if (day, mod, exp_ms) in bgm and (bgm[(day, mod, exp_ms)]["linear"] or bgm[(day, mod, exp_ms)]["n"] >= 2):
        v, sd, ex = ev(bgm[(day, mod, exp_ms)])
        return v, sd, "controls of same day/modality/exposure" + ex
    c = [k for k in bgm if k[1] == mod and bgm[k]["linear"]] or [k for k in bgm if k[1] == mod]
    if c:
        k = sorted(c, key=lambda k: -bgm[k]["n"])[0]
        v, sd, ex = ev(bgm[k], exp_ms / k[2])
        return v, sd, f"controls of {k[0]} {k[1]} (same modality)" + ex
    c = [k for k in bgm if k[1] == "95nm" and k[0] == day and bgm[k]["linear"]] or [k for k in bgm if k[1] == "95nm" and bgm[k]["linear"]]
    k = sorted(c, key=lambda k: -bgm[k]["n"])[0]
    v, sd, ex = ev(bgm[k], exp_ms / k[2])
    return v, sd, "UNCALIBRATED modality: 95 nm controls used" + ex


# ============================================================================ counting
def roi_mask_crop(z: dict) -> np.ndarray:
    from phage_annotator.analysis.roi_quant import ROI

    x0, y0, x1, y1 = (int(v) for v in z["box"])
    rx, ry, rw, rh = (float(v) for v in z["roi"])
    full = ROI(rx, ry, rw, rh, str(z["roi_shape"])).mask((H, W))
    return full[y0:y1, x0:x1]


def count_row(r: pd.Series, z: dict, ff: dict, cal: pd.DataFrame, bgm) -> dict:
    x0, y0, x1, y1 = (int(v) for v in z["box"])
    mk = roi_mask_crop(z)
    yy, xx = np.mgrid[y0:y1, x0:x1]
    Fc = F_map(ff, xx + 0.5, yy + 0.5)
    I1, cv, src = lookup_I1(cal, r.day, r.Modality, r.exposure_ms)
    bmap, bsd, bsrc = lookup_bg(bgm, r.day, r.Modality, r.exposure_ms, float(r['Nef19 (nM)']))
    Bfull = ndi.zoom(bmap, 4, order=1)[:H, :W]
    Bc = Bfull[y0:y1, x0:x1]
    sig = z["mean_crop"] - Bc
    n_int = float((sig[mk] / (I1 * Fc[mk])).sum())
    area = float(mk.sum())
    # intensity-count error: brightness statistics + background-map uncertainty
    if not bsrc.startswith("controls of same day") or not np.isfinite(bsd):
        bsd = max(bsd if np.isfinite(bsd) else 0.0, BG_FLOOR_OTHER_DAY * r.exposure_ms / 200.0)
    e_int = math.sqrt(max(n_int, 0) * (1 + cv * cv) + (bsd * area / I1) ** 2)
    Lall, _ = spot_logI(z, ff)
    cut = spot_cut(cal, r.day, r.Modality, r.exposure_ms)
    sp_in = z["spots_in_roi"].astype(bool) & (Lall >= math.log(max(cut, 1e-9)))
    xy = z["spots_xy"][sp_in].astype(float)
    n_als = float(((z["mean_crop"] - z["bg_crop"])[mk] / (I1 * Fc[mk])).sum())
    n_spot = int(sp_in.sum())
    n_spot_eq = float(np.sum(z["spots_I"][sp_in] / (I1 * F_map(ff, xy[:, 0], xy[:, 1])))) if n_spot else 0.0
    e_spot = math.sqrt(max(n_spot_eq, 1.0) * (1 + cv * cv))
    count, err = n_int, e_int
    method = "fluorescence above unbound background / single-phage brightness (phage equivalents)"
    a_um2 = area * PX_AREA_UM2
    return {"n_spots": n_spot, "n_spot_equiv": n_spot_eq, "n_intensity": n_int, "n_als_intensity": n_als, "spot_cut": cut, "count": count, "count_err": err,
            "method": method, "I1": I1, "I1_cv": cv, "I1_source": src, "bg_source": bsrc, "F_roi": float(Fc[mk].mean()),
            "area_um2": a_um2, "density": count / a_um2, "density_err": err / a_um2,
            "bg_roi_counts": float(Bc[mk].mean())}


# ============================================================================ per-image prediction figure
def prediction_figure_png(r: pd.Series, z: dict, c: dict, path: str) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Rectangle

    fig = plt.figure(figsize=(13, 6.6))
    gs = fig.add_gridspec(2, 4, width_ratios=[1.15, 1, 1, 1], hspace=0.32, wspace=0.18, left=0.03, right=0.99, top=0.9, bottom=0.07)
    fig.suptitle(f"row {int(r.row)}  |  {r.Location}", fontsize=9, color=INK, x=0.01, ha="left")
    rx, ry, rw, rh = (float(v) for v in z["roi"])
    circ = str(z["roi_shape"]) == "circle"

    def roi_patch(ax, ox=0.0, oy=0.0, s=1.0, col="#f47230"):
        if circ:
            ax.add_patch(Circle(((rx + rw / 2 - ox) / s, (ry + rh / 2 - oy) / s), rw / 2 / s, fill=False, ec=col, lw=1.4))
        else:
            ax.add_patch(Rectangle(((rx - ox) / s, (ry - oy) / s), rw / s, rh / s, fill=False, ec=col, lw=1.4))

    ax = fig.add_subplot(gs[0, 0])
    sm = z["mean_small"]
    lo, hi = np.percentile(sm, [1, 99.7])
    ax.imshow(sm, cmap="gray", vmin=lo, vmax=hi, extent=(0, W, H, 0))
    roi_patch(ax)
    ax.set_title("A  full field (mean, offset removed) + ROI", fontsize=8, loc="left")
    ax.set_xticks([]); ax.set_yticks([])
    x0, y0, x1, y1 = (int(v) for v in z["box"])
    mc, bc = z["mean_crop"], z["bg_crop"]
    corr = mc - bc
    ext = (x0, x1, y1, y0)
    ax = fig.add_subplot(gs[0, 1])
    lo, hi = np.percentile(mc, [0.5, 99.8])
    ax.imshow(mc, cmap="gray", vmin=lo, vmax=hi, extent=ext); roi_patch(ax)
    ax.set_title("B  ROI: bleach-corrected mean", fontsize=8, loc="left"); ax.set_xticks([]); ax.set_yticks([])
    ax = fig.add_subplot(gs[0, 2])
    ax.imshow(bc, cmap="magma", extent=ext); roi_patch(ax, col="#00b894")
    ax.set_title(f"C  2-D ALS background ({bc.min():.0f}-{bc.max():.0f} counts)", fontsize=8, loc="left")
    ax.set_xticks([]); ax.set_yticks([])
    ax = fig.add_subplot(gs[0, 3])
    nz = float(z["noise_roi"])
    ax.imshow(corr, cmap="gray", vmin=-3 * nz, vmax=max(np.percentile(corr, 99.8), 5 * nz), extent=ext); roi_patch(ax)
    Lall, _ = spot_logI(z, FF_GLOBAL)
    sp = z["spots_in_roi"].astype(bool) & (Lall >= math.log(max(c["spot_cut"], 1e-9)))
    dim = z["spots_in_roi"].astype(bool) & np.isfinite(Lall) & ~sp
    if dim.any():
        ax.scatter(z["spots_xy"][dim, 0], z["spots_xy"][dim, 1], s=14, marker="x", color="#ff6b6b", lw=0.6)
    if sp.any():
        ax.scatter(z["spots_xy"][sp, 0], z["spots_xy"][sp, 1], s=36, facecolors="none", edgecolors="#00e5ff", lw=0.7)
    ax.set_xlim(x0, x1); ax.set_ylim(y1, y0)
    ax.set_title(f"D  background removed: {int(sp.sum())} phage spots (o),\n    {int(dim.sum())} dim non-phage spots (x)",
                 fontsize=8, loc="left")
    ax.set_xticks([]); ax.set_yticks([])
    ax = fig.add_subplot(gs[1, 0])
    b = z["bleach"]
    s = np.asarray(b["signal"], float)
    t = np.arange(len(s))
    ax.plot(t, s, "o", ms=3.5, color="#257de0", label="ROI signal (offset removed)")
    ax.plot(t, b["s0"] * np.exp(-b["k"] * t), "-", color="#f47230", lw=1.4, label=f"fit s0·e^(-kt): {100 * b['decay']:.1f}% decay")
    ax.set_xlabel("frame", fontsize=8); ax.set_ylabel("counts / px", fontsize=8)
    ax.set_title("E  photobleaching " + ("(CORRECTED to frame 0)" if b["applied"] else "(not significant: no correction)"),
                 fontsize=8, loc="left")
    ax.legend(fontsize=7, frameon=False); ax.tick_params(labelsize=7)
    for sd in ("top", "right"):
        ax.spines[sd].set_visible(False)
    ax = fig.add_subplot(gs[1, 1])
    I = z["spots_I"][z["spots_in_roi"].astype(bool) & np.isfinite(Lall)] / F_map(FF_GLOBAL, *z["spots_xy"][z["spots_in_roi"].astype(bool) & np.isfinite(Lall)].T.astype(float)) if (z["spots_in_roi"].astype(bool) & np.isfinite(Lall)).any() else np.zeros(0)
    if len(I):
        ax.hist(I / c["I1"], bins=np.linspace(0, max(4, np.percentile(I / c["I1"], 99)), 30), color="#a05ad0", alpha=0.85)
    ax.axvline(1, color=INK2, ls="--", lw=1)
    ax.axvline(c["spot_cut"] / c["I1"], color="#ff6b6b", ls=":", lw=1.2)
    ax.set_xlabel("spot brightness / I1 (phage equivalents)", fontsize=8); ax.tick_params(labelsize=7)
    ax.set_title("F  brightness of spots in the ROI", fontsize=8, loc="left")
    for sd in ("top", "right"):
        ax.spines[sd].set_visible(False)
    ax = fig.add_subplot(gs[1, 2:])
    ax.axis("off")
    man = r.get("sheet_Total_Count")
    lines = [
        f"Date {r.Date}   Usage {int(r.Usage)}   TIRF {r.Modality}   exposure {int(r.exposure_ms)} ms   frames {int(r.total_frames)}",
        f"Nef (antigen) {r['Nef (nM)']:g} nM {'(CONTROL)' if r.control else ''}   Nef19 (phage) {r['Nef19 (nM)']:g} nM   t = {r['Time (Sec)']:.0f} s",
        f"ROI {z['roi_shape']} x={rx:.0f} y={ry:.0f} w={rw:.0f} h={rh:.0f}   area {c['area_um2']:.2f} µm²   mean raw {r.mean_raw_roi:.1f} (sheet {r.mean_intensity:.1f})",
        "",
        f"Regime: {'RESOLVED' if r.resolved else 'DENSE (spots overlap)'}   ROI noise {r.noise_roi:.1f} counts   occupancy {r.occupancy:.2f}",
        f"Phage spots in ROI: {c['n_spots']}    spot phage-equivalents: {c['n_spot_equiv']:.1f}    ALS-intensity: {c['n_als_intensity']:.1f}",
        f"Intensity count: {c['n_intensity']:.1f}   (unbound background B = {c['bg_roi_counts']:.1f} counts/px from {c['bg_source']}; the local ALS of panel C is used for the spots)",
        f"Single-phage brightness I1 = {c['I1']:.0f} counts·px (CV {c['I1_cv']:.2f}; {c['I1_source']}),  illumination F = {c['F_roi']:.2f}",
        f"Thesis U-Net (2022 model) in ROI: {r.unet_count:.1f}" + (f"    MANUAL count in sheet: {man:g}" if pd.notna(man) else ""),
        "",
        f"RESULT  count = {c['count']:.1f} ± {c['count_err']:.1f}   density = {c['density']:.4g} ± {c['density_err']:.2g} µm⁻²",
        f"method: {c['method']}",
    ]
    if r.get("qc_flags"):
        lines.append(f"QC: {r.qc_flags}")
    import textwrap

    wrapped = []
    for ln in lines:
        wrapped += textwrap.wrap(ln, 98, subsequent_indent="    ") or [""]
    ax.text(-0.03, 1.03, "\n".join(wrapped), va="top", ha="left", fontsize=7.3, family="monospace", color=INK,
            transform=ax.transAxes)
    fig.savefig(path, dpi=80)
    plt.close(fig)


# ============================================================================ kinetics
def series_for(dd: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray, list]:
    g = dd.sort_values("Time (Sec)")
    return g["Time (Sec)"].to_numpy(float), g.density.to_numpy(float), g.density_err_tot.to_numpy(float), g.row.tolist()


def build_system(dd: pd.DataFrame, ctrl_pool: pd.DataFrame, name: str, t_dead: float, x0=None) -> dict:
    """Control fits per phage concentration, specific series and the global Eq. 4.39 fit."""
    sers, controls, spec_rows = [], {}, []
    for (ag, ab), g in dd[~dd.control].groupby(["Nef (nM)", "Nef19 (nM)"]):
        cg = dd[dd.control & np.isclose(dd["Nef19 (nM)"], ab)]
        borrowed = False
        if not len(cg):
            cg = ctrl_pool[np.isclose(ctrl_pool["Nef19 (nM)"], ab)]
            borrowed = True
        t, y, e, rows = series_for(g)
        if len(cg) >= 3:
            ct, cy, ce, _ = series_for(cg)
            cf = KF.fit_control(ct, cy, ce, t_dead)
            cf["borrowed"] = borrowed
            controls[ab] = cf
            cv, cse = KF.control_at(cf, t, t_dead)
        else:
            cv, cse = np.zeros(len(t)), np.zeros(len(t))
        ys = y - cv
        es = np.sqrt(e ** 2 + cse ** 2)
        sers.append(KF.Series(f"Nef {ag:g} nM | Nef19 {ab:g} nM", t, ys, es, PHAGE_FRACTION * ab * 1e-9, f"Nef {ag:g} nM", rows))
        for i, rr in enumerate(rows):
            spec_rows.append((rr, ys[i], es[i]))
    fit = KF.fit_global(sers, t_dead=t_dead, x0=x0, fit_dead=FIT_DEAD, smax_max=SMAX_CEIL_UM2)
    return {"name": name, "series": sers, "controls": controls, "fit": fit, "spec": spec_rows, "data": dd}


def bootstrap(sysd: dict, dd: pd.DataFrame, ctrl_pool: pd.DataFrame, n: int, t_dead: float, seed: int = 0) -> dict:
    rng = np.random.default_rng(seed)
    out = {"kon": [], "koff": [], "KD": [], "t_dead": []}  # t_dead: dict per group
    groups = sysd["fit"]["groups"]
    for g in groups:
        out[f"smax {g}"] = []
    keys = list(dd.groupby(["Nef (nM)", "Nef19 (nM)", "control"]).groups.items())
    for _ in range(n):
        parts = []
        for _, idx in keys:
            idx = np.asarray(list(idx))
            parts.append(dd.loc[rng.choice(idx, len(idx), replace=True)])
        b = pd.concat(parts)
        cp = ctrl_pool.loc[rng.choice(ctrl_pool.index.to_numpy(), len(ctrl_pool), replace=True)] if len(ctrl_pool) else ctrl_pool
        try:
            s = build_system(b, cp, "", t_dead, x0=sysd["fit"]["q"])
            f = s["fit"]
        except Exception:
            continue
        if not f.get("ok"):
            continue
        out["kon"].append(f["kon"]); out["koff"].append(f["koff"]); out["KD"].append(f["KD"]); out["t_dead"].append(f["t_dead"])
        for g in groups:
            out.setdefault(f"t_dead {g}", []).append(f["t_dead"].get(g, np.nan))
        for g in groups:
            out[f"smax {g}"].append(f["smax"].get(g, np.nan))
            out.setdefault(f"kon_smax {g}", []).append(f["kon_smax"].get(g, np.nan))
    return {k: np.asarray(v) for k, v in out.items()}


def plot_system(sysd: dict, boot: dict, path: str, t_dead: float) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    dd, f = sysd["data"], sysd["fit"]
    abs_ = sorted(dd["Nef19 (nM)"].unique())
    col = {ab: COLORS[i % len(COLORS)] for i, ab in enumerate(abs_)}
    fig = plt.figure(figsize=(15, 10))
    gs = fig.add_gridspec(2, 3, height_ratios=[1.6, 1], hspace=0.38, wspace=0.28, left=0.06, right=0.84, top=0.9, bottom=0.07)
    tt = np.logspace(1, np.log10(max(dd["Time (Sec)"].max() + t_dead, 1e3) * 1.6), 300)
    # A raw
    ax = fig.add_subplot(gs[0, 0])
    for (ag, ab, ctl), g in dd.groupby(["Nef (nM)", "Nef19 (nM)", "control"]):
        t = g["Time (Sec)"] + t_dead
        ax.errorbar(t, g.density, g.density_err_tot, fmt="s" if ctl else "o", mfc="white" if ctl else col[ab], mec=col[ab],
                    ecolor=col[ab], ms=4, lw=0, elinewidth=0.6, alpha=0.85)
    for ab, cf in sysd["controls"].items():
        if cf.get("ok"):
            ax.plot(tt, KF.control_model(tt - t_dead, cf["A"], cf["k"], t_dead), "--", color=col.get(ab, INK2), lw=1)
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.set_title("A  measured density (● antigen, □ 0 nM control, -- control fit)", fontsize=9, loc="left")
    ax.set_xlabel("time since injection (s)", fontsize=9); ax.set_ylabel("bound phages (µm⁻²)", fontsize=9)
    # B specific + fit
    ax2 = fig.add_subplot(gs[0, 1:])
    for s in sysd["series"]:
        ab = round(s.c_M / PHAGE_FRACTION * 1e9, 6)
        c = col.get(ab, INK2)
        mk = "o" if s.smax_group.startswith("Nef 0.4") else ("D" if "0.02" in s.smax_group else "^")
        pos = s.rho > 0
        tdg = f["t_dead"][s.smax_group] if f.get("ok") else t_dead
        ax2.errorbar(s.t[pos] + tdg, s.rho[pos], np.minimum(s.err[pos], 0.95 * s.rho[pos]), fmt=mk, color=c, ms=4.5, lw=0,
                     elinewidth=0.6, alpha=0.9)
        if (~pos).any():
            ax2.plot(s.t[~pos] + tdg, np.full((~pos).sum(), 1e-2), "v", color=c, ms=4, alpha=0.6)
        if f.get("ok"):
            sm = f["smax"][s.smax_group]
            ax2.plot(tt, KF.langmuir(tt - tdg, sm, f["kon"], f["koff"], s.c_M, tdg), color=c, lw=1.8,
                     ls="-" if mk == "o" else "--")
            if boot and len(boot["kon"]) > 20:
                kk = np.stack([KF.langmuir(tt - tb[s.smax_group], sb, kb, fb, s.c_M, tb[s.smax_group]) for sb, kb, fb, tb in
                               zip(boot[f"smax {s.smax_group}"], boot["kon"], boot["koff"], boot["t_dead"])])
                lo, hi = np.nanpercentile(kk, [2.5, 97.5], axis=0)
                ax2.fill_between(tt, lo, hi, color=c, alpha=0.12, lw=0)
    ax2.set_xscale("log"); ax2.set_yscale("log")
    if f.get("ok"):
        ci = {k: KF.ci_from_samples(boot[k]) for k in ("kon", "koff", "KD")} if boot else {}
        dead_time_text = ", ".join(
            f"{group}: {minutes / 60:.0f} min"
            for group, minutes in f["t_dead"].items()
        )
        txt = (f"global Eq. 4.39 fit (C = {PHAGE_FRACTION:g}·[Ab]); dead time per experiment: {dead_time_text}\n"
               f"kon = {f['kon']:.3g} M⁻¹s⁻¹  [{ci.get('kon', (np.nan, np.nan))[0]:.2g}, {ci.get('kon', (np.nan, np.nan))[1]:.2g}]\n"
               f"koff = {f['koff']:.3g} s⁻¹  [{ci.get('koff', (np.nan, np.nan))[0]:.2g}, {ci.get('koff', (np.nan, np.nan))[1]:.2g}]\n"
               f"KD = {KF.fmt_molar(f['KD'])}  [{KF.fmt_molar(ci.get('KD', (np.nan,) * 2)[0])}, {KF.fmt_molar(ci.get('KD', (np.nan,) * 2)[1])}]  (95% bootstrap CI)\n"
               f"χ²/dof = {f['chi2_red']:.2f}, n = {f['n']}")
    else:
        txt = f.get("message", "no fit")
    ax2.set_title("B  specific binding (control subtracted) with global fit and 95% band\n" + txt, fontsize=9, loc="left")
    ax2.set_xlabel("time since injection (s)", fontsize=9); ax2.set_ylabel("specific density (µm⁻²)", fontsize=9)
    # C residuals
    ax3 = fig.add_subplot(gs[1, 0])
    if f.get("ok"):
        i = 0
        for s in sysd["series"]:
            ab = round(s.c_M / PHAGE_FRACTION * 1e9, 6)
            n = np.isfinite(s.rho).sum()
            r = f["norm_resid"][i: i + n]
            ax3.plot(s.t[np.isfinite(s.rho)] + f["t_dead"][s.smax_group], r, "o", ms=3.5, color=col.get(ab, INK2))
            i += n
        ax3.axhline(0, color=INK2, lw=0.8)
        for v in (-3, 3):
            ax3.axhline(v, color=INK2, lw=0.6, ls=":")
        ax3.set_xscale("log")
    ax3.set_title("C  normalised residuals (|r| > 3: flagged fields)", fontsize=9, loc="left")
    ax3.set_xlabel("time since injection (s)", fontsize=9)
    # D dose response at time clusters
    ax4 = fig.add_subplot(gs[1, 1])
    allt = np.concatenate([s.t for s in sysd["series"]])
    lab = KF.bursts(np.sort(allt), gap=3600)
    centers = [np.median(np.sort(allt)[lab == k]) for k in np.unique(lab)]
    cc = np.logspace(np.log10(min(abs_) / 3), np.log10(max(abs_) * 3), 200)
    for k, tc in enumerate(centers):
        colk = ["#257de0", "#f47230", "#00b894", "#a05ad0"][k % 4]
        for s in sysd["series"]:
            if not s.smax_group.startswith("Nef 0.4"):
                continue
            sel = np.abs(s.t - tc) < 3600
            if sel.any():
                ab = s.c_M / PHAGE_FRACTION * 1e9
                ax4.errorbar(ab, np.mean(s.rho[sel]), np.std(s.rho[sel]) / max(1, math.sqrt(sel.sum())), fmt="o", color=colk, ms=5)
        if f.get("ok") and "Nef 0.4 nM" in f["smax"]:
            ax4.plot(cc, KF.langmuir(np.full(len(cc), tc), f["smax"]["Nef 0.4 nM"], f["kon"], f["koff"], PHAGE_FRACTION * cc * 1e-9, f["t_dead"]["Nef 0.4 nM"]),
                     color=colk, lw=1.4, label=f"t ≈ {(tc + f['t_dead']['Nef 0.4 nM']) / 3600:.2g} h after injection")
    ax4.set_xscale("log"); ax4.set_yscale("log")
    ax4.set_xlabel("Nef19 phage [Ab] (nM)", fontsize=9); ax4.set_ylabel("specific density (µm⁻²)", fontsize=9)
    ax4.set_title("D  dose-response at each time cluster (Nef 0.4 nM)", fontsize=9, loc="left")
    ax4.legend(fontsize=7, frameon=False)
    # E bootstrap KD
    ax5 = fig.add_subplot(gs[1, 2])
    if boot and len(boot["KD"]):
        ax5.hist(np.log10(boot["KD"]), bins=40, color="#a05ad0", alpha=0.85)
        if f.get("ok"):
            ax5.axvline(np.log10(f["KD"]), color=INK, lw=1.2)
    ax5.set_xlabel("log10 KD (M)", fontsize=9)
    ax5.set_title(f"E  bootstrap distribution of KD (n = {len(boot.get('KD', []))})", fontsize=9, loc="left")
    for a in (ax, ax2, ax3, ax4, ax5):
        a.grid(True, color=GRID, lw=0.5); a.set_axisbelow(True); a.tick_params(labelsize=8)
        for sd in ("top", "right"):
            a.spines[sd].set_visible(False)
    from matplotlib.lines import Line2D

    h = [Line2D([], [], color=col[ab], marker="o", lw=2, label=f"Nef19 {ab:g} nM") for ab in abs_]
    h += [Line2D([], [], color=INK2, marker="o", lw=0, label="Nef 0.4 nM"), Line2D([], [], color=INK2, marker="D", lw=0, label="Nef 0.02 nM"),
          Line2D([], [], color=INK2, marker="^", lw=0, label="Nef 0.002 nM"),
          Line2D([], [], color=INK2, marker="s", mfc="white", lw=0, label="0 nM control"),
          Line2D([], [], color=INK2, marker="v", lw=0, label="≤ 0 after subtraction")]
    fig.legend(handles=h, loc="upper left", bbox_to_anchor=(0.85, 0.9), fontsize=8, frameon=False)
    fig.suptitle(sysd["name"], fontsize=12, x=0.06, ha="left", color=INK)
    fig.savefig(path, dpi=110)
    plt.close(fig)


# ============================================================================ summary figures
def calibration_figure(d, m, ff, cal, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(2, 3, figsize=(16, 9.5))
    yy, xx = np.mgrid[0:H:8, 0:W:8]
    im = ax[0, 0].imshow(F_map(ff, xx, yy), extent=(0, W, H, 0), cmap="viridis")
    ax[0, 0].contour(xx, yy, F_map(ff, xx, yy), levels=8, colors="w", linewidths=0.5)
    plt.colorbar(im, ax=ax[0, 0], fraction=0.046)
    ax[0, 0].set_title(f"A  illumination F(x,y) from {ff['n_spots']} spots / {ff['n_movies']} resolved movies", fontsize=9, loc="left")
    # brightness vs radius
    R, L = [], []
    for r in d[d.resolved & d.measured & (d.Modality == "95nm") & (d.exposure_ms == 200)].row[:60]:
        z = m[r]
        ok = (z["spots_I"] > 0) & (z["spots_snr"] >= K_SNR)
        xy = z["spots_xy"][ok]
        R.append(np.hypot(xy[:, 0] - W / 2, xy[:, 1] - H / 2)); L.append(z["spots_I"][ok] / np.median(z["spots_I"][ok]))
    if R:
        R, L = np.concatenate(R), np.concatenate(L)
        ax[0, 1].plot(R, L, ",", alpha=0.2, color="#257de0")
        bins = np.linspace(0, 850, 18)
        mid = (bins[1:] + bins[:-1]) / 2
        med = [np.median(L[(R >= a) & (R < b)]) if ((R >= a) & (R < b)).sum() > 20 else np.nan for a, b in zip(bins[:-1], bins[1:])]
        ax[0, 1].plot(mid, med, "o-", color="#f47230", label="median per ring")
        th = np.linspace(0, 850, 100)
        fr = F_map(ff, W / 2 + th, np.full_like(th, H / 2)); fu = F_map(ff, np.full_like(th, W / 2), H / 2 + th)
        ax[0, 1].plot(th, (fr + fu) / 2 / np.nanmedian(F_map(ff, W / 2 + R[:2000] * 0, H / 2 + R[:2000])), "k--", lw=1, label="F model (axes mean, rel.)")
        ax[0, 1].set_yscale("log"); ax[0, 1].set_ylim(0.1, 10); ax[0, 1].legend(fontsize=8, frameon=False)
    ax[0, 1].set_xlabel("distance from field centre (px)"); ax[0, 1].set_title("B  spot brightness vs position (95 nm, 200 ms)", fontsize=9, loc="left")
    # I1 per key
    c2 = cal.sort_values(["Modality", "day"])
    lbl = [f"{a} {b} {int(e)}ms" for a, b, e in zip(c2.day, c2.Modality, c2.exposure_ms)]
    ax[0, 2].barh(range(len(c2)), c2.I1_mean, xerr=c2.I1_mean * c2.cv / np.sqrt(c2.n_spots), color="#a05ad0")
    ax[0, 2].set_yticks(range(len(c2))); ax[0, 2].set_yticklabels(lbl, fontsize=7)
    ax[0, 2].set_xlabel("I1 = mean single-phage brightness at F = 1 (counts·px)")
    ax[0, 2].set_title("C  single-phage brightness per day / TIRF / exposure", fontsize=9, loc="left")
    # brightness histograms for 95 nm per day
    for k, (day, g) in enumerate(d[d.resolved & d.measured & (d.Modality == "95nm") & (d.exposure_ms == 200)].groupby("day")):
        L = []
        for r in g.row:
            z = m[r]
            ok = (z["spots_I"] > 0) & (z["spots_snr"] >= K_SNR)
            xy = z["spots_xy"][ok]
            L.append(z["spots_I"][ok] / F_map(ff, xy[:, 0], xy[:, 1]))
        L = np.concatenate(L)
        ax[1, 0].hist(np.log10(L), bins=80, histtype="step", lw=1.4, color=COLORS[k], label=f"{day} ({len(L)} spots)", density=True)
    ax[1, 0].set_xlabel("log10 spot brightness / F (counts·px)"); ax[1, 0].legend(fontsize=8, frameon=False)
    ax[1, 0].set_title("D  single-phage brightness distributions (95 nm)", fontsize=9, loc="left")
    # cross-checks: ALS photometry vs spots (resolved), and intensity vs spot density across all movies
    x = d[d.measured & (d.n_spot_equiv > 5)]
    xr = x[x.resolved]
    ax[1, 1].loglog(xr.n_spot_equiv / xr.area_um2, xr.n_als_intensity.clip(lower=1e-3) / xr.area_um2, "o", ms=3.2, alpha=0.7,
                    color="#257de0", label="resolved: ALS-photometry vs spots")
    ax[1, 1].loglog(x.n_spot_equiv / x.area_um2, x.n_intensity.clip(lower=1e-3) / x.area_um2, ".", ms=4, alpha=0.6,
                    color="#f47230", label="all: background-model intensity vs spots")
    lim = [1e-2, 1e3]
    ax[1, 1].plot(lim, lim, "k--", lw=1)
    rr = (xr.n_als_intensity / xr.n_spot_equiv)
    ax[1, 1].set_title(f"E  photometry check (resolved, median ALS/spot = {rr.median():.2f});\nspots saturate when phages overlap", fontsize=9, loc="left")
    ax[1, 1].set_xlabel("spot density (phage eq. µm⁻²)"); ax[1, 1].set_ylabel("intensity density (phage eq. µm⁻²)")
    ax[1, 1].legend(fontsize=7, frameon=False)
    # noise regime
    ax[1, 2].semilogy(d["Nef19 (nM)"] * np.where(d.control, 0.9, 1.1), d.noise200, "o", ms=3, alpha=0.6, color="#00b894")
    ax[1, 2].axhline(RESOLVED_NOISE, color="#f47230", ls="--", label=f"resolved / dense threshold ({RESOLVED_NOISE:g})")
    ax[1, 2].set_xscale("log"); ax[1, 2].legend(fontsize=8, frameon=False)
    ax[1, 2].set_xlabel("Nef19 phage (nM)"); ax[1, 2].set_ylabel("ROI noise after ALS (counts, 200 ms eq.)")
    ax[1, 2].set_title("F  regime: unresolved phages raise the background texture", fontsize=9, loc="left")
    for a in ax.ravel():
        a.tick_params(labelsize=8)
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


def validation_figure(d, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(1, 3, figsize=(16, 4.8))
    v = d[d["sheet_Total_Count"].notna()]
    ax[0].plot(v["sheet_Total_Count"], v.n_spots, "s", label="spots detected (SNR ≥ 5)", color="#00b894")
    ax[0].plot(v["sheet_Total_Count"], v["Total Count"], "o", label="phage equivalents (this analysis)", color="#257de0")
    ax[0].plot(v["sheet_Total_Count"], v.unet_count, "^", label="thesis U-Net (2022 model)", color="#f47230")
    ax[0].set_yscale("log"); ax[0].set_xlabel("manual count in sheet"); ax[0].legend(fontsize=8, frameon=False)
    ax[0].set_title(f"A  the {len(v)} manually counted ROIs (100×100 px, Nef19 0.2–0.4 nM)", fontsize=9, loc="left")
    ax[1].hist(d.bleach_decay.dropna() * 100, bins=40, color="#a05ad0")
    ax[1].set_xlabel("photobleaching over the movie (% of ROI signal)")
    ax[1].set_title(f"B  bleaching: corrected in {int(d.bleach_applied.sum())} of {int(d.measured.sum())} movies", fontsize=9, loc="left")
    ax[2].plot(d.mean_intensity, d.mean_raw_roi, "o", ms=3, color="#257de0")
    ax[2].set_xscale("log"); ax[2].set_yscale("log")
    ax[2].set_xlabel("mean_intensity in sheet"); ax[2].set_ylabel("ROI mean re-measured here")
    ax[2].set_title("C  ROI placement check (sheet vs re-measured mean)", fontsize=9, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=100)
    plt.close(fig)


# ============================================================================ main
METHODS = """Methods (per image)
1. Camera offset 100 counts subtracted (darkest pixels of the dimmest movies: 100.3).
2. Photobleaching: ROI signal per frame fitted with s0·exp(-k·frame); when the decay over the movie is >= 2 % and
   significant (k >= 3 SE) each frame is rescaled to frame 0 (exp(+k·frame)). Otherwise no correction.
3. 2-D asymmetric least squares (ALS) background: Eilers' 2-D Whittaker smoother with asymmetric weights
   (lambda 30, p 0.02, 12 iterations) on the 8x8-block 30th percentile of the bleach-corrected mean image,
   cubic up-sampling. The baseline runs under the phage spots and follows the illumination/auto-fluorescence.
4. Spots: Gaussian matched filter (sigma 1.5 px), local maxima >= 5 x the filter-output noise; aperture
   photometry (r = 3 px, local annulus 5-8 px).
5. Illumination (flat field) F(x,y): log spot brightness vs position fitted with a quadratic surface inside each
   resolved movie (within-movie fit, Huber-robust); F = 1 at the field centre.
6. Single-phage brightness I1 per day/TIRF/exposure: log-normal main population of spot brightness / F in resolved
   fields; I1 = exp(mu + s^2/2) (mean brightness of one phage).
7. Count = phage equivalents. Resolved ROI (ALS-corrected noise <= 6 counts, 200 ms eq.): sum over spots of
   brightness / (I1·F). Dense ROI (overlapping phages): sum over ROI pixels of (mean - B)/(I1·F), B = median ALS
   background of the resolved fields of the same day/TIRF/exposure. Density = count / ROI area (0.069 µm/px).
8. Error: counting statistics x (1 + CV_I1^2), background-map uncertainty, and the field-to-field heterogeneity
   measured from replicate bursts (fields imaged < 15 min apart) added in quadrature.
Kinetics (thesis section 4.4, Eq. 4.39): control (0 nM Nef) at the same Nef19 concentration fitted with
A(1-exp(-k t)) and subtracted (error propagated, negatives kept); global fit of
sigma = smax·kon C/(kon C + koff)·(1 - exp(-(kon C + koff) t)), C = 0.2·[Nef19], kon and koff shared, smax per
antigen density; robust (soft-L1) weighted least squares; 95 % CI from a case bootstrap (movies resampled within
each condition, controls refitted). t = Time (Sec) + 60 s dead time (sensitivity table)."""


def profile_figure(prof: pd.DataFrame, path: str) -> None:
    """chi2, kon, koff, KD and kon*smax as the s_max ceiling is raised: flat chi2 = saturation not observed."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(1, 4, figsize=(18, 4.6))
    ax1b = ax[1].twinx()
    for k, (name, g) in enumerate(prof.groupby("system", sort=False)):
        c = COLORS[k]
        x = g["smax_ceiling_um-2"]
        # soft-L1 objective actually minimised; 2*cost reduces to chi2 for small residuals
        ax[0].semilogx(x, 2 * (g.robust_cost - g.robust_cost.min()), "o-", color=c, label=name[:34])
        ax[1].loglog(x, g.kon, "o-", color=c, label=f"{name[:2]} kon")
        ax1b.loglog(x, g.koff, "s--", color=c, mfc="none", label=f"{name[:2]} koff")
        ax[2].loglog(x, g.KD_M, "o-", color=c)
        for col in [cc for cc in g.columns if cc.startswith("kon*smax")]:
            ax[3].loglog(x, g[col], "o-" if "0.4" in col else "s--", color=c, mfc="none" if "0.4" not in col else c,
                         label=f"{name[:2]} {col[9:]}")
    for a_ in ax:
        a_.axvline(SMAX_CEIL_UM2, color="k", ls=":", lw=1)
        a_.set_xlabel("s_max ceiling (phages µm⁻²)"); a_.grid(alpha=0.3)
    ax[0].axhline(3.84, color="grey", ls="--", lw=0.8)
    ax[0].set_ylabel("Δ(2 × robust cost) vs best"); ax[0].legend(fontsize=7, frameon=False); ax[0].set_yscale("symlog", linthresh=10)
    ax[0].set_title("A  fit quality: flat above ~2e3 µm⁻² (dashed: 3.84)", fontsize=9, loc="left")
    ax[1].set_ylabel("kon (M⁻¹s⁻¹, ● solid)"); ax1b.set_ylabel("koff (s⁻¹, □ dashed; 1e-9 = lower bound)")
    ax[1].legend(fontsize=7, frameon=False, loc="upper right"); ax1b.legend(fontsize=7, frameon=False, loc="lower left")
    ax[1].set_title("B  kon falls as s_max rises (only kon·s_max fixed)", fontsize=9, loc="left")
    ax[2].set_ylabel("KD (M)"); ax[2].set_title("C  KD depends on the unobserved s_max", fontsize=9, loc="left")
    ax[3].set_ylabel("kon·s_max (µm⁻² s⁻¹ M⁻¹)"); ax[3].legend(fontsize=7, frameon=False)
    ax[3].set_title("D  initial binding rate: data-determined", fontsize=9, loc="left")
    fig.suptitle("Identifiability of Eq. 4.39 parameters (dotted line: close-packing ceiling of upright phages, 2.5e4 µm⁻²)",
                 fontsize=11, x=0.01, ha="left")
    fig.tight_layout(); fig.savefig(path, dpi=100); plt.close(fig)


def main(argv=None) -> int:
    import time

    ap = argparse.ArgumentParser()
    ap.add_argument("sheet")
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--boot", type=int, default=300)
    ap.add_argument("--no-figures", action="store_true", help="skip the per-image prediction figures")
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    ev_dir = os.path.join(a.out, "prediction_figures")
    os.makedirs(ev_dir, exist_ok=True)
    t0 = time.time()
    d, m = load(a.sheet, a.work)
    d["sheet_Total_Count"] = d["Total Count"]
    d["sheet_Density"] = d["Density"]
    ff = flat_field(d, m)
    global FF_GLOBAL
    FF_GLOBAL = ff
    cal = single_phage(d, m, ff)
    bgm = background_maps(d, m)
    print(f"flat field from {ff['n_spots']} spots; I1 table:\n{cal.round(3).to_string()}", flush=True)
    recs = []
    for _, r in d.iterrows():
        recs.append(count_row(r, m[r.row], ff, cal, bgm) if r.row in m else {})
    C = pd.DataFrame(recs, index=d.index)
    for k in C.columns:
        d[k] = C[k]
    # field-to-field heterogeneity from replicate bursts
    het = {}
    for regime, sub in (("resolved", d[d.resolved & d.measured]), ("dense", d[~d.resolved & d.measured])):
        groups = []
        for _, g in sub.groupby(["day", "Modality", "exposure_ms", "Nef (nM)", "Nef19 (nM)"]):
            t = g["Time (Sec)"].to_numpy(float)
            lab = KF.bursts(t, 900)
            for b in np.unique(lab):
                s = g[lab == b]
                groups.append((s.density.to_numpy(float), s.density_err.to_numpy(float)))
        het[regime] = KF.heterogeneity(groups)
    print("heterogeneity", {k: (round(v["c"], 3), v["n_bursts"]) for k, v in het.items()}, flush=True)
    cvec = np.where(d.resolved, het["resolved"]["c"], het["dense"]["c"])
    d["density_err_tot"] = np.sqrt(d.density_err ** 2 + (cvec * d.density.clip(lower=0)) ** 2)
    # QC flags
    flags = []
    for _, r in d.iterrows():
        f = []
        if not r.measured:
            f.append("NOT MEASURED")
        else:
            if "UNCALIBRATED" in str(r.I1_source):
                f.append("modality without own single-phage calibration")
            if abs(r.mean_raw_roi / r.mean_intensity - 1) > 0.02:
                f.append(f"ROI mean differs from sheet ({r.mean_raw_roi:.0f} vs {r.mean_intensity:.0f})")
            if r.bleach_decay > 0.25:
                f.append(f"strong bleaching {100 * r.bleach_decay:.0f}%")
            if r.resolved and r.n_spot_equiv > 20 and not (0.5 < r.n_intensity / max(r.n_spot_equiv, 1e-9) < 2):
                f.append("spot and intensity counts disagree")
            if r["count"] < 0:
                f.append("negative intensity count (below background)")
        flags.append("; ".join(f))
    d["qc_flags"] = flags
    d["Total Count"] = d["count"]
    d["Density"] = d["density"]
    # ---------------------------------------------------------------- per-image prediction figures
    if not a.no_figures:
        for _, r in d[d.measured].iterrows():
            p = os.path.join(ev_dir, f"row{int(r.row):03d}.png")
            prediction_figure_png(r, m[r.row], {k: r[k] for k in C.columns}, p)
        print(f"prediction figures done {time.time() - t0:.0f}s", flush=True)
    d["prediction_figure"] = [f"prediction_figures/row{int(r):03d}.png" for r in d.row]
    calibration_figure(d, m, ff, cal, os.path.join(a.out, "calibration.png"))
    validation_figure(d, os.path.join(a.out, "validation.png"))
    # ---------------------------------------------------------------- kinetics
    base = d[d.measured & (d.exposure_ms == 200) & np.isfinite(d.density)]
    m95 = base[base.Modality == "95nm"]
    ctrl_pool = m95[m95.control]
    systems = {
        "S1 paper subset (Usage = 1), TIRF 95 nm": m95[m95.Usage == 1],
        "S2 all concentrations, TIRF 95 nm": m95,
        "S3 cross-check: TIRF 84 nm (Nef 0.002/0.02 nM, 95 nm controls)": base[base.Modality == "84nm"],
    }
    fit_rows, sens_rows, ctrl_rows, figs = [], [], [], []
    for k, (name, dd) in enumerate(systems.items()):
        if not len(dd[~dd.control]):
            continue
        s = build_system(dd, ctrl_pool, name, T_DEAD)
        boot = bootstrap(s, dd, ctrl_pool, a.boot, T_DEAD, seed=k) if s["fit"].get("ok") else {}
        png = os.path.join(a.out, f"kinetics_S{k + 1}.png")
        plot_system(s, boot, png, T_DEAD)
        figs.append((name, os.path.basename(png)))
        f = s["fit"]
        if f.get("ok"):
            row = {"system": name, "kon_M-1s-1": f["kon"], "koff_s-1": f["koff"], "KD_M": f["KD"], "chi2_red": f["chi2_red"],
                   "n_points": f["n"], "t_dead_fitted": FIT_DEAD, "at_bound": f["at_bound"]}
            for g, v in f["t_dead"].items():
                lo_, hi_ = KF.ci_from_samples(boot.get(f"t_dead {g}", []))
                row[f"dead time {g} (s)"] = v
                row[f"dead time {g} CI95"] = f"[{lo_:.0f}, {hi_:.0f}]"
            for p in ("kon", "koff", "KD"):
                lo, hi = KF.ci_from_samples(boot.get(p, []))
                row[f"{p}_CI95_low"], row[f"{p}_CI95_high"] = lo, hi
            for g, v in f["smax"].items():
                row[f"smax {g} (µm-2)"] = v
                lo, hi = KF.ci_from_samples(boot.get(f"smax {g}", []))
                row[f"smax {g} CI95"] = f"[{lo:.3g}, {hi:.3g}]"
            for g, v in f["kon_smax"].items():
                lo, hi = KF.ci_from_samples(boot.get(f"kon_smax {g}", []))
                row[f"initial rate kon*smax {g} (µm-2 s-1 M-1)"] = v
                row[f"initial rate kon*smax {g} CI95"] = f"[{lo:.3g}, {hi:.3g}]"
            row["smax_at_physical_ceiling"] = any(f["smax_at_ceiling"].values())
            row["interpretation"] = ("no saturation observed: s_max at the close-packing ceiling, so kon is a LOWER bound and KD an UPPER bound; "
                                     "kon*smax (initial rate) and koff upper limit are the data-determined quantities") if row["smax_at_physical_ceiling"] else "saturation resolved"
            row["n_bootstrap"] = len(boot.get("kon", []))
            sm = max(f["smax"].values())
            for ab in sorted(dd["Nef19 (nM)"].unique()):
                tc = KF.transport_check(f["kon"], sm, PHAGE_FRACTION * ab * 1e-9, 3600)
                row[f"Damkohler @1h, Nef19 {ab:g} nM"] = tc["Da"]
            fit_rows.append(row)
            # outlier flags from the fit
            i = 0
            for se in s["series"]:
                n = np.isfinite(se.rho).sum()
                for rr, res in zip(np.asarray(se.files)[np.isfinite(se.rho)], f["norm_resid"][i: i + n]):
                    if abs(res) > 3:
                        d.loc[d.row == rr, "qc_flags"] = (d.loc[d.row == rr, "qc_flags"] + f"; |residual| {abs(res):.1f} in {name[:2]}").str.strip("; ")
                i += n
            for row_i, sp, se_ in s["spec"]:
                d.loc[d.row == row_i, f"specific_density_{name[:2]}"] = sp
                d.loc[d.row == row_i, f"specific_density_err_{name[:2]}"] = se_
        for ab, cf in s["controls"].items():
            ctrl_rows.append({"system": name, "Nef19_nM": ab, "A_um-2": cf["A"], "k_s-1": cf["k"], "ok": cf["ok"],
                              "borrowed_from_other_days": cf.get("borrowed", False), "n": cf["n"]})
        # dead-time sensitivity (point estimates)
        for td in (0.0, 60.0, 300.0, None):
            s2 = build_system(dd, ctrl_pool, name, T_DEAD if td is None else td)
            f2 = KF.fit_global(s2["series"], t_dead=T_DEAD if td is None else td, fit_dead=td is None, smax_max=SMAX_CEIL_UM2)
            if f2.get("ok"):
                sens_rows.append({"system": name, "t_dead_s": json.dumps({k3: round(v3) for k3, v3 in f2["t_dead"].items()}), "fitted_t_dead": td is None, "kon": f2["kon"],
                                  "koff": f2["koff"], "KD_M": f2["KD"], "chi2_red": f2["chi2_red"], "AICc": f2["aicc"]})
        print(f"{name}: {json.dumps({k2: (float(v) if isinstance(v, (float, np.floating)) else str(v)) for k2, v in (fit_rows[-1] if fit_rows else {}).items()})[:600]}", flush=True)
    # ---------------------------------------------------------------- s_max profile (identifiability)
    prof_rows = []
    for name in list(systems)[:2]:
        dd = systems[name]
        s0 = build_system(dd, ctrl_pool, name, T_DEAD)
        prev = None  # continuation: the optimum under a lower ceiling is feasible under a higher one
        for ceil in np.logspace(1, 7, 13):
            fp = KF.fit_global(s0["series"], t_dead=T_DEAD, fit_dead=FIT_DEAD, smax_max=float(ceil), x0=prev, more_starts=True)
            if fp.get("ok"):
                prev = fp["q"]
                prof_rows.append({"system": name, "smax_ceiling_um-2": float(ceil), "chi2": fp["chi2"], "chi2_red": fp["chi2_red"], "robust_cost": fp["robust_cost"],
                                  "kon": fp["kon"], "koff": fp["koff"], "KD_M": fp["KD"],
                                  **{f"smax {g}": v for g, v in fp["smax"].items()},
                                  **{f"kon*smax {g}": v for g, v in fp["kon_smax"].items()}})
    prof = pd.DataFrame(prof_rows)
    profile_figure(prof, os.path.join(a.out, "kinetics_smax_profile.png"))
    fits = pd.DataFrame(fit_rows)
    sens = pd.DataFrame(sens_rows)
    ctrls = pd.DataFrame(ctrl_rows)
    # ---------------------------------------------------------------- outputs
    orig_cols = list(pd.read_csv(a.sheet, nrows=0).columns)
    extra = ["sheet_Total_Count", "sheet_Density", "density_err_tot", "count_err", "method", "resolved", "n_spots", "n_spot_equiv",
             "n_intensity", "unet_count", "I1", "I1_cv", "I1_source", "F_roi", "bg_roi_counts", "bg_source", "noise_roi",
             "occupancy", "bleach_decay", "bleach_k", "bleach_applied", "exposure_ms", "mean_raw_roi"] + \
        [c for c in d.columns if c.startswith("specific_density")] + ["qc_flags", "prediction_figure"]
    out = d[orig_cols + extra].rename(columns={"density_err_tot": "Density_err", "count_err": "Total_Count_err"})
    out.to_csv(os.path.join(a.out, "phage_roi_predictions.csv"), index=False)
    hetdf = pd.DataFrame([{"regime": k, "relative_field_to_field_sd": v["c"], "n_bursts": v["n_bursts"]} for k, v in het.items()])
    with pd.ExcelWriter(os.path.join(a.out, "phage_roi_results.xlsx")) as xw:
        out.to_excel(xw, "predictions", index=False)
        fits.to_excel(xw, "kinetic_fits", index=False)
        sens.to_excel(xw, "dead_time_sensitivity", index=False)
        ctrls.to_excel(xw, "control_fits", index=False)
        prof.to_excel(xw, "smax_profile", index=False)
        cal.to_excel(xw, "single_phage_calibration", index=False)
        pd.DataFrame({"term": ["u", "v", "u^2", "v^2", "uv"], "coef": ff["beta"]}).to_excel(xw, "flat_field", index=False)
        hetdf.to_excel(xw, "heterogeneity", index=False)
        d[d.sheet_Total_Count.notna()][["row", "Location", "sheet_Total_Count", "n_spots", "Total Count", "unet_count", "mean_raw_roi"]] \
            .to_excel(xw, "validation_manual", index=False)
        pd.DataFrame({"methods": METHODS.split("\n")}).to_excel(xw, "methods", index=False)
    write_html(a.out, out, fits, sens, ctrls, cal, hetdf, figs)
    print(f"done in {time.time() - t0:.0f}s -> {a.out}", flush=True)
    return 0


def write_html(out_dir, out, fits, sens, ctrls, cal, hetdf, figs):
    import html as H_

    def tbl(df, fmt="{:.4g}"):
        return df.to_html(index=False, float_format=lambda v: fmt.format(v), border=0, classes="t")

    rows = []
    for _, r in out.iterrows():
        q = H_.escape(str(r.qc_flags or ""))
        rows.append(f"<tr class='{'flag' if q else ''}'><td>{r.name}</td><td>{r.Date}</td><td>{r['Nef (nM)']:g}</td><td>{r['Nef19 (nM)']:g}</td>"
                    f"<td>{r.Modality}</td><td>{r['Time (Sec)']:.0f}</td><td>{r['Total Count']:.1f}</td><td>{r.Density:.4g}</td>"
                    f"<td>{r.Density_err:.2g}</td><td>{'resolved' if r.resolved else 'dense'}</td><td>{q}</td>"
                    f"<td><a href='{r.prediction_figure}' target='_blank'>image</a></td></tr>")
    figs_html = "".join(f"<h3>{H_.escape(n)}</h3><img src='{p}'>" for n, p in figs)
    doc = f"""<!doctype html><html><head><meta charset='utf-8'><title>Phage ROI results</title>
<style>body{{font:14px system-ui,sans-serif;margin:24px;color:#1f1f1f;max-width:1500px}} img{{max-width:100%;border:1px solid #ddd}}
table.t{{border-collapse:collapse;font-size:12px}} .t td,.t th{{padding:3px 8px;border-bottom:1px solid #eee;text-align:right}}
tr.flag{{background:#fff4e5}} pre{{background:#f6f6f6;padding:12px;white-space:pre-wrap}}</style></head><body>
<h1>Phage counts and binding kinetics — paper ROI sheet</h1>
<p>{len(out)} movies. Every row links to its prediction figure (full field + ROI, bleach-corrected mean, 2-D ALS background,
background-corrected ROI with detected phages, bleaching fit, brightness histogram and all numbers). Highlighted rows carry QC flags.</p>
<h2>Kinetic fits (thesis Eq. 4.39)</h2>{tbl(fits) if len(fits) else '<p>no fit</p>'}
<h3>Dead-time sensitivity</h3>{tbl(sens) if len(sens) else ''}<h3>Control fits</h3>{tbl(ctrls) if len(ctrls) else ''}
{figs_html}
<h3>Identifiability of s_max, kon and KD</h3><p>The binding curves do not reach saturation within the 28 h of data, so
Eq. 4.39 determines the initial binding rate kon·s_max and an upper limit on koff, but not s_max itself. With s_max capped at the
close-packing density of upright phages (2.5×10⁴ µm⁻²), the reported kon is a lower bound and KD an upper bound.</p>
<img src='kinetics_smax_profile.png'>
<!--EXTRAS-->
<h2>Calibration</h2><img src='calibration.png'>{tbl(cal)}<h3>Field-to-field heterogeneity</h3>{tbl(hetdf)}
<h2>Validation</h2><img src='validation.png'>
<h2>Methods</h2><pre>{H_.escape(METHODS)}</pre>
<h2>All images</h2><table class='t'><tr><th>row</th><th>date</th><th>Nef nM</th><th>Nef19 nM</th><th>TIRF</th><th>t (s)</th><th>count</th>
<th>density µm⁻²</th><th>± err</th><th>regime</th><th>QC</th><th>prediction figure</th></tr>{''.join(rows)}</table></body></html>"""
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(doc)


if __name__ == "__main__":
    sys.exit(main())
