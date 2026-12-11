"""ROI & measurement panel: auto-ROI, templates, copy, measure, bleaching fit, line profiles."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

import numpy as np
from qtpy.QtWidgets import QInputDialog

from phage_annotator.algorithms.analysis_tools import fit_bleach_curve
from phage_annotator.algorithms.auto_roi import propose_roi
from phage_annotator.algorithms.context_commands_snap import roi_stats

from .. import _layers
from .._qt_common import (
    PhageWidget,
    PlotCanvas,
    Table,
    ask_open,
    ask_save,
    button,
    check,
    combo,
    progress_bar,
    row,
    spin,
)


class RoiWidget(PhageWidget):
    """ROI tools: the app's ROI menu, Measure (Results) and Advanced analysis dialogs."""

    title = "ROI & Measure"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("ROI")
        f.addRow(row(
            button("Draw rectangle", lambda: self._draw("add_rectangle")),
            button("Draw ellipse", lambda: self._draw("add_ellipse")),
            button("Draw polygon", lambda: self._draw("add_polygon")),
        ))
        self.auto_shape = combo(["box", "circle"])
        self.auto_w = spin(128, 8, 10000)
        self.auto_h = spin(128, 8, 10000)
        f.addRow("Auto-ROI shape", self.auto_shape)
        f.addRow("Auto-ROI width / height", row(self.auto_w, self.auto_h))
        f.addRow(button("Propose auto-ROI", self.auto_roi))
        f.addRow(row(button("Clear ROI", self.clear_roi), button("Copy ROI to all images", self.copy_to_all)))
        f.addRow(row(button("Save ROI as template", self.save_template), button("Apply template…", self.apply_template)))
        f.addRow(row(button("Save ROIs…", self.save_rois), button("Load ROIs…", self.load_rois)))

        f = self.group("Measure (Results)")
        self.measure_all_frames = check("All frames (else current plane)", False)
        f.addRow(self.measure_all_frames)
        self.results = Table(["image", "roi", "t", "z", "mean", "std", "min", "max", "area", "n_annotations"])
        f.addRow(self.results)
        self._result_rows: List[List[Any]] = []
        f.addRow(row(button("Measure", self.measure), button("Clear", self._clear_results),
                     button("Save CSV…", lambda: self._save_table(self.results, "results.csv"))))

        f = self.group("Bleaching & per-file ROI means")
        self.bleach_plot = PlotCanvas(height=2.4)
        f.addRow(self.bleach_plot)
        self.progress = progress_bar()
        f.addRow(row(button("ROI mean + bleaching fit", self.bleach_fit), self.progress))
        self.per_file = Table(["image", "frames", "roi mean (all frames)", "roi mean (current)", "first", "last", "drop %"])
        f.addRow(self.per_file)
        f.addRow(row(button("ROI mean table (per file)", self.per_file_table),
                     button("Save CSV…", lambda: self._save_table(self.per_file, "roi_means.csv"))))

        f = self.group("Line profiles (raw vs corrected)")
        self.profile_source = combo(["through ROI centre (V/H/diagonals)", "line shapes in ROI layer"])
        f.addRow("Source", self.profile_source)
        self.profile_plot = PlotCanvas(height=3.0)
        f.addRow(self.profile_plot)
        f.addRow(row(button("Draw line", lambda: self._draw("add_line")), button("Plot profiles", self.line_profiles)))

    # ------------------------------------------------------------------ ROI
    def _roi_layer(self, create: bool = True) -> Optional[Any]:
        img = self.image(required=create)
        return None if img is None else _layers.get_roi_layer(self.viewer, img, create=create)

    def _draw(self, mode: str) -> None:
        layer = self._roi_layer()
        if layer is None:
            return
        self.viewer.layers.selection.active = layer
        layer.mode = mode
        self.say("Draw on the canvas; the selected (or last) shape is the active ROI.")

    def auto_roi(self) -> None:
        """Propose a uniformly illuminated, artifact-free ROI (core auto_roi)."""
        img = self.image()
        if img is None:
            return
        frame = _layers.current_plane(self.viewer, img)
        h, w = frame.shape
        spec, scores = propose_roi(
            frame, shape=self.auto_shape.currentText(),
            request_w=min(int(self.auto_w.value()), w), request_h=min(int(self.auto_h.value()), h),
            min_side=max(8, min(int(self.auto_w.value()), int(self.auto_h.value()), h, w) // 2),
        )
        layer = self._roi_layer()
        verts = _layers.rect_to_shape(spec.rect)
        layer.add(verts, shape_type="ellipse" if spec.shape == "circle" else "rectangle")
        layer.selected_data = {len(layer.data) - 1}
        score_txt = ", ".join(f"{k}={v:.3g}" for k, v in list(scores.items())[:4]) if isinstance(scores, dict) else ""
        self.say(f"Auto-ROI at x={spec.x:.0f}, y={spec.y:.0f}, {spec.w:.0f}×{spec.h:.0f}. {score_txt}")

    def clear_roi(self) -> None:
        """Remove all ROI shapes for the current image."""
        layer = self._roi_layer(create=False)
        if layer is not None:
            layer.data = []
            self.say("ROI cleared.")

    def copy_to_all(self) -> None:
        """Copy this image's ROIs to every other image."""
        img = self.image()
        layer = self._roi_layer(create=False)
        if img is None or layer is None or len(layer.data) == 0:
            self.say("No ROI to copy.")
            return
        n = 0
        for other in _layers.image_layers(self.viewer):
            if other is img:
                continue
            target = _layers.get_roi_layer(self.viewer, other)
            target.data = [np.asarray(d) for d in layer.data]
            target.shape_type = list(layer.shape_type)
            n += 1
        self.viewer.layers.selection.active = img
        self.say(f"Copied {len(layer.data)} ROI(s) to {n} image(s).")

    def save_template(self) -> None:
        """Store this image's ROIs under a name for re-use."""
        layer = self._roi_layer(create=False)
        if layer is None or len(layer.data) == 0:
            self.say("No ROI to save.")
            return
        name, ok = QInputDialog.getText(self, "Save ROI template", "Template name:", text=f"template {len(self.session.roi_templates) + 1}")
        if ok and name.strip():
            self.session.roi_templates[name.strip()] = _layers.shapes_to_roi_dicts(layer)
            self.say(f"Saved ROI template '{name.strip()}'.")

    def apply_template(self) -> None:
        """Apply a stored ROI template to the current image."""
        names = sorted(self.session.roi_templates)
        if not names:
            self.say("No templates yet — use 'Save ROI as template' or 'Load ROIs…'.")
            return
        name, ok = QInputDialog.getItem(self, "Apply ROI template", "Template:", names, 0, False)
        if ok:
            self._set_rois(self.session.roi_templates[name])
            self.say(f"Applied template '{name}'.")

    def _set_rois(self, rois: List[Dict[str, Any]]) -> None:
        layer = self._roi_layer()
        if layer is None:
            return
        data, kinds = _layers.roi_dicts_to_shapes(rois)
        layer.data = []
        if data:
            layer.add(data, shape_type=kinds)

    def save_rois(self) -> None:
        """Save ROIs in the core JSON format (compatible with the Qt app)."""
        layer = self._roi_layer(create=False)
        if layer is None or len(layer.data) == 0:
            self.say("No ROI to save.")
            return
        path = ask_save(self, "Save ROIs", "JSON (*.json)", "rois.json")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"schema_version": 1, "rois": _layers.shapes_to_roi_dicts(layer)}, fh, indent=2)
            self.say(f"Saved ROIs to {path}")

    def load_rois(self) -> None:
        """Load ROIs saved by this plugin or the Qt app."""
        paths = ask_open(self, "Load ROIs", "JSON (*.json)")
        if not paths:
            return
        with open(paths[0], "r", encoding="utf-8") as fh:
            payload = json.load(fh)
        rois = payload.get("rois", payload) if isinstance(payload, dict) else payload
        self._set_rois(list(rois))
        self.session.roi_templates[paths[0]] = list(rois)
        self.say(f"Loaded {len(rois)} ROI(s).")

    # -------------------------------------------------------------- measure
    def _all_geoms(self, img: Any) -> List[Dict[str, Any]]:
        layer = _layers.get_roi_layer(self.viewer, img, create=False)
        if layer is None:
            return []
        return [
            _layers.shape_geometry(np.asarray(v), str(k))
            for v, k in zip(layer.data, layer.shape_type) if str(k) not in ("line", "path")
        ]

    def measure(self) -> None:
        """Append ROI statistics (whole plane if no ROI) to the Results table."""
        img = self.image()
        if img is None:
            return
        shape = _layers.image_data(img).shape[-2:]
        geoms = self._all_geoms(img) or [None]
        kps = _layers.image_keypoints(self.viewer, img)
        if self.measure_all_frames.isChecked():
            planes = [(t, z) for t in range(_layers.axis_size(img, "t")) for z in range(_layers.axis_size(img, "z"))]
        else:
            planes = [_layers.current_tz(self.viewer, img)]
        base = _layers.current_index(self.viewer, img)
        for t, z in planes:
            frame = _layers.plane(img, _layers.index_for_tz(img, t, z, base))
            for k, geom in enumerate(geoms):
                mask = _layers.roi_mask(geom, shape) if geom else np.ones(shape, dtype=bool)
                mean, std, lo, hi, area = roi_stats(frame, mask)
                n_ann = 0
                for kp in kps:
                    if (kp.t in (-1, t)) and (kp.z in (-1, z)):
                        yi, xi = int(round(kp.y)), int(round(kp.x))
                        if 0 <= yi < shape[0] and 0 <= xi < shape[1] and mask[yi, xi]:
                            n_ann += 1
                self._result_rows.append([img.name, "full frame" if geom is None else f"ROI {k + 1}", t, z,
                                          mean, std, lo, hi, area, n_ann])
        self.results.set_rows(self._result_rows)
        self.session.audit("measure", image=img.name, rows=len(planes) * len(geoms))
        self.say(f"Measured {len(planes) * len(geoms)} row(s).")

    def _clear_results(self) -> None:
        self._result_rows = []
        self.results.set_rows([])

    def _save_table(self, table: Table, default: str) -> None:
        path = ask_save(self, "Save table", "CSV (*.csv)", default)
        if path:
            table.to_csv(path)
            self.say(f"Saved {path}")

    # --------------------------------------------------------------- bleach
    def _roi_mask_for(self, img: Any) -> np.ndarray:
        shape = _layers.image_data(img).shape[-2:]
        geom = _layers.roi_geometry(self.viewer, img)
        return _layers.roi_mask(geom, shape) if geom else np.ones(shape, dtype=bool)

    def bleach_fit(self) -> None:
        """ROI mean over time with an exponential decay fit."""
        img = self.image()
        if img is None:
            return
        n_t = _layers.axis_size(img, "t")
        if n_t < 3:
            self.say("Bleaching fit needs a time series with ≥ 3 frames.", "warning")
            return
        mask = self._roi_mask_for(img)
        base = _layers.current_index(self.viewer, img)
        t0, z0 = _layers.current_tz(self.viewer, img)

        def _job(progress: Any, cancelled: Any) -> Any:
            means = []
            for t in range(n_t):
                if cancelled():
                    return None
                frame = _layers.plane(img, _layers.index_for_tz(img, t, z0, base))
                means.append(float(frame[mask].mean()))
                progress(int((t + 1) / n_t * 100), f"ROI means {t + 1}/{n_t}")
            return means

        def _done(means: Any) -> None:
            if means is None:
                return
            ax = self.bleach_plot.axes()
            ax.plot(means, "o", ms=3, label="ROI mean")
            try:
                xs, fit, eq = fit_bleach_curve(means)
                ax.plot(xs, fit, "-", label=eq)
                drop = 100.0 * (1 - fit[-1] / fit[0]) if fit[0] else float("nan")
                self.say(f"Bleaching fit: {eq}  (fitted drop {drop:.1f}%)")
            except Exception as exc:
                self.say(f"Exponential fit failed: {exc}", "warning")
            ax.set_xlabel("frame")
            ax.set_ylabel("mean intensity")
            ax.legend(fontsize=7)
            self.bleach_plot.draw()

        self.run_worker(_job, _done, progress=self.progress, label="ROI mean over time…")

    def per_file_table(self) -> None:
        """ROI mean for every open image (same ROI geometry applied to each)."""
        img = self.image()
        if img is None:
            return
        geom = _layers.roi_geometry(self.viewer, img)
        rows = []
        for other in _layers.image_layers(self.viewer):
            shape = _layers.image_data(other).shape[-2:]
            own = _layers.roi_geometry(self.viewer, other) or geom
            mask = _layers.roi_mask(own, shape) if own else np.ones(shape, dtype=bool)
            n_t = _layers.axis_size(other, "t")
            _t, z = _layers.current_tz(self.viewer, other)
            base = _layers.current_index(self.viewer, other)
            means = [float(_layers.plane(other, _layers.index_for_tz(other, t, z, base))[mask].mean()) for t in range(n_t)]
            cur = float(_layers.current_plane(self.viewer, other)[mask].mean())
            drop = 100.0 * (1 - means[-1] / means[0]) if means and means[0] else float("nan")
            rows.append([other.name, n_t, float(np.mean(means)), cur, means[0], means[-1], drop])
        self.per_file.set_rows(rows)
        self.say(f"ROI means for {len(rows)} image(s).")

    # -------------------------------------------------------------- profile
    def line_profiles(self) -> None:
        """Plot raw vs corrected (min-subtracted, normalised) intensity profiles."""
        from scipy.ndimage import map_coordinates

        img = self.image()
        if img is None:
            return
        frame = _layers.current_plane(self.viewer, img)
        h, w = frame.shape
        lines = []
        layer = self._roi_layer(create=False)
        if self.profile_source.currentIndex() == 1:
            if layer is not None:
                for k, (v, kind) in enumerate(zip(layer.data, layer.shape_type)):
                    if str(kind) in ("line", "path"):
                        v = np.asarray(v)[:, -2:]
                        lines.append((f"line {k + 1}", v[0], v[-1]))
            if not lines:
                self.say("Draw a line shape first (Draw line).")
                return
        else:
            geom = _layers.roi_geometry(self.viewer, img)
            x, y, rw, rh = geom["rect"] if geom else (0.0, 0.0, float(w - 1), float(h - 1))
            cy, cx = y + rh / 2, x + rw / 2
            lines = [
                ("vertical", (y, cx), (y + rh, cx)),
                ("horizontal", (cy, x), (cy, x + rw)),
                ("diag TL-BR", (y, x), (y + rh, x + rw)),
                ("diag TR-BL", (y, x + rw), (y + rh, x)),
            ]
        fig = self.profile_plot.figure
        fig.clear()
        ax_raw = fig.add_subplot(211)
        ax_cor = fig.add_subplot(212, sharex=ax_raw)
        for name, p0, p1 in lines:
            n = int(max(2, np.hypot(p1[0] - p0[0], p1[1] - p0[1])))
            ys, xs = np.linspace(p0[0], p1[0], n), np.linspace(p0[1], p1[1], n)
            prof = map_coordinates(frame, [ys, xs], order=1, mode="nearest")
            corr = prof - prof.min()
            corr = corr / corr.max() if corr.max() > 0 else corr
            ax_raw.plot(prof, lw=1, label=name)
            ax_cor.plot(corr, lw=1, label=name)
        ax_raw.set_ylabel("raw")
        ax_cor.set_ylabel("corrected (0–1)")
        ax_cor.set_xlabel("pixel along line")
        ax_raw.legend(fontsize=6, ncol=2)
        self.profile_plot.draw()
        self.say(f"Plotted {len(lines)} profile(s).")
