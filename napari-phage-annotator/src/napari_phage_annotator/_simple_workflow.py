"""ROI inference, resumable folder sessions and graph/export data for simple mode.

This module owns disk and numeric data only; napari layers stay in the widget.
"""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import math
import tempfile
import time
from datetime import datetime
from pathlib import Path

import numpy as np


def signature(path):
    try:
        st = Path(path).stat()
        return [st.st_size, st.st_mtime_ns]
    except OSError:
        return None


def model_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def roi_key(roi):
    normalized = copy.deepcopy(roi)
    points = np.round(np.asarray(roi["vertices"], float), 8).tolist()
    # Napari can rotate/reverse the corner order while restoring the same shape.
    variants = [seq[i:]+seq[:i] for seq in (points, points[::-1]) for i in range(len(points))]
    normalized["vertices"] = min(variants)
    return json.dumps(normalized, sort_keys=True)


def matching_roi_key(saved, roi):
    try:
        return roi_key(json.loads(saved)) == roi_key(roi)
    except (ValueError, TypeError, KeyError):
        return False


def roi_mask(roi, shape):
    """Rasterize the exact drawn ROI, including rotated rectangles/ellipses."""
    from skimage.draw import polygon

    shape = tuple(shape)
    if tuple(roi["image_shape"]) != shape:
        raise ValueError(f"ROI was drawn for {tuple(roi['image_shape'])}; image is {shape}. Draw a matching ROI.")
    v = np.asarray(roi["vertices"], float)
    if v.ndim != 2 or v.shape[1] != 2 or len(v) < 3 or not np.isfinite(v).all():
        raise ValueError("Draw a valid ROI first.")
    if np.any(v < 0) or np.any(v[:, 0] > shape[0]) or np.any(v[:, 1] > shape[1]):
        raise ValueError("Keep the ROI inside the image.")
    mask = np.zeros(shape, bool)
    if roi["shape_type"] == "ellipse":
        if len(v) != 4:
            raise ValueError("An ellipse needs four corners.")
        basis = np.column_stack(((v[1]-v[0])/2, (v[3]-v[0])/2))
        if abs(np.linalg.det(basis)) < 1e-8:
            raise ValueError("The ROI has no area.")
        y, x = np.indices(shape)
        relative = np.stack((y-v[:, 0].mean(), x-v[:, 1].mean()), axis=-1)
        local = relative @ np.linalg.inv(basis).T
        mask = np.sum(local**2, axis=-1) <= 1
    else:
        yy, xx = polygon(v[:, 0], v[:, 1], shape)
        mask[yy, xx] = True
    if not mask.any():
        raise ValueError("The ROI has no pixels.")
    return mask


def inside(points_xy, mask):
    pts = np.asarray(points_xy, float).reshape(-1, 2)
    if not len(pts):
        return np.zeros(0, bool)
    ij = np.floor(pts[:, ::-1] + 0.5).astype(int)
    valid = (ij >= 0).all(axis=1) & (ij[:, 0] < mask.shape[0]) & (ij[:, 1] < mask.shape[1])
    idx = np.flatnonzero(valid)
    valid[idx] &= mask[ij[idx, 0], ij[idx, 1]]
    return valid


def predict_roi(predictor, stack, roi, progress=None, cancelled=None):
    """Normalize, count and localize inside the user's mask, not a fixed circle."""
    from phage_annotator.unet.predict import find_peaks

    s = np.asarray(stack, np.float32)
    if s.ndim == 2:
        s = s[None]
    if s.ndim != 3:
        raise ValueError("Choose a grayscale image or a time movie.")
    mask = roi_mask(roi, s.shape[-2:])
    if not np.isfinite(s).all():
        raise ValueError("The image contains non-finite pixel values.")
    if hasattr(predictor, "predict_mask"):
        result = predictor.predict_mask(s, mask, progress, cancelled)
        result.info.update(roi=copy.deepcopy(roi), area_px=int(mask.sum()))
        return result
    vals = s[:, mask]
    percentile = getattr(getattr(predictor, "config", None), "norm", {}).get("p_high", 99.99)
    lo, hi = float(vals.min()), float(np.percentile(vals, percentile))
    normalized = (s-lo) / max(hi-lo, 1e-6)
    yy, xx = np.nonzero(mask)
    cx, cy = (xx.min()+xx.max())/2, (yy.min()+yy.max())/2
    radius = math.hypot(float(xx.max()-cx), float(yy.max()-cy)) + 1
    result = predictor.count_movie(normalized, roi=(cx, cy, radius), normalized=True,
                                   bounds=(lo, hi), progress=progress, is_cancelled=cancelled)
    points, masses = find_peaks(result.density, mask, threshold=predictor.model.peak_threshold)
    result.count = float(result.density[mask].sum())
    result.points_xy, result.point_mass = points, masses
    result.info.update(roi=copy.deepcopy(roi), area_px=int(mask.sum()), model_kind="unet",
                       threshold=predictor.model.peak_threshold, count_method="integrated density")
    return result


