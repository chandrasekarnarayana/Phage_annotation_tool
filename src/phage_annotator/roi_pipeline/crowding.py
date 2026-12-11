"""Stage 5: crowding tests and single-phage dynamics.

Uses the stage-1 cache (``work/measure``), the stage-4a cache (``work/dynamics``) and the stage-2 table
(``phage_roi_predictions.csv``). Writes ``<out>/crowding_dynamics/`` with per-movie tables, summary JSON and figures.

Crowding is tested at four levels:

1. counting: do neighbouring phages merge into one detected spot? (spot density vs intensity density, Poisson
   overlap model; brightness per spot in single-phage units);
2. surface arrangement: pair correlation g(r) and Clark-Evans ratio of resolved phages (clustering or exclusion);
3. image correlation spectroscopy (ICS) of the temporal-mean image: number of independent emitters and their mean
   brightness, without using the single-phage calibration (aggregation or quenching at high density);
4. binding: apparent binding rate per phage concentration against the bound density (no crowding: constant; site
   blocking: 1 - rho / s_max; random sequential adsorption of disks: Schaaf-Talbot blocking function);
5. orientation: signal ratio of the same field at two TIRF depths (84 / 95 nm) against density.

Dynamics on the 4 s time scale of a movie (20 frames x 200 ms): persistence, landing and departure events, transient
visits, lateral mobility (MSD), intensity fluctuations beyond shot noise, pixel temporal correlations and the number
fluctuations of the bound phages in dense ROIs.

    python -m phage_annotator.roi_pipeline crowding SHEET.csv --work WORK --out RESULTS
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys

import numpy as np
import pandas as pd
from scipy import ndimage as ndi
from scipy.optimize import curve_fit, least_squares

from . import analyse as AN
from phage_annotator.analysis import kinetics_fit as KF

PX_UM = AN.PIXEL_UM
PXA = AN.PX_AREA_UM2
H = W = 1200
C0, C1 = 300, 900  # central region (px) used for spatial statistics and whole-field ICS
FRAME_S = 0.2
L_M13_UM = 0.88  # M13 length
D_M13_UM = 0.0065  # M13 diameter
# ICS bias from simulations of Poisson-distributed Gaussian emitters with the same high-pass and fit (ics_sim.py)
ICS_SIG = np.array([1.4, 1.8, 2.2])
ICS_K_RHO = np.array([0.93, 0.965, 1.02])
ICS_K_I = np.array([0.95, 0.915, 0.87])

INK, INK2, GRID = "#1f1f1f", "#5f5f5f", "#e6e6e6"
BLUE, ORANGE, AQUA, VIOLET, GREY = "#257de0", "#f47230", "#00b894", "#6a4ce2", "#9aa0a6"


def _style():
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 10.5, "axes.labelsize": 11, "axes.titlesize": 11.5,
                         "axes.edgecolor": "#c2c2c2", "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.7,
                         "axes.spines.top": False, "axes.spines.right": False, "legend.frameon": False,
                         "axes.titleweight": "bold", "axes.titlelocation": "left", "savefig.dpi": 200})
    return plt


# ============================================================================ helpers
def fit_acf(acf: np.ndarray, rmax2: float = 49.0):
    h = acf.shape[0] // 2
    yy, xx = np.mgrid[-h:h + 1, -h:h + 1]
    r2 = (xx ** 2 + yy ** 2).ravel()
    v = acf.ravel().astype(float)
    s = (r2 > 0) & (r2 <= rmax2)
    f = lambda r2, A, w2, c: A * np.exp(-r2 / w2) + c  # noqa: E731
    try:
        p, cov = curve_fit(f, r2[s], v[s], p0=(max(v[s].max(), 1e-9) * 1.3, 8.0, 0.0),
                           bounds=([0, 0.5, -np.inf], [np.inf, 80, np.inf]), maxfev=5000)
        return float(p[0]), float(p[1]), float(p[2]), float(np.sqrt(cov[0, 0])) if np.isfinite(cov[0, 0]) else np.nan
    except Exception:
        return np.nan, np.nan, np.nan, np.nan


def ics(acf, S):
    """(rho px^-2, brightness per emitter in counts, sigma_psf px, rel. err) from an ACF and the mean signal S."""
    A, w2, c, eA = fit_acf(acf)
    if not (np.isfinite(A) and A > 0 and S > 0):
        return np.nan, np.nan, np.nan, np.nan
    sig = math.sqrt(w2 / (4 * 0.94))
    kr = float(np.interp(sig, ICS_SIG, ICS_K_RHO))
    ki = float(np.interp(sig, ICS_SIG, ICS_K_I))
    rho = S * S / (A * math.pi * w2) / kr
    I = A * math.pi * w2 / S / ki
    return rho, I, sig, eA / A if A > 0 else np.nan


def lag_null(T: int = 20, n: int = 40000, seed: int = 0) -> np.ndarray:
    from .dynamics import lag_corr

    rng = np.random.default_rng(seed)
    return lag_corr(rng.normal(size=(T, n)))


def schaaf_talbot(theta):
    th = np.clip(theta, 0, 0.547)
    return (1 - th) ** 3 / (1 - 0.812 * th + 0.2336 * th ** 2 + 0.0845 * th ** 3) * (theta < 0.547)


def pair_counts(xy: np.ndarray, edges: np.ndarray) -> np.ndarray:
    from scipy.spatial import cKDTree

    if len(xy) < 2:
        return np.zeros(len(edges) - 1)
    t = cKDTree(xy)
    c = t.count_neighbors(t, edges) - len(xy)  # cumulative ordered pairs within r (self pairs removed)
    return np.diff(c).astype(float)


def nn_mean(xy: np.ndarray) -> float:
    from scipy.spatial import cKDTree

    if len(xy) < 3:
        return np.nan
    d, _ = cKDTree(xy).query(xy, k=2)
    return float(d[:, 1].mean())


# ============================================================================ per-movie spatial / counting quantities
def spatial_rows(d: pd.DataFrame, m: dict, ff: dict, cal: pd.DataFrame, bgm: dict, P: pd.DataFrame):
    rng = np.random.default_rng(3)
    edges = np.arange(0, 62, 2.0)
    DD = {"antigen": np.zeros(len(edges) - 1), "control": np.zeros(len(edges) - 1)}
    RR = {"antigen": np.zeros(len(edges) - 1), "control": np.zeros(len(edges) - 1)}
    yy, xx = np.mgrid[0:300, 0:300]
    Fs300 = AN.F_map(ff, xx * 4 + 2.0, yy * 4 + 2.0)
    rows = []
    for _, r in d[d.measured].iterrows():
        z = m[r.row]
        p = P.loc[r.row]
        I1, cv = float(p.I1), float(p.I1_cv)
        Hm, Wm = (int(v) for v in z["shape"][1:])
        hs, ws = z["mean_small"].shape
        Fs = Fs300[:hs, :ws]
        c0, c1 = (Hm - 600) // 2, (Hm + 600) // 2
        cs = slice(c0 // 4, c1 // 4)
        bmap, bsd, _ = AN.lookup_bg(bgm, r.day, r.Modality, r.exposure_ms, float(r["Nef19 (nM)"]))
        sig = z["mean_small"] - bmap[:hs, :ws]
        n_wf = float((sig / (I1 * Fs)).sum() * 16)
        n_c = float((sig[cs, cs] / (I1 * Fs[cs, cs])).sum() * 16)
        a_wf, a_c = hs * ws * 16 * PXA, (c1 - c0) ** 2 * PXA
        bsd_eff = bsd if np.isfinite(bsd) else AN.BG_FLOOR_OTHER_DAY * r.exposure_ms / 200.0
        e_wf = math.sqrt(max(n_wf, 0) * (1 + cv * cv) + (bsd_eff * hs * ws * 16 / I1) ** 2)
        e_c = math.sqrt(max(n_c, 0) * (1 + cv * cv) + (bsd_eff * (c1 - c0) ** 2 / I1) ** 2)
        L, ok = AN.spot_logI(z, ff)
        cut = AN.spot_cut(cal, r.day, r.Modality, r.exposure_ms)
        ph = ok & (L >= math.log(max(cut, 1e-9)))
        xy = z["spots_xy"].astype(float)
        inc = (xy[:, 0] >= c0) & (xy[:, 0] < c1) & (xy[:, 1] >= c0) & (xy[:, 1] < c1)
        sel = ph & inc
        n_sp = int(sel.sum())
        bright = np.exp(L[sel]) / I1 if n_sp else np.zeros(0)  # brightness per spot in single-phage units (F-corrected)
        rec = {"row": int(r.row), "wf_count": n_wf, "wf_count_err": e_wf, "wf_density": n_wf / a_wf, "wf_density_err": e_wf / a_wf,
               "centre_count": n_c, "centre_density": n_c / a_c, "centre_density_err": e_c / a_c,
               "centre_phage_spots": n_sp, "centre_spot_density": n_sp / a_c,
               "spot_brightness_median_I1": float(np.median(bright)) if n_sp else np.nan,
               "spot_brightness_mean_I1": float(np.mean(bright)) if n_sp else np.nan,
               "frac_spots_ge2_I1": float((bright >= 2.0).mean()) if n_sp else np.nan,
               "clark_evans_R": np.nan, "nn_mean_um": np.nan}
        if bool(r.resolved) and n_sp >= 30:
            pts = xy[sel]
            nn = nn_mean(pts)
            sims = [nn_mean(rng.uniform(c0, c1, size=(n_sp, 2))) for _ in range(10)]
            rec["clark_evans_R"] = nn / float(np.mean(sims))
            rec["nn_mean_um"] = nn * PX_UM
            grp = "control" if r.control else "antigen"
            DD[grp] += pair_counts(pts, edges)
            for _ in range(5):
                RR[grp] += pair_counts(rng.uniform(c0, c1, size=(n_sp, 2)), edges) / 5
        rows.append(rec)
    g = {k: (DD[k] / np.where(RR[k] > 0, RR[k], np.nan)).tolist() for k in DD}
    gerr = {k: (np.sqrt(DD[k]) / np.where(RR[k] > 0, RR[k], np.nan)).tolist() for k in DD}
    return pd.DataFrame(rows).set_index("row"), {"r_um": ((edges[:-1] + edges[1:]) / 2 * PX_UM).tolist(), "g": g, "g_err": gerr,
                                                 "pairs": {k: float(DD[k].sum()) for k in DD}}


# ============================================================================ dynamics per movie
def dyn_rows(d: pd.DataFrame, work: str, ff: dict, P: pd.DataFrame, bgm: dict, gain: float, null1: float, m_shape: dict, m_bg: dict):
    rows, msd_pool, fluct_pool = [], {"antigen": [], "control": []}, {"antigen": [], "control": []}
    for _, r in d[d.measured].iterrows():
        f = os.path.join(work, "dynamics", f"{int(r.row):04d}.npz")
        if not os.path.exists(f):
            continue
        z = np.load(f)
        p = P.loc[r.row]
        T = int(z["T"])
        dt = float(z["exposure_ms"]) / 1000.0
        I1 = float(p.I1)
        rec = {"row": int(r.row), "T": T}
        # ---- pixel / ROI temporal statistics
        rec["lag1_roi_minus_null"] = float(z["lag_roi"][0] - null1) if len(z["lag_roi"]) else np.nan
        rec["lag1_bg_minus_null"] = float(z["lag_bg"][0] - null1) if len(z["lag_bg"]) else np.nan
        bx, by = z["ptc_bg_mean"], z["ptc_bg_var"]
        rec["ptc_bg_slope"] = float(np.polyfit(bx, by, 1)[0]) if len(bx) > 4 else np.nan
        rx, ry = z["ptc_roi_mean"], z["ptc_roi_var"]
        rec["nb_roi_B_over_gain"] = float(np.sum(ry) / np.sum(gain * np.clip(rx, 1e-6, None))) if len(rx) else np.nan
        # ROI number fluctuations: ROI total per frame relative to the whole field (removes laser power changes and
        # global bleaching), smooth (quadratic) trend removed, compared with the shot noise of the ROI total
        t = np.arange(T, dtype=float)
        if T >= 8:
            ft = z["field_trace"].astype(float)
            s = z["roi_trace"].astype(float) / ft * ft.mean() * float(z["roi_area_px"])
            res = s - np.polyval(np.polyfit(t, s, 2), t)
            vres = float((res ** 2).sum() / (T - 3))
            vshot = gain * float(s.mean())
            Fr = float(p.F_roi) if np.isfinite(p.F_roi) else 1.0
            n_roi = float(p["Total Count"]) if np.isfinite(p["Total Count"]) else np.nan
            ex = vres - vshot
            rec["roi_sum_var_over_shot"] = vres / vshot if vshot > 0 else np.nan
            rec["roi_numfluct_varN"] = ex / (I1 * Fr) ** 2
            rec["roi_numfluct_sdN_rel"] = math.sqrt(max(ex, 0)) / (I1 * Fr) / n_roi if n_roi and n_roi > 1 else np.nan
            rec["roi_net_change_frac_per_s"] = float(np.polyfit(t * dt, s, 1)[0] / s.mean()) if s.mean() > 0 else np.nan
        # ---- spot traces (meaningful where phages are resolved)
        I = z["tr_I"].astype(float)
        N = I.shape[1]
        rec["n_tracked"] = N
        apn = float(np.nanmedian(z["ap_noise"])) if np.isfinite(z["ap_noise"]).any() else np.nan
        rec["aperture_noise"] = apn
        if not bool(r.resolved) or N == 0 or not np.isfinite(apn):
            rows.append(rec)
            continue
        xy = z["sp_xy"].astype(float)
        Fxy = AN.F_map(ff, xy[:, 0], xy[:, 1])
        srt = np.sort(I, axis=0)
        L_on = srt[T // 2:].mean(axis=0)
        phage = (L_on >= 0.4 * I1 * Fxy) & (L_on >= 6 * apn)
        on = I > np.maximum(0.5 * L_on[None], 3 * apn)
        n_on = on.sum(0)
        first = np.argmax(on, axis=0)
        last = T - 1 - np.argmax(on[::-1], axis=0)
        span_on = np.array([on[first[i]:last[i] + 1, i].mean() if n_on[i] else 0 for i in range(N)])
        persistent = phage & (n_on >= T - 1)
        landing = phage & (first >= 2) & (last == T - 1) & (span_on >= 0.9)
        departing = phage & (first == 0) & (last <= T - 3) & (span_on >= 0.9)
        transient = phage & (n_on <= T // 2) & ~landing & ~departing
        other = phage & ~persistent & ~landing & ~departing & ~transient
        area_um2 = (int(m_shape[r.row][2]) - 14) * (int(m_shape[r.row][1]) - 14) * PXA
        n_ph = int(phage.sum())
        bound0 = int((phage & on[0]).sum())
        rec.update({"n_phage_spots": n_ph, "frac_persistent": persistent.sum() / max(n_ph, 1), "frac_landing": landing.sum() / max(n_ph, 1),
                    "frac_departing": departing.sum() / max(n_ph, 1), "frac_transient": transient.sum() / max(n_ph, 1),
                    "frac_other": other.sum() / max(n_ph, 1),
                    "landing_rate_um2_s": landing.sum() / (area_um2 * (T - 1) * dt),
                    "transient_rate_um2_s": transient.sum() / (area_um2 * (T - 1) * dt),
                    "departure_rate_per_phage_s": departing.sum() / (max(bound0, 1) * (T - 1) * dt),
                    "n_landing": int(landing.sum()), "n_departing": int(departing.sum()), "n_transient": int(transient.sum()),
                    "bound_at_frame0": bound0})
        # ---- mobility of bright persistent spots (stage drift removed: median displacement of all of them per frame)
        X, Y = z["tr_x"].astype(float), z["tr_y"].astype(float)
        good = persistent & (L_on >= 15 * apn)
        lags = np.arange(1, min(9, T - 1))
        if good.sum() >= 5:
            gi = np.nonzero(good)[0]
            dX = np.median(X[:, gi] - X[:, gi].mean(0), axis=1)
            dY = np.median(Y[:, gi] - Y[:, gi].mean(0), axis=1)
            X, Y = X - dX[:, None], Y - dY[:, None]
            rec["stage_drift_nm"] = float(math.hypot(dX[-1] - dX[0], dY[-1] - dY[0]) * PX_UM * 1000)
            Ds, s0s, net = [], [], []
            for i in gi[:3000]:
                msd = np.array([np.mean((X[L:, i] - X[:-L, i]) ** 2 + (Y[L:, i] - Y[:-L, i]) ** 2) for L in lags])
                b, a = np.polyfit(lags * dt, msd, 1)
                Ds.append(b * PX_UM ** 2 / 4)
                s0s.append(math.sqrt(max(msd[0], 0) / 4) * PX_UM * 1000)
                net.append((msd[-1] - msd[0]) * (PX_UM * 1000) ** 2)
                grp = "control" if r.control else "antigen"
                if len(msd_pool[grp]) < 20000:
                    msd_pool[grp].append(msd * PX_UM ** 2 * 1e6)
            net = np.asarray(net)
            rec.update({"n_msd": len(Ds), "D_median_um2_s": float(np.median(Ds)), "D_p90_um2_s": float(np.percentile(Ds, 90)),
                        "loc_noise_nm": float(np.median(s0s)), "frac_mobile": float(np.mean(net > 80.0 ** 2))})
        # ---- intensity fluctuations of persistent spots beyond shot noise
        if persistent.sum() >= 5:
            ii = np.nonzero(persistent)[0]
            tt = np.arange(T, dtype=float)
            res = I[:, ii] - np.polynomial.polynomial.polyval(tt, np.polynomial.polynomial.polyfit(tt, I[:, ii], 1)).T
            v = res.var(axis=0, ddof=2)
            zb = m_bg[r.row]
            hs, ws = zb.shape
            Babs = zb[np.clip((xy[ii, 1] // 4).astype(int), 0, hs - 1), np.clip((xy[ii, 0] // 4).astype(int), 0, ws - 1)].astype(float)
            n_ap, n_an = 29.0, 52.0
            exp_v = gain * np.clip(L_on[ii], 0, None) + (n_ap + n_ap ** 2 * 1.571 / n_an) * gain * np.clip(Babs, 0, None)
            ratio = v / exp_v
            rec["fluct_excess_median"] = float(np.median(ratio))
            rec["fluct_excess_frac_gt2"] = float((ratio > 2).mean())
            c1 = (res[1:] * res[:-1]).sum(0) / np.maximum((res * res).sum(0), 1e-12) * T / (T - 1)
            rec["spot_lag1_minus_null"] = float(np.median(c1) - null1)
            fluct_pool["control" if r.control else "antigen"].extend(ratio.tolist()[:4000])
        rows.append(rec)
    return pd.DataFrame(rows).set_index("row"), msd_pool, fluct_pool


# ============================================================================ binding-rate crowding
def rate_table(P: pd.DataFrame) -> pd.DataFrame:
    out = []
    for col, sysname in (("specific_density_S2", "S2 (95 nm)"), ("specific_density_S3", "S3 (84 nm)")):
        q = P[np.isfinite(P[col])]
        for (ag, ab), g in q.groupby(["Nef (nM)", "Nef19 (nM)"]):
            g = g.sort_values("Time (Sec)")
            t = g["Time (Sec)"].to_numpy(float)
            lab = KF.bursts(t, 900)
            B = []
            for b in np.unique(lab):
                s = g[lab == b]
                y = s[col].to_numpy(float)
                e = s[col.replace("density", "density_err")].to_numpy(float)
                w = 1 / np.maximum(e, 1e-9) ** 2
                mu = float(np.sum(w * y) / np.sum(w))
                sd = float(np.std(y, ddof=1) / math.sqrt(len(y))) if len(y) > 1 else float(e[0])
                B.append((float(s["Time (Sec)"].mean()), mu, max(sd, 1.0 / math.sqrt(np.sum(w)))))
            C = AN.PHAGE_FRACTION * ab * 1e-9
            for (t1, y1, e1), (t2, y2, e2) in zip(B[:-1], B[1:]):
                if t2 - t1 < 600:
                    continue
                out.append({"system": sysname, "Nef_nM": ag, "Nef19_nM": ab, "t_mid_h": (t1 + t2) / 2 / 3600, "dt_h": (t2 - t1) / 3600,
                            "rho_mid": (y1 + y2) / 2, "rate_um2_s": (y2 - y1) / (t2 - t1), "rate_err": math.hypot(e1, e2) / (t2 - t1),
                            "k_app": (y2 - y1) / (t2 - t1) / C, "k_app_err": math.hypot(e1, e2) / (t2 - t1) / C})
    return pd.DataFrame(out)


def conc_scaling(P: pd.DataFrame, nboot: int = 2000, seed: int = 0) -> dict:
    """Specific density / C vs C at fixed time windows (0.4 nM Nef, 95 nm): log-log slope 0 means density proportional
    to concentration (no saturation or crowding); a negative slope means sub-linear growth."""
    q = P[np.isfinite(P.specific_density_S2) & np.isclose(P["Nef (nM)"], 0.4) & (P.Modality == "95nm")].copy()
    wins = {"first 20 min": (0, 1200), "3-4 h": (10800, 14400), "17-28 h": (61200, 100800)}
    rng = np.random.default_rng(seed)
    rows, out = [], {}
    for w, (t0, t1) in wins.items():
        s = q[(q["Time (Sec)"] >= t0) & (q["Time (Sec)"] < t1)]
        if s["Nef19 (nM)"].nunique() < 3:
            continue
        g = s.groupby("Nef19 (nM)")
        for ab, gg in g:
            C = AN.PHAGE_FRACTION * ab * 1e-9
            v = gg.specific_density_S2.to_numpy(float)
            mu = float(np.mean(v))
            se = float(np.std(v, ddof=1) / math.sqrt(len(v))) if len(v) > 1 else float(gg.specific_density_err_S2.iloc[0])
            rows.append({"window": w, "Nef19_nM": ab, "n": len(v), "t_mean_h": float(gg["Time (Sec)"].mean() / 3600), "rho": mu, "rho_err": se,
                         "rho_over_C": mu / C, "rho_over_C_err": se / C})
        Bw = pd.DataFrame([r for r in rows if r["window"] == w])
        Bw = Bw[Bw.rho > 0]
        if len(Bw) < 3:
            continue
        X, Y = np.log10(Bw.Nef19_nM.to_numpy(float)), np.log10(Bw.rho_over_C.to_numpy(float))
        sl, ic = np.polyfit(X, Y, 1)
        bs = []
        groups = {ab: gg.specific_density_S2.to_numpy(float) for ab, gg in g}
        for _ in range(nboot):
            xs, ys = [], []
            for ab, v in groups.items():
                mu = np.mean(rng.choice(v, len(v)))
                if mu > 0:
                    xs.append(math.log10(ab))
                    ys.append(math.log10(mu / (AN.PHAGE_FRACTION * ab * 1e-9)))
            if len(xs) >= 3:
                bs.append(np.polyfit(xs, ys, 1)[0])
        # saturation fit within the window: rho(C) = s_max (1 - exp(-beta C)) (Langmuir at a common time, koff ~ 0)
        def _sat(cc, rr, ee):
            def f(p):
                return (p[0] * -np.expm1(-p[1] * cc) - rr) / ee
            o = least_squares(f, [3 * rr.max(), rr.min() / cc.min() / max(3 * rr.max(), 1e-9)], bounds=([rr.max() * 0.5, 1e-12], [1e7, 1e6]), loss="soft_l1")
            return o.x
        cc = Bw.Nef19_nM.to_numpy(float)
        rr = Bw.rho.to_numpy(float)
        ee = np.sqrt(Bw.rho_err.to_numpy(float) ** 2 + (0.1 * rr) ** 2)
        smax, beta = _sat(cc, rr, ee)
        sb = []
        for _ in range(300):
            mus, cs_, es_ = [], [], []
            for ab, v in groups.items():
                mu = np.mean(rng.choice(v, len(v)))
                if mu > 0:
                    mus.append(mu); cs_.append(ab); es_.append(max(np.std(v, ddof=1) / math.sqrt(len(v)) if len(v) > 1 else 0.1 * mu, 0.1 * mu))
            if len(mus) >= 3:
                sb.append(_sat(np.asarray(cs_), np.asarray(mus), np.asarray(es_))[0])
        out[w] = {"slope": float(sl), "intercept": float(ic), "ci": [float(np.percentile(bs, 2.5)), float(np.percentile(bs, 97.5))],
                  "s_max_um2": float(smax), "s_max_ci": [float(np.percentile(sb, 2.5)), float(np.percentile(sb, 97.5))] if sb else None,
                  "linear_range_note": "rho/C ratio max/min over 0.1-2 nM: " + (f"{(Bw[(Bw.Nef19_nM >= 0.1) & (Bw.Nef19_nM <= 2)].rho_over_C.max() / Bw[(Bw.Nef19_nM >= 0.1) & (Bw.Nef19_nM <= 2)].rho_over_C.min()):.2f}" if ((Bw.Nef19_nM >= 0.1) & (Bw.Nef19_nM <= 2)).sum() >= 2 else "n/a"),
                  "n_conc": int(len(Bw)), "conc_range_nM": [float(Bw.Nef19_nM.min()), float(Bw.Nef19_nM.max())],
                  "density_range_um2": [float(Bw.rho.min()), float(Bw.rho.max())]}
    return {"windows": out, "bursts": pd.DataFrame(rows)}


def fit_rate_models(R: pd.DataFrame) -> dict:
    q = R[(R.rho_mid > 0) & np.isfinite(R.k_app) & (R.k_app_err > 0)]
    x, y, e = q.rho_mid.to_numpy(float), q.k_app.to_numpy(float), q.k_app_err.to_numpy(float)
    e = np.sqrt(e ** 2 + (0.1 * np.abs(y)) ** 2)
    res = {"n": int(len(q))}
    if len(q) < 4:
        return res

    def aicc(rss, k, n):
        return n * math.log(rss / n) + 2 * k + 2 * k * (k + 1) / max(n - k - 1, 1)

    models = {
        "no crowding (constant)": (lambda p, x: p[0] * np.ones_like(x), [np.median(y)]),
        "site blocking 1 - rho/s_max": (lambda p, x: p[0] * (1 - x / p[1]), [np.median(y), 10 * x.max()]),
        "RSA of disks (Schaaf-Talbot), footprint a": (lambda p, x: p[0] * schaaf_talbot(x * p[1]), [np.median(y), 0.05 / x.max()]),
    }
    for name, (f, p0) in models.items():
        try:
            o = least_squares(lambda p: (f(p, x) - y) / e, p0, loss="soft_l1", f_scale=1.0,
                              bounds=([0.0] + [1e-9] * (len(p0) - 1), [np.inf] * len(p0)))
            rss = float(np.sum(((f(o.x, x) - y) / e) ** 2))
            res[name] = {"params": o.x.tolist(), "chi2": rss, "aicc": aicc(rss, len(p0), len(x))}
        except Exception as exc:
            res[name] = {"error": str(exc)}
    # Spearman between k_app and density (model free)
    from scipy.stats import spearmanr

    rs = spearmanr(x, y)
    res["spearman_rho"], res["spearman_p"] = float(rs.correlation), float(rs.pvalue)
    return res


# ============================================================================ depth pairs (orientation)
def depth_pairs(d: pd.DataFrame, m: dict, P: pd.DataFrame, ff: dict, bgm: dict, out_dir: str, cal: pd.DataFrame) -> pd.DataFrame:
    """84 nm movies paired with the nearest 95 nm movie of the same well and condition (< 5 min apart)."""
    yy, xx = np.mgrid[0:300, 0:300]
    Fs = AN.F_map(ff, xx * 4 + 2.0, yy * 4 + 2.0)
    same_pos = set()
    fp = os.path.join(out_dir, "fov_identity_pairs.csv")
    if os.path.exists(fp):
        pr = pd.read_csv(fp)
        for _, q in pr[(pr.ncc > 0.4) & ~pr.zero_shift.astype(bool)].iterrows():
            same_pos.add((int(q.a), int(q.b)))
            same_pos.add((int(q.b), int(q.a)))

    def signal(r):
        z = m[r]
        rr = d.loc[d.row == r].iloc[0]
        hs, ws = z["mean_small"].shape
        c0 = (int(z["shape"][1]) - 600) // 2 // 4
        c = slice(c0, c0 + 150)
        bmap, bsd, _ = AN.lookup_bg(bgm, rr.day, rr.Modality, rr.exposure_ms, float(rr["Nef19 (nM)"]))
        return (float(((z["mean_small"] - bmap[:hs, :ws])[c, c] / Fs[:hs, :ws][c, c]).mean()) / rr.exposure_ms * 200.0, float(bsd),
                float(bmap[c, c].mean()) / rr.exposure_ms * 200.0)

    q = d[d.measured & d.Modality.isin(["84nm", "95nm"])]
    rows = []
    for _, r84 in q[q.Modality == "84nm"].iterrows():
        c = q[(q.Modality == "95nm") & (q.Date == r84.Date) & np.isclose(q["Nef (nM)"], r84["Nef (nM)"]) & np.isclose(q["Nef19 (nM)"], r84["Nef19 (nM)"])
              & (q.exposure_ms == r84.exposure_ms)]
        if not len(c):
            continue
        dtv = (c["Time (Sec)"] - r84["Time (Sec)"]).abs()
        if dtv.min() > 300:
            continue
        r95 = c.loc[dtv.idxmin()]
        s84, b84, B84 = signal(r84.row)
        s95, b95, B95 = signal(r95.row)
        I84, _, _ = AN.lookup_I1(cal, r84.day, "84nm", 200.0)
        I95, _, _ = AN.lookup_I1(cal, r95.day, "95nm", 200.0)
        rows.append({"row_84": int(r84.row), "row_95": int(r95.row), "dt_s": float(dtv.min()), "same_position": (int(r84.row), int(r95.row)) in same_pos,
                     "signal_84": s84, "signal_95": s95, "signal_95_over_bg_sd": s95 / b95 if b95 > 0 else np.nan,
                     "background_84": B84, "background_95": B95, "signal_over_background_84": s84 / B84 if B84 > 0 else np.nan,
                     "ratio_84_95": s84 / s95 if s95 > 0 else np.nan, "single_phage_ratio": I84 / I95,
                     "density_95": float(P.loc[r95.row, "Density"]), "resolved_95": bool(P.loc[r95.row, "resolved"]),
                     "control": bool(r84["Nef (nM)"] <= 0), "Nef_nM": float(r84["Nef (nM)"])})
    return pd.DataFrame(rows)


# ============================================================================ figures
def figures(fig_dir, P, S, Dy, gpair, R, rfit, ics_df, dp, msd_pool, fluct_pool, overlap, null1, gain, scaling):
    plt = _style()
    os.makedirs(fig_dir, exist_ok=True)
    res = P.resolved.astype(bool)
    ctl = P["Nef (nM)"] <= 0

    # ---------------- C1 counting crowding
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    x, y = S.centre_density, S.centre_spot_density
    k = (x > 0.01) & (y > 0)
    ax[0].loglog(x[k & res], y[k & res], "o", ms=3.5, color=BLUE, alpha=0.7, label="resolved fields")
    ax[0].loglog(x[k & ~res], y[k & ~res], "^", ms=3.5, color=ORANGE, alpha=0.7, label="dense fields")
    gx = np.logspace(-2, 4.6, 200)
    b0, a_ = overlap.get("b0", np.nan), overlap.get("a_um2", np.nan)
    if np.isfinite(b0) and np.isfinite(a_):
        ax[0].loglog(gx, b0 * gx, ":", color=INK2, lw=1.1, label="no merging (spots ∝ intensity)")
        ax[0].loglog(gx, -np.expm1(-b0 * a_ * gx) / a_, "-", color=INK, lw=1.5,
                     label=f"random merging, resolution d = {overlap['d_nm']:.0f} nm")
    ax[0].set_ylim(1e-3, 30)
    ax[0].set_xlabel("phage density from intensity (µm⁻², central 41 × 41 µm)")
    ax[0].set_ylabel("detected phage spots per µm²")
    ax[0].set_title("A  detected spots saturate")
    ax[0].legend(fontsize=8.5, loc="upper left")
    b = S.spot_brightness_mean_I1
    k2 = (x > 0.01) & np.isfinite(b)
    ax[1].semilogx(x[k2 & res], b[k2 & res], "o", ms=3.5, color=BLUE, alpha=0.7, label="resolved")
    ax[1].semilogx(x[k2 & ~res], b[k2 & ~res], "^", ms=3.5, color=ORANGE, alpha=0.7, label="dense")
    if np.isfinite(b0) and np.isfinite(a_):
        lam = b0 * a_ * gx
        ax[1].semilogx(gx, np.where(lam > 1e-9, lam / -np.expm1(-np.maximum(lam, 1e-12)), 1.0), "-", color=INK, lw=1.5, label="random merging (same fit)")
    ax[1].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[1].set_ylim(0, 8)
    ax[1].set_xlabel("phage density from intensity (µm⁻²)")
    ax[1].set_ylabel("mean spot brightness / single-phage brightness I₁")
    ax[1].set_title("B  phages per detected spot")
    ax[1].legend(fontsize=9, loc="upper left")
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "C1_counting_overlap.png"), facecolor="white")
    plt.close(fig)

    # ---------------- C2 pair correlation + Clark-Evans
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    r = np.asarray(gpair["r_um"])
    for grp, col in (("antigen", BLUE), ("control", GREY)):
        g = np.asarray(gpair["g"][grp], float)
        e = np.asarray(gpair["g_err"][grp], float)
        ax[0].errorbar(r, g, yerr=e, fmt="o-", ms=3.5, lw=1, color=col, label=f"{'on Nef' if grp == 'antigen' else '0 nM Nef'} ({gpair['pairs'][grp]:.0f} pairs)")
    ax[0].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[0].axvline(L_M13_UM, color=INK2, lw=0.8, ls=":")
    ax[0].text(L_M13_UM + 0.03, ax[0].get_ylim()[1] * 0.9 if ax[0].get_ylim()[1] < 5 else 2.5, "M13 length", fontsize=8.5, color=INK2)
    ax[0].set_xlabel("distance between phages r (µm)")
    ax[0].set_ylabel("pair correlation g(r)")
    ax[0].set_title("A  arrangement of resolved phages")
    ax[0].legend(fontsize=9)
    ce = S.clark_evans_R
    k = np.isfinite(ce)
    ax[1].semilogx(S.centre_spot_density[k & ~ctl], ce[k & ~ctl], "o", ms=4, color=BLUE, alpha=0.75, label="on Nef")
    ax[1].semilogx(S.centre_spot_density[k & ctl], ce[k & ctl], "s", ms=4, color=GREY, alpha=0.85, label="0 nM Nef")
    ax[1].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[1].set_xlabel("phage spots per µm²")
    ax[1].set_ylabel("Clark–Evans R (1 = random, <1 clustered, >1 regular)")
    ax[1].set_title("B  nearest-neighbour test per movie")
    ax[1].legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "C2_pair_correlation.png"), facecolor="white")
    plt.close(fig)

    # ---------------- C3 ICS
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    q = ics_df
    k = np.isfinite(q.ics_density_roi) & (q.Density > 0.01)
    for sel, mk, col, lab in ((k & q.resolved & ~q.control, "o", BLUE, "resolved, on Nef"), (k & ~q.resolved & ~q.control, "^", ORANGE, "dense, on Nef"),
                              (k & q.control, "s", GREY, "0 nM Nef")):
        ax[0].loglog(q.Density[sel], q.ics_density_roi[sel], mk, ms=3.8, color=col, alpha=0.75, label=lab)
    gx = np.logspace(-2, 4.5, 50)
    ax[0].loglog(gx, gx, ":", color=INK2, lw=1)
    ax[0].set_xlabel("density from intensity / I₁ (µm⁻²)")
    ax[0].set_ylabel("density from ICS (µm⁻²)")
    ax[0].set_title("A  two independent counts of the ROI")
    ax[0].legend(fontsize=9)
    kk = np.isfinite(q.ics_brightness_ratio_roi) & (q.Density > 0.01)
    for sel, mk, col, lab in ((kk & q.resolved & ~q.control, "o", BLUE, "resolved, on Nef"), (kk & ~q.resolved & ~q.control, "^", ORANGE, "dense, on Nef"),
                              (kk & q.control, "s", GREY, "0 nM Nef")):
        ax[1].loglog(q.Density[sel], q.ics_brightness_ratio_roi[sel], mk, ms=3.8, color=col, alpha=0.75, label=lab)
    ax[1].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[1].set_xlabel("density from intensity / I₁ (µm⁻²)")
    ax[1].set_ylabel("ICS brightness per emitter / I₁(1+CV²)")
    ax[1].set_title("B  are the emitters single phages?")
    ax[1].legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "C3_ics.png"), facecolor="white")
    plt.close(fig)

    # ---------------- C4 binding vs concentration and density
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    cmap = plt.get_cmap("viridis")
    B = scaling.get("bursts", pd.DataFrame())
    wins = scaling.get("windows", {})
    wcol = {w: c for w, c in zip(wins, [BLUE, AQUA, ORANGE, VIOLET])}
    for w, info in wins.items():
        s = B[B.window == w]
        if not len(s):
            continue
        ax[0].errorbar(s.Nef19_nM, s.rho_over_C, yerr=s.rho_over_C_err, fmt="o", ms=5, lw=0.9, color=wcol[w],
                       label=f"{w}: slope {info['slope']:.2f} [{info['ci'][0]:.2f}, {info['ci'][1]:.2f}]")
        cc = np.logspace(np.log10(s.Nef19_nM.min()), np.log10(s.Nef19_nM.max()), 20)
        ax[0].plot(cc, 10 ** info["intercept"] * cc ** info["slope"], "-", color=wcol[w], lw=1)
    ax[0].set_xscale("log")
    ax[0].set_yscale("log")
    ax[0].set_xlabel("phage (Nef19) concentration (nM)")
    ax[0].set_ylabel("specific density / active phage conc. (µm⁻² M⁻¹)")
    ax[0].set_title("A  density ∝ concentration? (0.4 nM Nef, 95 nm)")
    ax[0].legend(fontsize=8, title="slope of log(density) vs log(conc.) minus 1", title_fontsize=8, loc="lower left")
    if len(R):
        abs_ = sorted(R.Nef19_nM.unique())
        pos = R[(R.rho_mid > 0) & (R.k_app > 0)]
        for i, ab in enumerate(abs_):
            s = pos[pos.Nef19_nM == ab]
            ax[1].errorbar(s.rho_mid, s.k_app, yerr=np.minimum(s.k_app_err, s.k_app * 0.95), fmt="o", ms=4, lw=0.8,
                           color=cmap(i / max(len(abs_) - 1, 1)), label=f"{ab:g} nM")
        gx = np.logspace(np.log10(max(pos.rho_mid.min(), 0.1)), np.log10(pos.rho_mid.max() * 1.5), 200)
        for name, ls in (("no crowding (constant)", ":"), ("site blocking 1 - rho/s_max", "--"), ("RSA of disks (Schaaf-Talbot), footprint a", "-")):
            pf = rfit.get(name, {})
            if "params" not in pf:
                continue
            p_ = pf["params"]
            yv = p_[0] * np.ones_like(gx) if name.startswith("no") else (p_[0] * (1 - gx / p_[1]) if name.startswith("site") else p_[0] * schaaf_talbot(gx * p_[1]))
            ok = yv > 0
            ax[1].plot(gx[ok], yv[ok], ls, color=INK, lw=1.2, label=f"{name.split(' (')[0]} (AICc {pf['aicc']:.0f})")
        nneg = int(((R.rho_mid > 0) & (R.k_app <= 0)).sum())
        ax[1].set_xscale("log")
        ax[1].set_yscale("log")
        ax[1].set_xlabel("specific density between two bursts (µm⁻²)")
        ax[1].set_ylabel("binding rate / active phage conc. (µm⁻² s⁻¹ M⁻¹)")
        ax[1].set_title("B  binding rate vs bound density")
        if nneg:
            ax[1].text(0.98, 0.02, f"{nneg} negative rate(s) not shown", transform=ax[1].transAxes, ha="right", fontsize=8, color=INK2)
        ax[1].legend(fontsize=7, ncol=2, loc="lower left")
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "C4_binding_vs_concentration_and_density.png"), facecolor="white")
    plt.close(fig)

    # ---------------- C5 depth ratio
    if len(dp):
        fig, ax = plt.subplots(figsize=(6.4, 4.3))
        k = np.isfinite(dp.ratio_84_95) & (dp.density_95 > 0) & (dp.signal_95_over_bg_sd > 5)
        rel = dp.ratio_84_95 / dp.single_phage_ratio
        for sel, mk, col, lab in ((k & dp.resolved_95 & ~dp.control, "o", BLUE, "resolved, on Nef"), (k & ~dp.resolved_95 & ~dp.control, "^", ORANGE, "dense, on Nef"),
                                  (k & dp.control, "s", GREY, "0 nM Nef")):
            sp_ = sel & dp.same_position
            ax.semilogx(dp.density_95[sel & ~dp.same_position], rel[sel & ~dp.same_position], mk, ms=4.5, alpha=0.8, color=col, mfc="none", label=lab + " (other field)")
            ax.semilogx(dp.density_95[sp_], rel[sp_], mk, ms=4.5, alpha=0.85, color=col, label=lab + " (same field)")
        ax.axhline(1, color=INK2, lw=0.8, ls="--")
        ax.axhline(84 / 95, color=INK2, lw=0.8, ls=":")
        ax.text(0.02, 0.03, "dashed: same depth response as single phages;  dotted: upright rods (ratio of depths)",
                transform=ax.transAxes, fontsize=7.5, color=INK2)
        ax.set_xlabel("density at 95 nm (µm⁻²)")
        ax.set_ylabel("(S₈₄ / S₉₅) / (I₁,₈₄ / I₁,₉₅)")
        ax.set_title("Signal at two TIRF depths, < 5 min apart")
        ax.legend(fontsize=7.5, loc="upper left")
        fig.tight_layout()
        fig.savefig(os.path.join(fig_dir, "C5_depth_ratio.png"), facecolor="white")
        plt.close(fig)

    # ---------------- D1 persistence / events
    J = Dy.join(P[["Nef (nM)", "Nef19 (nM)", "resolved", "Density"]], how="left")
    J = J[J.resolved.astype(bool) & np.isfinite(J.get("frac_persistent", pd.Series(dtype=float)))]
    if len(J):
        fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
        J["grp"] = np.where(J["Nef (nM)"] <= 0, "0 nM Nef", "on Nef")
        cats = ["frac_persistent", "frac_landing", "frac_departing", "frac_transient", "frac_other"]
        labs = ["bound all 4 s", "landed", "left", "short visit", "other"]
        cols = [BLUE, AQUA, ORANGE, VIOLET, GREY]
        gm = J.groupby("grp")[cats].median()
        bottom = np.zeros(len(gm))
        for c, l, col in zip(cats, labs, cols):
            ax[0].bar(gm.index, 100 * gm[c], bottom=bottom, color=col, label=l, width=0.55, edgecolor="white", linewidth=1.5)
            bottom += 100 * gm[c].to_numpy()
        ax[0].set_ylabel("share of phage spots (%, median over movies)")
        ax[0].set_title("A  what single phages do during 4 s")
        ax[0].set_xlim(-0.6, 2.7)
        ax[0].legend(fontsize=9, loc="center right")
        ax[0].grid(axis="x")
        for grp, mk, col in (("on Nef", "o", BLUE), ("0 nM Nef", "s", GREY)):
            s = J[J.grp == grp]
            ax[1].loglog(s["Nef19 (nM)"] * np.exp(np.random.default_rng(1).normal(0, 0.08, len(s))), s.departure_rate_per_phage_s.clip(lower=1e-4), mk,
                         ms=4, alpha=0.75, color=col, label=f"{grp}: leaving per bound phage")
        ax[1].set_xlabel("phage (Nef19) concentration (nM)")
        ax[1].set_ylabel("departures per bound phage per s")
        ax[1].set_title("B  departure rate on the seconds scale")
        ax[1].legend(fontsize=9)
        fig.tight_layout()
        fig.savefig(os.path.join(fig_dir, "D1_single_phage_events.png"), facecolor="white")
        plt.close(fig)

    # ---------------- D2 mobility and intensity fluctuations
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    for grp, col in (("antigen", BLUE), ("control", GREY)):
        M = np.asarray(msd_pool[grp])
        if len(M):
            lag_s = np.arange(1, M.shape[1] + 1) * FRAME_S
            med = np.median(M, axis=0)
            lo, hi = np.percentile(M, [25, 75], axis=0)
            ax[0].fill_between(lag_s, lo, hi, color=col, alpha=0.18)
            ax[0].plot(lag_s, med, "o-", color=col, ms=4, label=f"{'on Nef' if grp == 'antigen' else '0 nM Nef'} (n = {len(M)})")
    ax[0].set_xlabel("time lag (s)")
    ax[0].set_ylabel("mean squared displacement (nm²)")
    ax[0].set_title("A  lateral motion of bound phages")
    ax[0].legend(fontsize=9)
    for grp, col in (("antigen", BLUE), ("control", GREY)):
        v = np.asarray(fluct_pool[grp])
        if len(v):
            ax[1].hist(np.clip(v, 0, 8), bins=60, range=(0, 8), density=True, histtype="step", lw=1.6, color=col,
                       label=f"{'on Nef' if grp == 'antigen' else '0 nM Nef'} (median {np.median(v):.2f})")
    ax[1].axvline(1, color=INK2, lw=0.8, ls="--")
    ax[1].set_xlabel("intensity variance of a bound phage / shot-noise variance")
    ax[1].set_ylabel("probability density")
    ax[1].set_title("B  intensity fluctuations over 20 frames")
    ax[1].legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "D2_mobility_fluctuations.png"), facecolor="white")
    plt.close(fig)

    # ---------------- D3 dense fields: number fluctuations and pixel correlation
    J = Dy.join(P[["Nef (nM)", "Nef19 (nM)", "resolved", "Density", "Total Count"]], how="left")
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    k = np.isfinite(J.roi_sum_var_over_shot) & (J.Density > 0)
    for sel, mk, col, lab in ((k & J.resolved & (J["Nef (nM)"] > 0), "o", BLUE, "resolved, on Nef"), (k & ~J.resolved & (J["Nef (nM)"] > 0), "^", ORANGE, "dense, on Nef"),
                              (k & (J["Nef (nM)"] <= 0), "s", GREY, "0 nM Nef")):
        ax[0].loglog(J.Density[sel], J.roi_sum_var_over_shot[sel], mk, ms=3.8, alpha=0.75, color=col, label=lab)
    ax[0].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[0].set_xlabel("ROI density (µm⁻²)")
    ax[0].set_ylabel("variance of ROI total over 20 frames / shot noise")
    ax[0].set_title("A  number fluctuations of bound phages")
    ax[0].legend(fontsize=9)
    k = np.isfinite(J.lag1_roi_minus_null) & (J.Density > 0)
    for sel, mk, col, lab in ((k & J.resolved & (J["Nef (nM)"] > 0), "o", BLUE, "resolved, on Nef"), (k & ~J.resolved & (J["Nef (nM)"] > 0), "^", ORANGE, "dense, on Nef"),
                              (k & (J["Nef (nM)"] <= 0), "s", GREY, "0 nM Nef")):
        ax[1].semilogx(J.Density[sel], J.lag1_roi_minus_null[sel], mk, ms=3.8, alpha=0.75, color=col, label=lab)
    ax[1].axhline(0, color=INK2, lw=0.8, ls="--")
    ax[1].set_xlabel("ROI density (µm⁻²)")
    ax[1].set_ylabel("pixel correlation at 0.2 s lag (minus white-noise value)")
    ax[1].set_title("B  slow intensity changes at the pixel level")
    ax[1].legend(fontsize=9)
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "D3_dense_fluctuations.png"), facecolor="white")
    plt.close(fig)

    # ---------------- W1 ROI vs whole field
    fig, ax = plt.subplots(1, 2, figsize=(11, 4.3))
    J = S.join(P[["Density", "Density_err", "resolved", "Nef (nM)"]], how="left")
    k = (J.Density > 0.01) & (J.wf_density > 0.01)
    for sel, mk, col, lab in ((k & J.resolved, "o", BLUE, "resolved"), (k & ~J.resolved, "^", ORANGE, "dense")):
        ax[0].loglog(J.Density[sel], J.wf_density[sel], mk, ms=3.8, alpha=0.75, color=col, label=lab)
    ax[0].loglog(gx := np.logspace(-2, 4.6, 20), gx, ":", color=INK2)
    ax[0].set_xlabel("ROI density (µm⁻², 47.6 µm²)")
    ax[0].set_ylabel("whole-field density (µm⁻², 6,856 µm²)")
    ax[0].set_title("A  is the ROI representative of the field?")
    ax[0].legend(fontsize=9)
    re_roi = (J.Density_err / J.Density).where(J.Density > 0)
    re_wf = (J.wf_density_err_tot / J.wf_density).where(J.wf_density > 0)
    kk = np.isfinite(re_roi) & np.isfinite(re_wf)
    ax[1].loglog(J.wf_density[kk & J.resolved], re_roi[kk & J.resolved], "o", ms=3.5, color=BLUE, alpha=0.6, label="ROI, resolved")
    ax[1].loglog(J.wf_density[kk & J.resolved], re_wf[kk & J.resolved], "o", ms=3.5, mfc="none", color=BLUE, alpha=0.8, label="whole field, resolved")
    ax[1].loglog(J.wf_density[kk & ~J.resolved], re_roi[kk & ~J.resolved], "^", ms=3.5, color=ORANGE, alpha=0.6, label="ROI, dense")
    ax[1].loglog(J.wf_density[kk & ~J.resolved], re_wf[kk & ~J.resolved], "^", ms=3.5, mfc="none", color=ORANGE, alpha=0.8, label="whole field, dense")
    ax[1].axhline(1, color=INK2, lw=0.8, ls="--")
    ax[1].set_xlabel("whole-field density (µm⁻²)")
    ax[1].set_ylabel("relative error (s.d. / value)")
    ax[1].set_title("B  precision gained by using the whole field")
    ax[1].legend(fontsize=8.5)
    fig.tight_layout()
    fig.savefig(os.path.join(fig_dir, "W1_roi_vs_whole_field.png"), facecolor="white")
    plt.close(fig)


# ============================================================================ main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sheet")
    ap.add_argument("--work", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    out_dir = os.path.join(a.out, "crowding_dynamics")
    os.makedirs(out_dir, exist_ok=True)
    d, m = AN.load(a.sheet, a.work)
    P = pd.read_csv(os.path.join(a.out, "phage_roi_predictions.csv"))
    P["row"] = np.arange(len(P))
    P = P.set_index("row", drop=False)
    P["resolved"] = P.resolved.astype(bool)
    P["control"] = P["Nef (nM)"] <= 0
    P["day"] = P.Date.astype(str)
    ff = AN.flat_field(d, m)
    cal = AN.single_phage(d, m, ff)
    bgm = AN.background_maps(d, m)
    summary = {}
    # gain (counts per photo-electron equivalent) from background pixels of resolved low-background movies
    gains = []
    for _, r in d[d.resolved & d.measured & (d.exposure_ms == 200)].iterrows():
        f = os.path.join(a.work, "dynamics", f"{int(r.row):04d}.npz")
        if os.path.exists(f):
            z = np.load(f)
            if len(z["ptc_bg_mean"]) > 4 and np.ptp(z["ptc_bg_mean"]) > 5:
                gains.append(np.polyfit(z["ptc_bg_mean"], z["ptc_bg_var"], 1)[0])
    gain = float(np.median(gains)) if gains else 1.7
    summary["gain_counts_per_e"] = {"median": gain, "iqr": [float(np.percentile(gains, 25)), float(np.percentile(gains, 75))] if gains else None, "n_movies": len(gains)}
    null = lag_null(20)
    summary["lag_correlation_white_noise_null"] = null.tolist()
    print(f"gain {gain:.3f} (n={len(gains)}), white-noise lag-1 null {null[0]:.4f}", flush=True)

    # ---- spatial / counting
    S, gpair = spatial_rows(d, m, ff, cal, bgm, P)
    print("spatial done", flush=True)
    het = {}
    J0 = S.join(P[["Date", "Modality", "exposure_ms", "Nef (nM)", "Nef19 (nM)", "Time (Sec)", "resolved"]])
    for regime, sub in (("resolved", J0[J0.resolved]), ("dense", J0[~J0.resolved])):
        groups = []
        for _, g in sub.groupby(["Date", "Modality", "exposure_ms", "Nef (nM)", "Nef19 (nM)"]):
            lab = KF.bursts(g["Time (Sec)"].to_numpy(float), 900)
            for b in np.unique(lab):
                s_ = g[lab == b]
                groups.append((s_.wf_density.to_numpy(float), s_.wf_density_err.to_numpy(float)))
        het[regime] = KF.heterogeneity(groups)
    cvec = np.where(J0.resolved, het["resolved"]["c"], het["dense"]["c"])
    S["wf_density_err_tot"] = np.sqrt(S.wf_density_err ** 2 + (cvec * S.wf_density.clip(lower=0)) ** 2)
    summary["whole_field_heterogeneity"] = {k: {"c": float(v["c"]), "n_bursts": int(v["n_bursts"])} for k, v in het.items()}
    Pd = P.Density.reindex(J0.index)
    summary["roi_vs_whole_field"] = {
        "spearman": float(J0.wf_density.corr(Pd, method="spearman")),
        "median_ratio_roi_over_wf_dense": float((Pd / J0.wf_density)[~J0.resolved & (J0.wf_density > 1)].median()),
        "median_ratio_roi_over_wf_resolved": float((Pd / J0.wf_density)[J0.resolved & (J0.wf_density > 0.3)].median())}
    # Cluster model: phages (density b0 * rho_int) closer than the counter's resolution merge into one spot.
    # Spots = clusters: rho_spot = (1 - exp(-lam)) / a, mean phages per spot = lam / (1 - exp(-lam)), lam = b0 rho_int a.
    q = S.join(P[["resolved"]])
    k = (q.centre_density > 0.05) & (q.centre_density < 300) & (q.centre_spot_density > 0) & np.isfinite(q.spot_brightness_mean_I1)
    x = q.centre_density[k].to_numpy(float)
    y1 = q.centre_spot_density[k].to_numpy(float)
    y2 = q.spot_brightness_mean_I1[k].to_numpy(float)

    def _resid(p):
        b0, a_ = p
        lam = b0 * x * a_
        m1 = -np.expm1(-lam) / a_
        m2 = np.where(lam > 1e-9, lam / -np.expm1(-np.maximum(lam, 1e-12)), 1.0)
        return np.concatenate([np.log(m1) - np.log(y1), np.log(m2) - np.log(np.clip(y2, 0.05, None))])

    o = least_squares(_resid, [0.1, 1.0], bounds=([1e-4, 1e-4], [10, 100]), loss="soft_l1", f_scale=0.3)
    b0, a_ = (float(v) for v in o.x)
    overlap = {"model": "clusters of randomly placed phages within the counter resolution area a",
               "b0": b0, "a_um2": a_, "d_nm": math.sqrt(a_ / math.pi) * 1000,
               "max_spot_density_um2": 1 / a_, "intensity_density_where_half_of_phages_merge": math.log(2) / (b0 * a_) if b0 * a_ > 0 else np.nan,
               "n_movies": int(k.sum())}
    lowres = q[q.resolved & (q.centre_density > 0.05)]
    overlap["spot_over_intensity_resolved_median"] = float(np.median(lowres.centre_spot_density / lowres.centre_density)) if len(lowres) else np.nan
    summary["counting_overlap"] = overlap
    summary["pair_correlation"] = gpair
    ce = S.clark_evans_R.dropna()
    summary["clark_evans"] = {"n": int(len(ce)), "median": float(ce.median()) if len(ce) else np.nan,
                              "antigen_median": float(S.clark_evans_R[~P.control.reindex(S.index)].median()),
                              "control_median": float(S.clark_evans_R[P.control.reindex(S.index)].median())}
    summary["spot_brightness"] = {
        "resolved_mean_I1_median": float(S.spot_brightness_mean_I1[P.resolved.reindex(S.index)].median()),
        "frac_ge2_resolved_median": float(S.frac_spots_ge2_I1[P.resolved.reindex(S.index)].median())}

    # ---- ICS
    ics_rows = []
    yy, xx = np.mgrid[0:300, 0:300]
    Fs = AN.F_map(ff, xx * 4 + 2.0, yy * 4 + 2.0)
    for _, r in d[d.measured].iterrows():
        f = os.path.join(a.work, "dynamics", f"{int(r.row):04d}.npz")
        if not os.path.exists(f):
            continue
        z = np.load(f)
        p = P.loc[r.row]
        bmap, _, _ = AN.lookup_bg(bgm, r.day, r.Modality, r.exposure_ms, float(r["Nef19 (nM)"]))
        x0, y0, x1, y1 = (int(v) for v in z["roi_box"])
        Bbox = float(bmap[y0 // 4:max(y1 // 4, y0 // 4 + 1), x0 // 4:max(x1 // 4, x0 // 4 + 1)].mean())
        Fbox = float(Fs[y0 // 4:max(y1 // 4, y0 // 4 + 1), x0 // 4:max(x1 // 4, x0 // 4 + 1)].mean())
        c0 = (int(m[r.row]["shape"][1]) - 600) // 2 // 4
        Bc = float(bmap[c0:c0 + 150, c0:c0 + 150].mean())
        Fc = float(Fs[c0:c0 + 150, c0:c0 + 150].mean())
        S_roi = float(z["mean_roi_box"]) - Bbox
        S_c = float(z["mean_centre"]) - Bc
        rho_r, I_r, sg_r, e_r = ics(z["acf_roi"], S_roi)
        rho_c, I_c, sg_c, e_c = ics(z["acf_centre"], S_c)
        ref = float(p.I1) * (1 + float(p.I1_cv) ** 2)
        ics_rows.append({"row": int(r.row), "ics_density_roi": rho_r / PXA, "ics_brightness_roi": I_r, "ics_sigma_px_roi": sg_r,
                         "ics_brightness_ratio_roi": I_r / (ref * Fbox) if np.isfinite(I_r) else np.nan, "ics_relerr_amp_roi": e_r,
                         "ics_density_centre": rho_c / PXA, "ics_brightness_ratio_centre": I_c / (ref * Fc) if np.isfinite(I_c) else np.nan,
                         "ics_sigma_px_centre": sg_c, "signal_roi_box": S_roi, "signal_centre": S_c})
    ics_df = pd.DataFrame(ics_rows).set_index("row").join(P[["Density", "resolved", "control", "Nef (nM)", "Nef19 (nM)"]])
    print(f"ICS done ({len(ics_df)} movies)", flush=True)

    def _ics_summary(sel):
        s = ics_df[sel & np.isfinite(ics_df.ics_density_roi) & (ics_df.Density > 0.05)]
        if not len(s):
            return {}
        rr = np.log10(s.ics_density_roi / s.Density)
        return {"n": int(len(s)), "median_ratio_ics_over_intensity": float(10 ** np.median(rr)),
                "iqr_ratio": [float(10 ** np.percentile(rr, 25)), float(10 ** np.percentile(rr, 75))],
                "median_brightness_ratio": float(s.ics_brightness_ratio_roi.median()),
                "spearman_brightness_vs_density": float(pd.Series(s.ics_brightness_ratio_roi.values).corr(pd.Series(s.Density.values), method="spearman"))}

    summary["ics"] = {"resolved_antigen": _ics_summary(ics_df.resolved & ~ics_df.control),
                      "dense_antigen": _ics_summary(~ics_df.resolved & ~ics_df.control),
                      "controls": _ics_summary(ics_df.control),
                      "dense_antigen_density_bins": {}}
    sd = ics_df[~ics_df.resolved & ~ics_df.control & np.isfinite(ics_df.ics_brightness_ratio_roi) & (ics_df.Density > 0)]
    for lo, hi in ((1, 30), (30, 300), (300, 3000), (3000, 1e6)):
        s = sd[(sd.Density >= lo) & (sd.Density < hi)]
        if len(s):
            summary["ics"]["dense_antigen_density_bins"][f"{lo:g}-{hi:g}"] = {
                "n": int(len(s)), "brightness_ratio_median": float(s.ics_brightness_ratio_roi.median()),
                "density_ratio_median": float((s.ics_density_roi / s.Density).median())}

    # ---- binding rate vs density
    scaling = conc_scaling(P)
    summary["density_vs_concentration_scaling"] = scaling["windows"]
    scaling["bursts"].to_csv(os.path.join(out_dir, "density_vs_concentration_bursts.csv"), index=False)
    R = rate_table(P)
    rfit = fit_rate_models(R[R.system.str.startswith("S2")]) if len(R) else {}
    summary["binding_rate_vs_density"] = rfit
    print("rate models", json.dumps({k: (v.get("aicc") if isinstance(v, dict) else v) for k, v in rfit.items()}), flush=True)

    # ---- depth pairs
    dp = depth_pairs(d, m, P, ff, bgm, a.out, cal)
    if len(dp):
        rel = (dp.ratio_84_95 / dp.single_phage_ratio).where(dp.signal_95_over_bg_sd > 5)
        summary["depth_pairs"] = {"n": int(len(dp)), "n_signal_gt_5sd": int(np.isfinite(rel).sum()), "n_same_position": int(dp.same_position.sum()),
                                  "single_phage_ratio": float(dp.single_phage_ratio.median())}
        for nm, sel in (("resolved_antigen", dp.resolved_95 & ~dp.control), ("dense_antigen", ~dp.resolved_95 & ~dp.control), ("controls", dp.control)):
            v = rel[sel & np.isfinite(rel)]
            summary["depth_pairs"][nm] = {"n": int(len(v)), "median": float(v.median()) if len(v) else np.nan,
                                          "iqr": [float(v.quantile(0.25)), float(v.quantile(0.75))] if len(v) else None}
        hi = ~dp.control & np.isfinite(rel) & (dp.signal_over_background_84 > 10)
        summary["depth_pairs"]["antigen_signal_gt_10x_background"] = {"n": int(hi.sum()), "median": float(rel[hi].median()) if hi.any() else np.nan,
                                                                      "iqr": [float(rel[hi].quantile(0.25)), float(rel[hi].quantile(0.75))] if hi.any() else None}
        v = dp[~dp.control & np.isfinite(rel) & (dp.density_95 > 0) & (dp.signal_95_over_bg_sd > 5)]
        summary["depth_pairs"]["spearman_vs_density_antigen"] = float(pd.Series((v.ratio_84_95 / v.single_phage_ratio).values).corr(pd.Series(v.density_95.values), method="spearman")) if len(v) > 3 else np.nan
        dp.to_csv(os.path.join(out_dir, "depth_pairs.csv"), index=False)

    # ---- dynamics
    Dy, msd_pool, fluct_pool = dyn_rows(d, a.work, ff, P, bgm, gain, float(null[0]), {k: v['shape'] for k, v in m.items()}, {k: v['bg_small'] for k, v in m.items()})
    print(f"dynamics summarised ({len(Dy)} movies)", flush=True)
    summary["msd_nm2"] = {}
    for grp_, M in msd_pool.items():
        M = np.asarray(M)
        if len(M):
            med = np.median(M, axis=0)
            summary["msd_nm2"][grp_] = {"lag_s": (np.arange(1, M.shape[1] + 1) * FRAME_S).tolist(), "median": med.tolist(),
                                        "q25": np.percentile(M, 25, axis=0).tolist(), "q75": np.percentile(M, 75, axis=0).tolist(),
                                        "n": int(len(M)), "confinement_rms_nm": float(math.sqrt(max(med[-1] - med[0], 0)))}
    J = Dy.join(P[["Nef (nM)", "Nef19 (nM)", "resolved", "Density", "control"]])
    dsum = {}
    for nm, sel in (("resolved_antigen", J.resolved & ~J.control), ("resolved_controls", J.resolved & J.control),
                    ("dense_antigen", ~J.resolved & ~J.control), ("dense_controls", ~J.resolved & J.control)):
        s = J[sel]
        dd_ = {"n_movies": int(len(s))}
        for c in ("frac_persistent", "frac_landing", "frac_departing", "frac_transient", "landing_rate_um2_s", "transient_rate_um2_s",
                  "departure_rate_per_phage_s", "D_median_um2_s", "loc_noise_nm", "frac_mobile", "fluct_excess_median", "fluct_excess_frac_gt2",
                  "spot_lag1_minus_null", "lag1_roi_minus_null", "lag1_bg_minus_null", "roi_sum_var_over_shot", "roi_numfluct_sdN_rel",
                  "roi_net_change_frac_per_s", "nb_roi_B_over_gain", "stage_drift_nm", "D_p90_um2_s"):
            if c in s and np.isfinite(s[c]).any():
                v = s[c][np.isfinite(s[c])]
                dd_[c] = {"median": float(v.median()), "iqr": [float(v.quantile(0.25)), float(v.quantile(0.75))], "n": int(len(v))}
        for c in ("n_landing", "n_departing", "n_transient", "n_phage_spots", "n_msd"):
            if c in s:
                dd_[c + "_total"] = int(np.nansum(s[c]))
        dsum[nm] = dd_
    summary["dynamics"] = dsum
    # expected arrival flux from the long-time kinetics (initial rate kon*smax) for comparison with landing events
    summary["dynamics"]["note_expected_flux"] = "landing_rate_um2_s is compared with kon*smax*C from the kinetics fit in the report"

    # ---- write tables
    S.to_csv(os.path.join(out_dir, "per_movie_spatial_and_whole_field.csv"))
    ics_df.to_csv(os.path.join(out_dir, "per_movie_ics.csv"))
    Dy.to_csv(os.path.join(out_dir, "per_movie_dynamics.csv"))
    R.to_csv(os.path.join(out_dir, "binding_rate_vs_density.csv"), index=False)
    with open(os.path.join(out_dir, "crowding_dynamics_summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1, default=lambda v: None if (isinstance(v, float) and not np.isfinite(v)) else str(v))
    figures(os.path.join(out_dir, "figures"), P, S, Dy, gpair, R, rfit, ics_df, dp, msd_pool, fluct_pool, overlap, float(null[0]), gain, scaling)
    print(json.dumps(summary, indent=1, default=str)[:6000], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
