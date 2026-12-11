"""Binding kinetics from bound-phage counts over time (thesis section 4.4).

For every folder of movies the user states the antigen on the surface and its
concentration, and the phage-displayed antibody and its concentration. Each
movie is counted inside the central circular ROI (r = 300 px, 69 nm/px), giving
a density ``rho = C / A`` with Poisson error ``sqrt(C) / A``. Then:

1. control folders (antigen 0 nM) are fitted with ``rho_neg(t) = A (1 - exp(-k t))``;
2. each antigen folder gets its matching control subtracted:
   ``rho_spec = max(rho - rho_neg(t), 0)``;
3. all antigen folders of one antigen-antibody system are fitted together with
   Eq. 4.39, ``sigma(t) = s_max / (1 + koff / (kon C)) * (1 - exp(-(koff + C kon) t))``
   with ``C = f * [Ab]`` (``f = 0.2`` in the thesis), giving ``kon``, ``koff`` and ``KD = koff / kon``.

Time ``t`` is measured from the injection; when the injection time is not
given, the first movie of the folder is taken ``first_delay_s`` after it.
"""

from __future__ import annotations

import csv
import fnmatch
import glob
import json
import math
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

PIXEL_UM = 0.069
TIFF_EXT = (".tif", ".tiff")


# --------------------------------------------------------------------------- conditions
@dataclass
class Condition:
    """One folder of movies and what was on the surface / in the flow."""

    folder: str
    antigen: str = ""
    antigen_nM: float = 0.1
    antibody: str = ""
    antibody_nM: float = 0.0
    label: str = ""  # dye or tag; controls are paired with antigen folders of the same label
    injection: str = ""  # "YYYY-MM-DD HH:MM[:SS]"; blank: first movie minus first_delay_s
    first_delay_s: float = 60.0
    include: str = "*.tif;*.tiff"  # semicolon-separated filename patterns
    exclude: str = ""
    recursive: bool = False

    @property
    def is_control(self) -> bool:
        return float(self.antigen_nM) <= 0

    @property
    def system(self) -> str:
        return f"{self.antigen or '?'}–{self.antibody or '?'}"

    @property
    def name(self) -> str:
        ag = f"{self.antigen or 'Ag'} {self.antigen_nM:g} nM"
        ab = f"{self.antibody or 'Ab'} {self.antibody_nM * 1000:g} pM" if self.antibody_nM < 1 else f"{self.antibody or 'Ab'} {self.antibody_nM:g} nM"
        return f"{ag} | {ab}" + (f" | {self.label}" if self.label else "")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Condition":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def _same(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


def matching_control(conditions: Sequence[Condition], i: int) -> Optional[int]:
    """Index of the control folder for antigen folder ``i``: same antibody, concentration and label;
    same antigen name unless the control leaves it blank (or writes 'none')."""
    c = conditions[i]
    best = None
    for j, k in enumerate(conditions):
        if j == i or not k.is_control:
            continue
        if not _same(k.antibody, c.antibody) or not _same(k.label, c.label):
            continue
        if not math.isclose(float(k.antibody_nM), float(c.antibody_nM), rel_tol=0.05, abs_tol=1e-6):
            continue
        if k.antigen.strip() and k.antigen.strip().lower() != "none" and not _same(k.antigen, c.antigen):
            continue
        best = j if best is None else best
    return best


# --------------------------------------------------------------------------- movies and times
_NAME_TIME = re.compile(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})[_ T-](\d{1,2})h(\d{2})(?:m?(\d{2}))?")
_META_TIME = re.compile(r'acquisition-time-local"[^>]*value="(\d{8} \d{2}:\d{2}:\d{2}(?:\.\d+)?)"')