def movie_stack(path):
    """Honor TIFF axes; never flatten Z or channels into time for a folder count."""
    from ._reader import _image_layer_data

    data, meta, _ = _image_layer_data(Path(path))
    axes = list(meta.get("axis_labels", ()))
    if meta.get("rgb"):
        raise ValueError("RGB images are not supported for prediction.")
    if "z" in axes:
        zi = axes.index("z")
        if data.shape[zi] > 1:
            raise ValueError("Z stack: predict individual slices in the viewer; folder processing needs time movies.")
        data = np.squeeze(data, axis=zi)
    return np.asarray(data, np.float32)


class FolderSession:
    """One folder's source files, ROI, predictions and editable annotations."""

    def __init__(self, folder, files=None, session_file=None):
        self.folder = Path(folder).resolve()
        self.session_file = Path(session_file) if session_file else self.folder / "phage_results" / "session.json"
        self.files = [str(Path(p).resolve()) for p in (files or [])]
        self.records = {}
        self.roi = None
        self.pixel_um = 0.069
        self.phage_fraction = 0.2
        self.condition = {}
        self.model_kind = "dino_mlp"
        self.log_x = self.log_y = False
        if self.session_file.exists():
            js = json.loads(self.session_file.read_text(encoding="utf-8"))
            if js.get("version") != 1:
                raise ValueError("Unsupported simple-mode session version.")
            self.records = js.get("records", {})
            self.roi, self.pixel_um = js.get("roi"), float(js.get("pixel_um", 0.069))
            self.condition = js.get("condition", {})
            self.phage_fraction = float(js.get("phage_fraction", 0.2))
            self.model_kind = js.get("model_kind", "unet")  # v1 sessions originally used U-Net
            self.log_x, self.log_y = js.get("log_x", False), js.get("log_y", False)
            if files is None:
                self.files = js.get("files", [])

    def record(self, path):
        key = str(Path(path).resolve())
        return self.records.setdefault(key, {"annotations": [], "reviewed": False})

    def save(self):
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "folder": str(self.folder), "files": self.files, "roi": self.roi,
                   "pixel_um": self.pixel_um, "phage_fraction": self.phage_fraction,
                   "condition": self.condition, "records": self.records, "model_kind": self.model_kind,
                   "log_x": self.log_x, "log_y": self.log_y}
        text = json.dumps(payload, indent=1, allow_nan=False)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.session_file.parent,
                                         prefix="session_", suffix=".json.tmp", delete=False) as fh:
            fh.write(text)
            tmp = Path(fh.name)
        try:
            for attempt in range(6):
                try:
                    tmp.replace(self.session_file)
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    # Windows indexers/virus scanners can briefly hold a new JSON file.
                    time.sleep(0.05 * 2**attempt)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def valid_prediction(self, path, digest=None):
        r = self.record(path)
        p = r.get("prediction")
        return bool(p and not r.get("error") and self.roi and signature(path) is not None and matching_roi_key(p.get("roi_key"), self.roi)
                    and p.get("source_signature") == signature(path)
                    and p.get("scope") == "all"
                    and p.get("model_kind", "unet") == self.model_kind
                    and (digest is None or p.get("model_hash") == digest))

    def put_prediction(self, path, result, digest, scope="all", t=0, z=0):
        r = self.record(path)
        r["prediction"] = {"xy": np.asarray(result.points_xy).tolist(), "count": float(result.count),
                           "area_px": int(result.info["area_px"]), "roi_key": roi_key(self.roi),
                           "roi": copy.deepcopy(self.roi), "source_signature": signature(path),
                           "model_hash": digest, "scope": scope, "t": int(t), "z": int(z),
                           "model_kind": result.info.get("model_kind", "unet"),
                           "threshold": result.info.get("threshold"),
                           "count_method": result.info.get("count_method", "integrated density")}
        self.model_kind = r["prediction"]["model_kind"]
        r.setdefault("predictions_by_model", {})[self.model_kind] = copy.deepcopy(r["prediction"])
        r.pop("error", None)

    def select_model(self, kind):
        self.model_kind = kind
        for r in self.records.values():
            if kind in r.get("predictions_by_model", {}):
                r["prediction"] = copy.deepcopy(r["predictions_by_model"][kind])

    def review(self, path, annotations):
        if self.roi is None:
            raise ValueError("Confirm an ROI first.")
        # A movie result must describe all frames, not a partly annotated single frame.
        if any(int(p["t"]) >= 0 or int(p["z"]) >= 0 for p in annotations):
            raise ValueError("Folder counts need all-frame points. Use Whole movie before annotating.")
        r = self.record(path)
        r.update(annotations=copy.deepcopy(annotations), reviewed=True, review_roi=roi_key(self.roi),
                 review_signature=signature(path))

    def rows(self):
        from phage_annotator.analysis.binding_kinetics import acquisition_time

        out = []
        mask = roi_mask(self.roi, self.roi["image_shape"]) if self.roi is not None else None
        for path in self.files:
            r = self.record(path)
            stamp, time_source = acquisition_time(path)
            base = {"file": Path(path).name, "path": path, "folder": str(self.folder),
                    "acquired": stamp.isoformat(sep=" ") if stamp else "", "time_source": time_source,
                    "elapsed_s": "", "image_order": 0,
                    "count": "", "density_um2": "", "area_um2": "", "method": "pending",
                    "predicted_positions": "", "model_hash": r.get("prediction", {}).get("model_hash", ""),
                    "pixel_um": self.pixel_um, "roi_shape": self.roi["shape_type"] if self.roi else "",
                    "model": r.get("prediction", {}).get("model_kind", "unet"),
                    "threshold": r.get("prediction", {}).get("threshold", ""),
                    "count_method": r.get("prediction", {}).get("count_method", ""),
                    "validity": "not independently validated", "review_status": "unreviewed",
                    "error": r.get("error", "") or ("Source image missing" if signature(path) is None else "")}
            if self.roi is not None:
                area = int(mask.sum()) * self.pixel_um**2
                reviewed = (r.get("reviewed") and matching_roi_key(r.get("review_roi"), self.roi)
                            and signature(path) is not None
                            and r.get("review_signature") == signature(path))
                if reviewed:
                    xy = [[p["x"], p["y"]] for p in r["annotations"]]
                    count, method = int(inside(xy, mask).sum()), "reviewed annotations"
                elif self.valid_prediction(path):
                    count, method = r["prediction"]["count"], "model estimate"
                else:
                    out.append(base)
                    continue
                base.update(count=count, density_um2=count/area, area_um2=area, method=method,
                            predicted_positions=len(r.get("prediction", {}).get("xy", [])), error="")
                if reviewed:
                    base.update(validity="user reviewed; independent accuracy not established", review_status="user reviewed")
            out.append(base)
        ordered = sorted(out, key=lambda r: r["file"])
        for i, row in enumerate(ordered, 1):
            row["image_order"] = i
        timed = [r for r in out if r["count"] != "" and r["acquired"] and r["time_source"] != "file"]
        if timed:
            first = min(datetime.fromisoformat(r["acquired"]) for r in timed)
            for row in out:
                if row["acquired"] and row["time_source"] != "file":
                    row["elapsed_s"] = (datetime.fromisoformat(row["acquired"])-first).total_seconds()
        return out

    def process(self, predictor, digest, progress, cancelled, reuse=True):
        if self.roi is None:
            raise ValueError("Confirm an ROI before processing the folder.")
        self.select_model(getattr(predictor, "model_kind", "unet"))
        self.save()
        for i, path in enumerate(self.files):
            if cancelled():
                break
            try:
                if not (reuse and self.valid_prediction(path, digest)):
                    result = predict_roi(predictor, movie_stack(path), self.roi, cancelled=cancelled)
                    if cancelled():
                        break
                    self.put_prediction(path, result, digest)
            except InterruptedError:
                break
            except Exception as exc:
                self.record(path)["error"] = str(exc)
            self.save()  # Save failures must reach the user, not masquerade as saved results.
            progress(int(100*(i+1)/len(self.files)), f"{i+1}/{len(self.files)}: {Path(path).name}")
        return self.rows()


