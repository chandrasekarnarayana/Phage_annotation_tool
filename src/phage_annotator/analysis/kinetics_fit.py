"""Binding-kinetics fits following thesis section 4.4 (Eq. 4.39), with a measured error model.

Specific density of bound phages on an antigen surface (Langmuir, pseudo-first order)::

    sigma(t) = s_max * kon C / (kon C + koff) * (1 - exp(-(kon C + koff) (t + t_dead)))      (Eq. 4.39)

with ``C = f [Ab]`` (``f = 0.2``, thesis). Non-specific adsorption is measured on the 0 nM-antigen control at the
same phage concentration, fitted with ``A (1 - exp(-k (t + t_dead)))`` and subtracted (its uncertainty is
propagated, negative differences are kept). ``kon`` and ``koff`` are shared by all series of one antibody;
``s_max`` is shared by series with the same antigen surface density (it is the density of accessible sites).

Error of one movie: ``err^2 = err_count^2 + (c * rho)^2`` where ``c`` (relative field-to-field heterogeneity) is
estimated from bursts of fields of view imaged within minutes of each other (see :func:`heterogeneity`).
The global fit uses a soft-L1 loss (robust to single bad fields, which are flagged), and 95 % confidence
intervals come from a case bootstrap (movies resampled within each series, controls refitted every time).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

N_A = 6.02214076e23


def langmuir(t, smax, kon, koff, c_M, t_dead=0.0):
    t = np.asarray(t, float) + t_dead
    kobs = kon * c_M + koff
    return smax * (kon * c_M / kobs) * (1.0 - np.exp(-kobs * t))


def control_model(t, A, k, t_dead=0.0):
    return A * (1.0 - np.exp(-k * (np.asarray(t, float) + t_dead)))


# --------------------------------------------------------------------------- error model
def bursts(t: np.ndarray, gap: float = 900.0) -> np.ndarray:
    """Burst label of each time point: consecutive acquisitions less than ``gap`` seconds apart."""
    order = np.argsort(t)
    lab = np.zeros(len(t), int)
    k = 0
    for a, b in zip(order[:-1], order[1:]):
        if t[b] - t[a] > gap:
            k += 1
        lab[b] = k
    return lab


def heterogeneity(groups: Sequence[Tuple[np.ndarray, np.ndarray]]) -> Dict[str, float]:
    """Relative field-to-field scatter ``c`` beyond counting noise, from replicate bursts.

    ``groups``: (rho, err_count) arrays of fields imaged within one burst of one condition. For each burst with
    >= 3 fields: ``c^2 = (var(rho) - mean(err^2)) / mean(rho)^2``; the median over bursts is returned (>= 0).
    """
    vals, w = [], []
    for rho, e in groups:
        rho, e = np.asarray(rho, float), np.asarray(e, float)
        if len(rho) < 3 or np.mean(rho) <= 0:
            continue
        c2 = (np.var(rho, ddof=1) - np.mean(e ** 2)) / np.mean(rho) ** 2
        vals.append(c2)
        w.append(len(rho))
    if not vals:
        return {"c": 0.0, "n_bursts": 0}
    c2 = float(np.median(vals))
    return {"c": math.sqrt(max(c2, 0.0)), "n_bursts": len(vals), "c2_all": [float(v) for v in vals]}


# --------------------------------------------------------------------------- control fit
def fit_control(t, rho, err, t_dead: float = 0.0) -> dict:
    from scipy.optimize import curve_fit

    t, rho, err = (np.asarray(v, float) for v in (t, rho, err))
    ok = np.isfinite(t) & np.isfinite(rho) & np.isfinite(err)
    t, rho, err = t[ok], rho[ok], np.maximum(err[ok], 1e-9)
    if len(t) < 3:
        a = float(np.median(rho)) if len(rho) else 0.0
        return {"ok": False, "A": a, "k": 1.0, "cov": np.zeros((2, 2)), "n": int(len(t)), "const": True}
    best = None
    for k0 in (1e-5, 1e-4, 1e-3, 1e-2):
        try:
            p, cov = curve_fit(lambda tt, A, k: control_model(tt, A, k, t_dead), t, rho,
                               p0=(max(rho.max(), 1e-6), k0), sigma=err, absolute_sigma=True,
                               bounds=([0, 1e-7], [np.inf, 1.0]), maxfev=20000)
            r = np.sum(((control_model(t, *p, t_dead) - rho) / err) ** 2)
            if best is None or r < best[2]:
                best = (p, cov, r)
        except Exception:
            continue
    if best is None:
        return {"ok": False, "A": float(np.median(rho)), "k": 1.0, "cov": np.zeros((2, 2)), "n": int(len(t)), "const": True}
    p, cov, chi2 = best
    dof = max(1, len(t) - 2)
    return {"ok": True, "A": float(p[0]), "k": float(p[1]), "cov": cov * max(1.0, chi2 / dof), "chi2_red": float(chi2 / dof),
            "n": int(len(t)), "const": False}


def control_at(f: dict, t, t_dead: float = 0.0) -> Tuple[np.ndarray, np.ndarray]:
    """Control model and its standard error (delta method) at times ``t``."""
    t = np.asarray(t, float)
    if f.get("const"):
        v = np.full(len(t), f["A"])
        return v, np.zeros(len(t))
    A, k = f["A"], f["k"]
    tt = t + t_dead
    e = np.exp(-k * tt)
    val = A * (1 - e)
    J = np.stack([1 - e, A * tt * e], axis=1)
    var = np.einsum("ij,jk,ik->i", J, f["cov"], J)
    return val, np.sqrt(np.maximum(var, 0))


# --------------------------------------------------------------------------- global Eq. 4.39 fit
@dataclass
class Series:
    name: str
    t: np.ndarray
    rho: np.ndarray  # specific density (control subtracted)
    err: np.ndarray
    c_M: float
    smax_group: str
    files: List[str] = field(default_factory=list)


def _unpack(q, groups, fit_dead):
    G = len(groups)
    smax = {g: 10 ** q[i] for i, g in enumerate(groups)}
    kon, koff = 10 ** q[G], 10 ** q[G + 1]
    td = {g: float(q[G + 2 + i]) for i, g in enumerate(groups)} if fit_dead else None
    return smax, kon, koff, td


def fit_global(series: Sequence[Series], t_dead: float = 60.0, fit_dead: bool = False, loss: str = "soft_l1",
               x0: Optional[np.ndarray] = None, smax_max: float = 1e7, more_starts: bool = False) -> dict:
    """Shared kon / koff, one s_max per ``smax_group``; weighted robust least squares in log-parameters.

    ``smax_max`` (µm⁻²) is the upper bound of every s_max. When the data never approach saturation only the initial
    binding rate ``kon * s_max`` is identified; a physical ceiling (close packing) then turns kon into a lower bound.
    """
    from scipy.optimize import least_squares

    groups = sorted({s.smax_group for s in series})
    T = np.concatenate([s.t for s in series])
    Y = np.concatenate([s.rho for s in series])
    E = np.concatenate([s.err for s in series])
    C = np.concatenate([np.full(len(s.t), s.c_M) for s in series])
    Gi = np.concatenate([np.full(len(s.t), groups.index(s.smax_group)) for s in series])
    ok = np.isfinite(T) & np.isfinite(Y) & np.isfinite(E) & (C > 0)
    T, Y, E, C, Gi = T[ok], Y[ok], np.maximum(E[ok], 1e-12), C[ok], Gi[ok]
    G = len(groups)
    npar = G + 2 + (G if fit_dead else 0)  # one dead time per s_max group (each experiment has its own injection)
    if len(T) < npar + 2:
        return {"ok": False, "message": f"need more than {npar + 1} points", "n": int(len(T))}

    def model(q):
        sm = 10 ** q[: len(groups)]
        kon, koff = 10 ** q[len(groups)], 10 ** q[len(groups) + 1]
        td = q[G + 2 + Gi] if fit_dead else t_dead
        return langmuir(T, sm[Gi], kon, koff, C, td)

    def res(q):
        return (model(q) - Y) / E

    lo = [-8] * G + [2, -9] + ([0.0] * G if fit_dead else [])
    hi = [math.log10(smax_max)] * G + [11, -0.5] + ([86400.0] * G if fit_dead else [])
    starts = []
    clip = lambda q: np.clip(np.asarray(q, float), np.array(lo) + 1e-6, np.array(hi) - 1e-6)
    if x0 is not None:
        starts.append(clip(x0))
    if x0 is None or more_starts:
        ymax = [max(np.nanmax(Y[Gi == g]) if np.any(Gi == g) else 1e-3, 1e-6) for g in range(len(groups))]
        for td0 in ((t_dead, 3000.0, 20000.0) if fit_dead else (t_dead,)):
            for sm_f in (1.2, 10.0):
                for kon0 in (1e3, 1e4, 1e5, 1e6, 1e7, 1e8):
                    for koff0 in (1e-6, 1e-5, 1e-4, 1e-3):
                        q = list(np.log10(np.array(ymax) * sm_f)) + [math.log10(kon0), math.log10(koff0)]
                        if fit_dead:
                            q += [td0] * G
                        starts.append(clip(q))
    best = None
    for q0 in starts:
        try:
            r = least_squares(res, q0, bounds=(lo, hi), loss=loss, f_scale=2.0, x_scale="jac", max_nfev=3000)
        except Exception:
            continue
        if best is None or r.cost < best.cost:
            best = r
    if best is None:
        return {"ok": False, "message": "fit failed", "n": int(len(T))}
    q = best.x
    r = res(q)
    chi2 = float(np.sum(r ** 2))
    dof = max(1, len(T) - npar)
    try:
        J = best.jac
        cov = np.linalg.pinv(J.T @ J) * max(1.0, chi2 / dof)
        sd_log = np.sqrt(np.maximum(np.diag(cov), 0))
    except Exception:
        cov, sd_log = None, np.full(npar, np.nan)
    smax, kon, koff, td = _unpack(q, groups, fit_dead)
    kd = koff / kon
    # Gaussian log-likelihood AIC (for model comparison with the same data and error model)
    aic = chi2 + 2 * npar + 2 * npar * (npar + 1) / max(1, len(T) - npar - 1)
    at_bound = bool(np.any(np.isclose(q, lo, atol=1e-3)) or np.any(np.isclose(q, hi, atol=1e-3)))
    return {"ok": True, "q": q, "groups": groups, "smax": smax, "kon": kon, "koff": koff, "KD": kd,
            "t_dead": (td if fit_dead else {g: float(t_dead) for g in groups}), "fit_dead": fit_dead, "chi2": chi2, "dof": dof,
            "chi2_red": chi2 / dof, "robust_cost": float(best.cost), "kon_smax": {g: kon * v for g, v in smax.items()},
            "smax_at_ceiling": {g: bool(abs(math.log10(v) - math.log10(smax_max)) < 1e-3) for g, v in smax.items()}, "aicc": float(aic), "n": int(len(T)), "npar": npar, "cov_log10": cov,
            "sd_log10": sd_log, "at_bound": at_bound, "norm_resid": r, "kobs_max": float(kon * C.max() + koff),
            "t_max": float(T.max())}


def ci_from_samples(v: np.ndarray, level: float = 0.95) -> Tuple[float, float]:
    v = np.asarray(v, float)
    v = v[np.isfinite(v)]
    if not len(v):
        return (np.nan, np.nan)
    a = (1 - level) / 2
    return float(np.quantile(v, a)), float(np.quantile(v, 1 - a))


def fmt_molar(v: float) -> str:
    if not np.isfinite(v):
        return "n/a"
    for unit, f in (("M", 1), ("mM", 1e-3), ("µM", 1e-6), ("nM", 1e-9), ("pM", 1e-12), ("fM", 1e-15)):
        if v >= f:
            return f"{v / f:.3g} {unit}"
    return f"{v:.3g} M"


def transport_check(kon: float, smax_um2: float, c_M: float, t_s: float, D_um2_s: float = 2.5) -> Dict[str, float]:
    """Damköhler number of an unstirred well: reaction capacity ``kon' smax`` vs diffusive supply ``sqrt(D / (pi t))``.

    ``Da << 1``: reaction limited (fitted kon is intrinsic); ``Da >~ 0.3``: transport influenced (kon is a lower
    bound). ``D`` defaults to 2.5 µm²/s, the order of magnitude of filamentous-phage translational diffusion.
    """
    kon_um3 = kon / (N_A * 1e-15)  # M^-1 s^-1 -> µm^3 s^-1
    km = math.sqrt(D_um2_s / (math.pi * max(t_s, 1.0)))
    return {"Da": kon_um3 * smax_um2 / km, "km_um_s": km}