def _parse_stamp(s: str) -> Optional[datetime]:
    s = s.strip().rstrip("\x00")
    for fmt in ("%Y%m%d %H:%M:%S.%f", "%Y%m%d %H:%M:%S", "%Y:%m:%d %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def acquisition_time(path: str | os.PathLike) -> Tuple[Optional[datetime], str]:
    """Acquisition time of a movie and where it came from (``metadata``, ``filename`` or ``file``)."""
    try:
        import tifffile

        with tifffile.TiffFile(str(path)) as tf:
            page = tf.pages[0]
            desc = page.description or ""
            m = _META_TIME.search(desc)
            if m and _parse_stamp(m.group(1)):
                return _parse_stamp(m.group(1)), "metadata"
            tag = page.tags.get(306)
            if tag is not None and _parse_stamp(str(tag.value)):
                return _parse_stamp(str(tag.value)), "metadata"
    except Exception:
        pass
    m = _NAME_TIME.search(Path(path).name)
    if m:
        y, mo, d, h, mi, s = m.groups()
        try:
            return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s or 0)), "filename"
        except ValueError:
            pass
    try:
        return datetime.fromtimestamp(os.path.getmtime(path)), "file"
    except OSError:
        return None, ""


# outputs of earlier analyses that live next to the movies and must never be counted as movies
DERIVED_FILES = ("predicted_map*", "*_density*", "*_mask*", "*_label*")


def list_movies(cond: Condition) -> List[str]:
    """Movie files of a condition folder, filtered by its include/exclude patterns, sorted by name."""
    pats = [p.strip() for p in (cond.include or "*.tif;*.tiff").split(";") if p.strip()]
    excl = [p.strip() for p in (cond.exclude or "").split(";") if p.strip()] + list(DERIVED_FILES)
    pattern = os.path.join(cond.folder, "**", "*") if cond.recursive else os.path.join(cond.folder, "*")
    out = []
    for f in glob.glob(pattern, recursive=cond.recursive):
        name = os.path.basename(f)
        if not f.lower().endswith(TIFF_EXT) or not os.path.isfile(f):
            continue
        if not any(fnmatch.fnmatch(name.lower(), p.lower()) for p in pats):
            continue
        if any(fnmatch.fnmatch(name.lower(), p.lower()) for p in excl):
            continue
        out.append(f)
    return sorted(out)


@dataclass
class MovieResult:
    condition: int
    path: str
    acquired: str = ""
    time_source: str = ""
    t_s: float = float("nan")
    count: float = float("nan")
    density: float = float("nan")  # um^-2
    density_err: float = float("nan")
    roi_r_px: float = 300.0
    n_points: int = 0
    seconds: float = 0.0
    error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def assign_times(conditions: Sequence[Condition], results: List[MovieResult]) -> None:
    """Fill ``t_s`` (seconds since injection) for every result."""
    for ci, c in enumerate(conditions):
        rows = [r for r in results if r.condition == ci and r.acquired]
        if not rows:
            continue
        stamps = [datetime.fromisoformat(r.acquired) for r in rows]
        inj = _parse_stamp(c.injection) if c.injection.strip() else None
        if inj is None:
            inj = min(stamps) - timedelta(seconds=float(c.first_delay_s))
        for r, s in zip(rows, stamps):
            r.t_s = (s - inj).total_seconds()


def set_density(r: MovieResult, count: float, roi_r_px: float, pixel_um: float = PIXEL_UM) -> None:
    area = math.pi * (roi_r_px * pixel_um) ** 2
    r.count, r.roi_r_px = float(count), float(roi_r_px)
    r.density = float(count) / area
    r.density_err = math.sqrt(max(float(count), 1.0)) / area


# --------------------------------------------------------------------------- models and fits
def control_model(t, A, k):
    return A * (1.0 - np.exp(-k * np.asarray(t, float)))


def langmuir(t, smax, kon, koff, c_M):
    """Eq. 4.39 of the thesis."""
    t = np.asarray(t, float)
    return smax / (1.0 + koff / (kon * c_M)) * (1.0 - np.exp(-(koff + c_M * kon) * t))


def fit_control(t, rho, err) -> Dict[str, float]:
    from scipy.optimize import curve_fit

    t, rho, err = (np.asarray(v, float) for v in (t, rho, err))
    ok = np.isfinite(t) & np.isfinite(rho) & (t > 0)
    t, rho, err = t[ok], rho[ok], err[ok]
    if len(t) < 2:
        a = float(np.nanmedian(rho)) if len(rho) else 0.0
        return {"A": a, "k": 1.0, "ok": False}
    try:
        p, _ = curve_fit(control_model, t, rho, p0=(max(rho.max(), 1e-5), 1e-4), sigma=np.maximum(err, 1e-9),
                         bounds=([0, 1e-8], [10, 1]), maxfev=20000)
        return {"A": float(p[0]), "k": float(p[1]), "ok": True}
    except Exception:
        return {"A": float(np.median(rho)), "k": 1.0, "ok": False}