def apply_graph_scales(fig, log_x=False, log_y=False):
    """Use masked log axes: zero/negative measurements are never replaced with fake positives."""
    hidden = 0
    for ax in fig.axes:
        if not ax.axison:
            continue
        ax.set_xscale("log" if log_x else "linear", nonpositive="mask") if log_x else ax.set_xscale("linear")
        ax.set_yscale("log" if log_y else "linear", nonpositive="mask") if log_y else ax.set_yscale("linear")
        for line in ax.lines:
            x, y = np.asarray(line.get_xdata(), float), np.asarray(line.get_ydata(), float)
            hidden += int(np.sum((x <= 0) if log_x else np.zeros(x.shape, bool)))
            hidden += int(np.sum((y <= 0) if log_y else np.zeros(y.shape, bool)))
    return hidden


def plot_folders(sessions, fig, log_x=False, log_y=False):
    """Plot counts and densities separately; keep zero counts visible."""
    fig.clear()
    axes = fig.subplots(1, 2)
    all_rows = [[r for r in s.rows() if r["count"] != ""] for s in sessions]
    used_time = all(r["acquired"] and r["time_source"] != "file" for rows in all_rows for r in rows)
    for session, rows in zip(sessions, all_rows):
        if not rows:
            continue
        timed = used_time
        rows.sort(key=lambda r: r["acquired"] if timed else r["file"])
        if timed:
            x = [r["elapsed_s"] for r in rows]
        else:
            x = [r["image_order"] for r in rows]
        for ax, field in zip(axes, ("count", "density_um2")):
            ax.plot(x, [r[field] for r in rows], "-", alpha=0.35)
            for method, marker in (("model estimate", "o"), ("reviewed annotations", "s")):
                keep = [i for i, r in enumerate(rows) if r["method"] == method]
                if keep:
                    ax.scatter([x[i] for i in keep], [rows[i][field] for i in keep], marker=marker,
                               label=f"{session.folder.name}: {method}", s=18)
    for ax, ylabel in zip(axes, ("Phages in ROI", "Phages / µm²")):
        ax.set_ylabel(ylabel)
        ax.set_xlabel("Seconds since first acquisition" if used_time else "Image order (timestamps unavailable for some folders)")
        ax.grid(alpha=0.2)
        if ax.collections:
            ax.legend(fontsize=7)
    apply_graph_scales(fig, log_x, log_y)
    fig.tight_layout()


def binding_report(sessions, fraction=0.2):
    from phage_annotator.analysis import binding_kinetics as BK

    conditions, results = [], []
    for s in sessions:
        if not s.condition or not s.condition.get("antibody_nM", 0):
            continue
        if not s.condition.get("antigen") or not s.condition.get("antibody"):
            raise ValueError("Enter antigen and antibody names for every concentration folder.")
        if s.condition.get("injection") and BK._parse_stamp(s.condition["injection"]) is None:
            raise ValueError("Injection time must be YYYY-MM-DD HH:MM:SS.")
        ci = len(conditions)
        conditions.append(BK.Condition(folder=str(s.folder), **s.condition))
        for row in s.rows():
            if row["count"] == "" or not row["acquired"] or row["time_source"] == "file":
                continue
            r = BK.MovieResult(ci, row["path"], acquired=row["acquired"], time_source=row["time_source"])
            # Effective radius reproduces the exact drawn mask's physical area.
            BK.set_density(r, row["count"], math.sqrt(row["area_um2"]/math.pi)/s.pixel_um, s.pixel_um)
            results.append(r)
    positives = [i for i, c in enumerate(conditions) if not c.is_control]
    if not positives or any(BK.matching_control(conditions, i) is None for i in positives):
        raise ValueError("Add concentration folders and their matched 0 nM antigen controls for binding fits.")
    BK.assign_times(conditions, results)
    required = set(positives) | {BK.matching_control(conditions, i) for i in positives}
    if any(sum(r.condition == ci and np.isfinite(r.t_s) and r.t_s > 0 for r in results) < 2 for ci in required):
        raise ValueError("Process at least two timed images for every concentration and its matched control before fitting.")
    for system in {conditions[i].system for i in positives}:
        conc = {conditions[i].antibody_nM for i in positives if conditions[i].system == system}
        if len(conc) < 2:
            raise ValueError("Binding fits need at least two phage concentrations per system, plus matched controls.")
    return BK.analyse(conditions, results, fraction)