def fit_langmuir_global(series: Sequence[dict]) -> Dict[str, float]:
    """Shared ``s_max``, ``kon``, ``koff`` over series ``{t, rho, err, c_M}`` (weighted least squares in log-parameters)."""
    from scipy.optimize import least_squares

    T = np.concatenate([np.asarray(s["t"], float) for s in series]) if series else np.zeros(0)
    Y = np.concatenate([np.asarray(s["rho"], float) for s in series]) if series else np.zeros(0)
    E = np.concatenate([np.asarray(s["err"], float) for s in series]) if series else np.zeros(0)
    C = np.concatenate([np.full(len(s["t"]), float(s["c_M"])) for s in series]) if series else np.zeros(0)
    ok = np.isfinite(T) & np.isfinite(Y) & (T > 0) & (C > 0)
    T, Y, E, C = T[ok], Y[ok], np.maximum(E[ok], 1e-9), C[ok]
    if len(T) < 4:
        return {"ok": False, "n": int(len(T)), "message": "need at least 4 time points with a positive antibody concentration"}

    def res(q):
        return (langmuir(T, 10 ** q[0], 10 ** q[1], 10 ** q[2], C) - Y) / E

    best = None
    for kon0 in (1e4, 1e5, 1e6, 1e7):
        for koff0 in (1e-5, 1e-4, 1e-3):
            try:
                r = least_squares(res, [np.log10(max(Y.max(), 1e-4)), np.log10(kon0), np.log10(koff0)],
                                  bounds=([-6, 1, -9], [2, 10, 0]))
            except Exception:
                continue
            if best is None or r.cost < best.cost:
                best = r
    if best is None:
        return {"ok": False, "n": int(len(T)), "message": "fit failed"}
    q = best.x
    dof = max(1, len(Y) - 3)
    try:
        cov = np.linalg.pinv(best.jac.T @ best.jac) * (2 * best.cost / dof)
        sd = np.sqrt(np.maximum(np.diag(cov), 0)) * np.log(10) * 10 ** q
    except Exception:
        sd = np.full(3, np.nan)
    smax, kon, koff = (float(v) for v in 10 ** q)
    kd = koff / kon
    kd_sd = kd * math.sqrt((sd[2] / koff) ** 2 + (sd[1] / kon) ** 2)
    return {"ok": True, "smax": smax, "kon": kon, "koff": koff, "KD": kd, "smax_sd": float(sd[0]), "kon_sd": float(sd[1]),
            "koff_sd": float(sd[2]), "KD_sd": float(kd_sd), "chi2_red": float(2 * best.cost / dof), "n": int(len(T)),
            "at_bound": bool(np.any(np.isclose(q, [-6, 1, -9])) or np.any(np.isclose(q, [2, 10, 0])))}


@dataclass
class KineticsReport:
    conditions: List[Condition]
    results: List[MovieResult]
    controls: Dict[int, dict] = field(default_factory=dict)  # control condition -> fit
    pairing: Dict[int, Optional[int]] = field(default_factory=dict)  # antigen condition -> control condition
    specific: Dict[int, dict] = field(default_factory=dict)  # antigen condition -> {t, rho, err, c_M}
    systems: Dict[str, dict] = field(default_factory=dict)  # system -> fit
    phage_fraction: float = 0.2

    def series(self, ci: int) -> dict:
        rows = sorted((r for r in self.results if r.condition == ci and not r.error and np.isfinite(r.t_s)),
                      key=lambda r: r.t_s)
        return {"t": np.array([r.t_s for r in rows]), "rho": np.array([r.density for r in rows]),
                "err": np.array([r.density_err for r in rows]), "count": np.array([r.count for r in rows]),
                "files": [os.path.basename(r.path) for r in rows]}