def export_results(sessions, destination, fraction=0.2, log_x=False, log_y=False):
    """Export resumable sessions, all point coordinates, numeric tables and both graph types."""
    from matplotlib.figure import Figure
    from phage_annotator.analysis import binding_kinetics as BK

    out = Path(destination)
    out.mkdir(parents=True, exist_ok=True)
    rows = [r for s in sessions for r in s.rows()]
    if rows:
        with (out/"results.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    exported_sessions = []
    for s in sessions:
        tag = s.folder.name + "_" + hashlib.sha256(str(s.folder).encode()).hexdigest()[:8]
        folder = out/tag
        clone = copy.deepcopy(s)
        clone.session_file = folder/"session.json"
        clone.phage_fraction = fraction
        clone.save()
        exported_sessions.append(str(clone.session_file.relative_to(out)))
        for path in s.files:
            r = s.record(path)
            for kind, prediction in r.get("predictions_by_model", {}).items():
                target = folder/"predictions_by_model"/kind
                target.mkdir(parents=True, exist_ok=True)
                np.savetxt(target/(Path(path).stem+".csv"), np.asarray(prediction["xy"]).reshape(-1,2),
                           delimiter=",", header="x,y", comments="")
            for kind, data in (("predictions", r.get("prediction", {}).get("xy", [])),
                               ("annotations", [[p["x"], p["y"]] for p in r["annotations"]])):
                target = folder/kind
                target.mkdir(exist_ok=True)
                np.savetxt(target/(Path(path).stem+".csv"), np.asarray(data).reshape(-1, 2),
                           delimiter=",", header="x,y", comments="")
            # Full annotation metadata and T/Z coordinates remain editable after export.
            from phage_annotator.core.annotation import Keypoint, keypoints_to_dataframe, save_keypoints_json
            points = [Keypoint(**p) for p in r["annotations"]]
            frame = keypoints_to_dataframe(points, include_provenance=True)
            frame["annotation_id"] = [p.annotation_id for p in points]
            frame["meta"] = [json.dumps(p.meta) for p in points]
            frame.to_csv(folder/"annotations"/(Path(path).stem+".csv"), index=False)
            save_keypoints_json(points, folder/"annotations"/(Path(path).stem+".json"), include_provenance=True)
    (out/"project.json").write_text(json.dumps({"version": 1, "sessions": exported_sessions,
                                              "phage_fraction": fraction, "log_x": log_x, "log_y": log_y}), encoding="utf-8")
    fig = Figure(figsize=(12, 4.5))
    plot_folders(sessions, fig, log_x, log_y)
    fig.savefig(out/"folder_graph.png", dpi=180)
    fig.savefig(out/"folder_graph.svg")
    try:
        rep = binding_report(sessions, fraction)
    except ValueError as exc:
        return str(exc)
    BK.write_tables(rep, str(out/"binding"))
    BK.plot_report(rep, fig, log_x=log_x, log_y=log_y)
    fig.savefig(out/"binding_graph.png", dpi=180)
    fig.savefig(out/"binding_graph.svg")
    return "Binding graphs and fit tables included."


def save_folder_outputs(session):
    """Save the folder summary beside its resumable session, once per completed run."""
    from matplotlib.figure import Figure

    session.save()
    rows = session.rows()
    out = session.session_file.parent
    if rows:
        with (out/"results.csv").open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
    fig = Figure(figsize=(12, 4.5))
    plot_folders([session], fig, session.log_x, session.log_y)
    fig.savefig(out/"folder_graph.png", dpi=150)