def analyse(conditions: Sequence[Condition], results: List[MovieResult], phage_fraction: float = 0.2) -> KineticsReport:
    """Control fits, specific densities and global Eq. 4.39 fits per antigen-antibody system."""
    rep = KineticsReport(list(conditions), results, phage_fraction=phage_fraction)
    assign_times(conditions, results)
    for ci, c in enumerate(conditions):
        if c.is_control:
            s = rep.series(ci)
            rep.controls[ci] = fit_control(s["t"], s["rho"], s["err"])
    by_system: Dict[str, List[dict]] = {}
    for ci, c in enumerate(conditions):
        if c.is_control:
            continue
        s = rep.series(ci)
        j = matching_control(conditions, ci)
        rep.pairing[ci] = j
        if j is not None and j in rep.controls:
            f = rep.controls[j]
            spec = np.maximum(s["rho"] - control_model(s["t"], f["A"], f["k"]), 0.0)
        else:
            spec = s["rho"].copy()
        c_M = phage_fraction * float(c.antibody_nM) * 1e-9
        rep.specific[ci] = {"t": s["t"], "rho": spec, "err": s["err"], "c_M": c_M}
        by_system.setdefault(c.system, []).append(rep.specific[ci])
    for name, ser in by_system.items():
        rep.systems[name] = fit_langmuir_global(ser)
    return rep


# --------------------------------------------------------------------------- counting
def count_condition(cond: Condition, ci: int, counter: Callable[[np.ndarray], Tuple[float, int, float]],
                    progress: Optional[Callable[[str], None]] = None, is_cancelled=None,
                    pixel_um: float = PIXEL_UM) -> List[MovieResult]:
    """Count every movie of a folder. ``counter(stack) -> (count_in_roi, n_points, roi_radius_px)``."""
    from phage_annotator.spotnet.data import load_stack

    out = []
    for f in list_movies(cond):
        if is_cancelled is not None and is_cancelled():
            break
        r = MovieResult(condition=ci, path=f)
        stamp, src = acquisition_time(f)
        r.acquired, r.time_source = (stamp.isoformat(sep=" ") if stamp else ""), src
        try:
            import time

            t0 = time.perf_counter()
            stack = load_stack(f)
            count, npts, rpx = counter(stack)
            set_density(r, count, rpx, pixel_um)
            r.n_points = int(npts)
            r.seconds = time.perf_counter() - t0
        except Exception as exc:  # keep going; the row records the problem
            r.error = f"{type(exc).__name__}: {exc}"
        out.append(r)
        if progress is not None:
            progress(f"{os.path.basename(f)}: {r.count:.1f}" if not r.error else f"{os.path.basename(f)}: {r.error}")
    return out


def unet_counter(model_path: str, device: str = "auto", stride: int = 32, roi_radius: float = 300):
    """``counter`` callable backed by the thesis U-Net."""
    from phage_annotator.unet.predict import UNetPredictor

    pred = UNetPredictor.from_file(model_path, device=device, stride=stride, roi_radius=roi_radius)

    def count(stack):
        res = pred.count_movie(stack)
        return res.count, len(res.points_xy), res.roi[2]

    count.predictor = pred
    return count


# --------------------------------------------------------------------------- outputs
def write_tables(rep: KineticsReport, out_dir: str) -> List[str]:
    os.makedirs(out_dir, exist_ok=True)
    paths = []
    p = os.path.join(out_dir, "movie_counts.csv")
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["folder", "antigen", "antigen_nM", "antibody", "antibody_nM", "label", "control", "file", "acquired",
                    "time_source", "t_s", "count_roi", "density_um2", "density_err_um2", "specific_density_um2", "roi_r_px",
                    "n_points", "seconds", "error"])
        for r in sorted(rep.results, key=lambda r: (r.condition, r.t_s if np.isfinite(r.t_s) else 0)):
            c = rep.conditions[r.condition]
            spec = ""
            if r.condition in rep.pairing and not r.error:
                j = rep.pairing[r.condition]
                if j is not None and j in rep.controls:
                    f = rep.controls[j]
                    spec = max(r.density - float(control_model(r.t_s, f["A"], f["k"])), 0.0)
                else:
                    spec = r.density
            w.writerow([c.folder, c.antigen, c.antigen_nM, c.antibody, c.antibody_nM, c.label, c.is_control,
                        os.path.basename(r.path), r.acquired, r.time_source, r.t_s, r.count, r.density, r.density_err, spec,
                        r.roi_r_px, r.n_points, round(r.seconds, 2), r.error])
    paths.append(p)
    p = os.path.join(out_dir, "kinetic_fits.csv")
    with open(p, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["system", "kon_M-1s-1", "kon_sd", "koff_s-1", "koff_sd", "KD_M", "KD_sd", "smax_um-2", "smax_sd", "chi2_red",
                    "n_points", "note"])
        for name, f in rep.systems.items():
            if f.get("ok"):
                w.writerow([name, f["kon"], f["kon_sd"], f["koff"], f["koff_sd"], f["KD"], f["KD_sd"], f["smax"], f["smax_sd"],
                            f["chi2_red"], f["n"], "parameter at fit bound" if f.get("at_bound") else ""])
            else:
                w.writerow([name] + [""] * 9 + [f.get("n", 0), f.get("message", "")])
        for ci, f in rep.controls.items():
            w.writerow([f"control: {rep.conditions[ci].name}", "", "", "", "", "", "", f["A"], "", "", "", f"k = {f['k']:.3g} s-1"])
    paths.append(p)
    p = os.path.join(out_dir, "conditions.json")
    with open(p, "w", encoding="utf-8") as fh:
        json.dump({"conditions": [c.to_dict() for c in rep.conditions], "phage_fraction": rep.phage_fraction}, fh, indent=1)
    paths.append(p)
    return paths


def read_tables(path: str) -> Tuple[List[Condition], List[MovieResult], float]:
    """Read back what :func:`write_tables` wrote (a results folder or its ``movie_counts.csv``) so a run can be
    re-analysed or re-plotted without recounting. Returns (conditions, results, phage_fraction)."""
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    csv_path = os.path.join(folder, "movie_counts.csv") if os.path.isdir(path) else path
    with open(csv_path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    conds: List[Condition] = []
    fraction = 0.2
    cj = os.path.join(folder, "conditions.json")
    if os.path.exists(cj):
        with open(cj, encoding="utf-8") as fh:
            js = json.load(fh)
        conds = [Condition.from_dict(d) for d in (js["conditions"] if isinstance(js, dict) else js)]
        fraction = float(js.get("phage_fraction", fraction)) if isinstance(js, dict) else fraction
    index = {os.path.normcase(os.path.normpath(c.folder)): i for i, c in enumerate(conds)}
    results: List[MovieResult] = []
    for r in rows:
        if any(fnmatch.fnmatch(r["file"].lower(), p) for p in DERIVED_FILES):
            continue
        key = os.path.normcase(os.path.normpath(r["folder"]))
        if key not in index:
            index[key] = len(conds)
            conds.append(Condition(folder=r["folder"], antigen=r["antigen"], antigen_nM=float(r["antigen_nM"] or 0),
                                   antibody=r["antibody"], antibody_nM=float(r["antibody_nM"] or 0), label=r["label"]))
        m = MovieResult(condition=index[key], path=os.path.join(r["folder"], r["file"]), acquired=r["acquired"],
                        time_source=r["time_source"], n_points=int(float(r["n_points"] or 0)),
                        seconds=float(r["seconds"] or 0), error=r["error"])
        if r["count_roi"] not in ("", "nan"):
            set_density(m, float(r["count_roi"]), float(r["roi_r_px"] or 300))
        results.append(m)
    assign_times(conds, results)
    return conds, results, fraction


# validated categorical order (light surface); colour follows the antibody concentration + label, never the row index
_COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
_INK, _INK2, _GRID = "#191919", "#666666", "#e6e6e6"


def _series_key(c: Condition) -> Tuple[float, str]:
    return (round(float(c.antibody_nM), 6), c.label or "")


def _series_label(c: Condition) -> str:
    ab = f"{c.antibody_nM * 1000:g} pM" if c.antibody_nM < 1 else f"{c.antibody_nM:g} nM"
    return f"{c.antibody or 'Ab'} {ab}" + (f" | {c.label}" if c.label else "")


def _style_axes(ax) -> None:
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.grid(True, which="major", color=_GRID, lw=0.6); ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color("#b3b3b3")
    ax.tick_params(colors=_INK2, labelsize=8)
    ax.xaxis.label.set_color(_INK2); ax.yaxis.label.set_color(_INK2)


def plot_report(rep: KineticsReport, fig=None, *, log_x=True, log_y=True):
    """One row per antigen–antibody system: measured density (antigen folders and their controls) and the
    control-subtracted specific density with the global Eq. 4.39 fit."""
    from matplotlib.lines import Line2D

    systems: List[str] = []
    for c in rep.conditions:
        if c.system not in systems:
            systems.append(c.system)
    nrow = max(1, len(systems))
    if fig is None:
        import matplotlib.pyplot as plt

        fig = plt.figure(figsize=(12.5, 3.6 * nrow + 0.4))
    fig.clear()
    try:
        fig.set_layout_engine("none")
    except Exception:  # older matplotlib
        fig.set_tight_layout(False)
    tmax = max([np.nanmax(rep.series(ci)["t"]) for ci in range(len(rep.conditions)) if len(rep.series(ci)["t"])] + [1e3])
    tt = np.logspace(1, np.log10(tmax * 1.5), 200)
    for row, sysname in enumerate(systems):
        ax1, ax2 = fig.add_subplot(nrow, 2, 2 * row + 1), fig.add_subplot(nrow, 2, 2 * row + 2)
        members = [ci for ci, c in enumerate(rep.conditions) if c.system == sysname]
        keys: List[Tuple[float, str]] = []
        for ci in sorted(members, key=lambda i: rep.conditions[i].is_control):
            k = _series_key(rep.conditions[ci])
            if k not in keys:
                keys.append(k)
        colour = {k: _COLORS[i % len(_COLORS)] for i, k in enumerate(keys)}
        label_of = {}
        positive = []
        for ci in members:
            c, s = rep.conditions[ci], rep.series(ci)
            if not len(s["t"]):
                continue
            col = colour[_series_key(c)]
            label_of.setdefault(_series_key(c), _series_label(c))
            ok = np.isfinite(s["t"]) & np.isfinite(s["rho"])
            if log_x:
                ok &= s["t"] > 0
            if log_y:
                ok &= s["rho"] > 0
            positive.append(s["rho"][ok])
            ax1.errorbar(s["t"][ok], s["rho"][ok], yerr=(np.minimum(s["err"][ok], s["rho"][ok] * 0.999) if log_y else s["err"][ok]), fmt="s" if c.is_control else "o",
                         mfc="white" if c.is_control else col, mec=col, ecolor=col, ms=4.5, mew=1.2, elinewidth=0.6, lw=0, alpha=0.9)
            if c.is_control and ci in rep.controls and rep.controls[ci].get("ok", True):
                f = rep.controls[ci]
                ax1.plot(tt, control_model(tt, f["A"], f["k"]), color=col, ls="--", lw=1.2)
        for ci in members:
            sp = rep.specific.get(ci)
            if sp is None:
                continue
            c = rep.conditions[ci]
            col = colour[_series_key(c)]
            ok = np.isfinite(sp["t"]) & np.isfinite(sp["rho"])
            if log_x:
                ok &= sp["t"] > 0
            if log_y:
                ok &= sp["rho"] > 0
            positive.append(sp["rho"][ok])
            ax2.errorbar(sp["t"][ok], sp["rho"][ok], yerr=(np.minimum(sp["err"][ok], sp["rho"][ok] * 0.999) if log_y else sp["err"][ok]), fmt="o", color=col,
                         ms=4.5, elinewidth=0.6, lw=0, alpha=0.9)
            f = rep.systems.get(sysname, {})
            if f.get("ok") and sp["c_M"] > 0:
                ax2.plot(tt, langmuir(tt, f["smax"], f["kon"], f["koff"], sp["c_M"]), color=col, lw=2)
        vals = np.concatenate(positive) if positive else np.array([1e-3, 1.0])
        lo = max(float(np.nanpercentile(vals, 1)) / 3, 1e-6) if vals.size else 1e-5
        hi = float(np.nanmax(vals)) * 2.5 if vals.size else 1.0
        for ax in (ax1, ax2):
            _style_axes(ax)
            ax.set_xscale("log" if log_x else "linear")
            ax.set_yscale("log" if log_y else "linear")
            if not log_y:
                lo = min(0., float(np.nanmin(vals))*1.2) if vals.size else 0.
                hi = max(hi, lo+1e-6)
            ax.set_ylim(lo, hi); ax.set_xlim(tt[0] if log_x else 0, tt[-1])
            ax.set_xlabel("time since injection (s)", fontsize=9)
        ax1.set_ylabel("bound phages (µm⁻²)", fontsize=9)
        ax2.set_ylabel("specific binding (µm⁻²)", fontsize=9)
        ag = next((rep.conditions[ci] for ci in members if not rep.conditions[ci].is_control), None)
        ag_txt = f"{ag.antigen} {ag.antigen_nM:g} nM" if ag else "antigen"
        ax1.set_title(f"{sysname} — measured density", fontsize=10, color=_INK, loc="left")
        f = rep.systems.get(sysname, {})
        if f.get("ok"):
            fit = (f"KD {_fmt_molar(f['KD'])} (χ²/dof {f['chi2_red']:.2g})\n"
                   f"kon {f['kon']:.2g} ± {f['kon_sd']:.1g} M⁻¹s⁻¹, koff {f['koff']:.2g} ± {f['koff_sd']:.1g} s⁻¹")
        else:
            fit = f.get("message", "no fit (needs antigen folders paired with controls)")
        ax2.set_title(f"{sysname} — specific binding, global fit (C = {rep.phage_fraction:g}·[Ab])\n{fit}", fontsize=9,
                      color=_INK, loc="left")
        handles = [Line2D([], [], color=colour[k], marker="o", lw=2, ms=5, label=label_of.get(k, f"{k[0]} nM {k[1]}"))
                   for k in keys]
        handles += [Line2D([], [], color=_INK2, marker="o", lw=0, ms=5, label=f"{ag_txt} (antigen)"),
                    Line2D([], [], color=_INK2, marker="s", mfc="white", lw=0, ms=5, label="0 nM control"),
                    Line2D([], [], color=_INK2, ls="--", lw=1.2, label="control fit A(1−e^(−kt))"),
                    Line2D([], [], color=_INK2, lw=2, label="Eq. 4.39 fit")]
        ax2.legend(handles=handles, loc="upper left", bbox_to_anchor=(1.02, 1.0), fontsize=8, frameon=False,
                   labelcolor=_INK)
    fig.subplots_adjust(left=0.065, right=0.80, top=1 - 0.75 / fig.get_figheight(), bottom=0.55 / fig.get_figheight(),
                        wspace=0.22, hspace=0.55)
    return fig


def _fmt_molar(v: float) -> str:
    for unit, f in (("M", 1), ("mM", 1e-3), ("µM", 1e-6), ("nM", 1e-9), ("pM", 1e-12), ("fM", 1e-15)):
        if v >= f:
            return f"{v / f:.3g} {unit}"
    return f"{v:.3g} M"


def main(argv: Optional[Sequence[str]] = None) -> int:
    """``phage-annotator-kinetics conditions.json --model unet.pt --out results/``"""
    import argparse

    ap = argparse.ArgumentParser(description="Count phages in folders of movies and fit binding kinetics (thesis Eq. 4.39).")
    ap.add_argument("conditions", help="JSON with {'conditions': [{folder, antigen, antigen_nM, antibody, antibody_nM, ...}]}")
    ap.add_argument("--model", required=True, help="U-Net counter model (.pt)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--device", default="auto")
    ap.add_argument("--stride", type=int, default=32)
    ap.add_argument("--roi-radius", type=float, default=300)
    ap.add_argument("--phage-fraction", type=float, default=0.2)
    a = ap.parse_args(argv)
    with open(a.conditions, encoding="utf-8") as fh:
        js = json.load(fh)
    conds = [Condition.from_dict(d) for d in (js["conditions"] if isinstance(js, dict) else js)]
    counter = unet_counter(a.model, a.device, a.stride, a.roi_radius)
    results: List[MovieResult] = []
    for ci, c in enumerate(conds):
        print(f"[{ci + 1}/{len(conds)}] {c.name}: {len(list_movies(c))} movies in {c.folder}", flush=True)
        results += count_condition(c, ci, counter, progress=lambda s: print("  " + s, flush=True))
    rep = analyse(conds, results, a.phage_fraction)
    paths = write_tables(rep, a.out)
    fig = plot_report(rep)
    fig.savefig(os.path.join(a.out, "kinetics.png"), dpi=150)
    for name, f in rep.systems.items():
        print(name, {k: (f"{v:.3g}" if isinstance(v, float) else v) for k, v in f.items()})
    print("wrote", ", ".join(paths + [os.path.join(a.out, "kinetics.png")]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
