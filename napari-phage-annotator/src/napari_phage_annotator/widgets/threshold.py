"""Threshold & Analyze Particles panel (ImageJ-style), backed by the core implementations."""

from __future__ import annotations

from typing import Any, List, Optional, Tuple

import numpy as np

from phage_annotator.algorithms.particles import ParticleOptions, analyze_particles
from phage_annotator.analysis.threshold import (
    AUTO_METHODS,
    PostprocessOptions,
    compute_threshold,
    make_mask,
    postprocess_mask,
    smooth_image,
)

from phage_annotator.core.annotation import Keypoint

from .. import _layers
from .._qt_common import (
    PhageWidget,
    Table,
    ask_save,
    button,
    check,
    combo,
    dspin,
    progress_bar,
    row,
    spin,
)


class ThresholdWidget(PhageWidget):
    """Threshold… and Analyze Particles… from the app's Advanced menu."""

    title = "Threshold & Particles"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Threshold")
        self.method = combo(["Manual"] + AUTO_METHODS, "Otsu")
        self.background = combo(["dark", "bright"])
        self.sigma = dspin(0.0, 0.0, 20.0, 0.5, 2, "Gaussian pre-smoothing (0 = off)")
        self.low = dspin(0.0, -1e9, 1e9, 1.0, 2)
        self.high = dspin(0.0, -1e9, 1e9, 1.0, 2, "0 = no upper bound")
        self.roi_only = check("Compute threshold inside ROI only", False)
        f.addRow("Method", self.method)
        f.addRow("Background", self.background)
        f.addRow("Smoothing σ", self.sigma)
        f.addRow("Low / high", row(self.low, self.high))
        f.addRow(self.roi_only)

        f = self.group("Mask post-processing")
        self.min_area = spin(5, 0, 1000000)
        self.fill = check("Fill holes", False)
        self.open_r = spin(1, 0, 20)
        self.close_r = spin(1, 0, 20)
        self.invert = check("Invert", False)
        self.despeckle = check("Despeckle", False)
        self.watershed = check("Watershed split", False)
        f.addRow("Min area (px)", self.min_area)
        f.addRow("Open / close radius", row(self.open_r, self.close_r))
        f.addRow(row(self.fill, self.invert))
        f.addRow(row(self.despeckle, self.watershed))
        self.live = check("Live preview (follows slider)", False)
        self.live.toggled.connect(lambda on: on and self.preview())
        f.addRow(self.live)
        self.progress = progress_bar()
        f.addRow(row(button("Preview (current plane)", self.preview), button("Apply to all frames", self.apply_all)))
        f.addRow(self.progress)

        f = self.group("Analyze particles")
        self.p_min = spin(5, 0, 10000000)
        self.p_max = spin(0, 0, 10000000, tip="0 = no maximum")
        self.c_min = dspin(0.0, 0.0, 1.0, 0.05, 2)
        self.c_max = dspin(1.0, 0.0, 1.0, 0.05, 2)
        self.edges = check("Exclude on edges", True)
        self.holes = check("Include holes", False)
        self.p_ws = check("Watershed split", False)
        self.p_all = check("All frames", False)
        self.outlines = check("Show outlines", True)
        f.addRow("Area (px) min / max", row(self.p_min, self.p_max))
        f.addRow("Circularity min / max", row(self.c_min, self.c_max))
        f.addRow(row(self.edges, self.holes))
        f.addRow(row(self.p_ws, self.p_all))
        f.addRow(self.outlines)
        f.addRow(button("Analyze particles", self.analyze))
        self.table = Table(["frame", "z", "area", "perimeter", "circularity", "x", "y", "eq. diameter"])
        f.addRow(self.table)
        f.addRow(row(button("Save CSV…", self._save), button("Add centroids as annotations", self.to_annotations)))
        self._particles: List[Tuple[int, int, Any]] = []

        self.viewer.dims.events.current_step.connect(lambda *_: self.live.isChecked() and self.preview())

    # ---------------------------------------------------------------- mask
    def _post(self) -> PostprocessOptions:
        return PostprocessOptions(
            min_area_px=int(self.min_area.value()), fill_holes=self.fill.isChecked(),
            open_radius_px=int(self.open_r.value()), close_radius_px=int(self.close_r.value()),
            invert=self.invert.isChecked(), despeckle=self.despeckle.isChecked(),
            watershed_split=self.watershed.isChecked(),
        )

    def _mask(self, frame: np.ndarray, roi: Optional[np.ndarray], update_ui: bool = False) -> np.ndarray:
        img = frame.astype(np.float32, copy=False)
        if self.sigma.value() > 0:
            img = smooth_image(img, float(self.sigma.value()))
        bright = self.background.currentText() == "bright"
        work = (float(img.max()) - img) if bright else img
        method = self.method.currentText()
        if method == "Manual":
            lo = float(self.low.value())
            hi = float(self.high.value()) or None
        else:
            pixels = work[roi] if roi is not None and roi.any() else work
            lo = compute_threshold(pixels, method)
            hi = None
            if update_ui and np.isfinite(lo):
                self.low.blockSignals(True)
                self.low.setValue(float(lo))
                self.low.blockSignals(False)
        mask = make_mask(work, lo, hi)
        mask = postprocess_mask(mask, self._post())
        if roi is not None:
            mask &= roi
        return mask

    def _roi(self, img: Any) -> Optional[np.ndarray]:
        if not self.roi_only.isChecked():
            return None
        geom = _layers.roi_geometry(self.viewer, img)
        return _layers.roi_mask(geom, _layers.image_data(img).shape[-2:]) if geom else None

    def _show_mask(self, img: Any, mask: np.ndarray) -> Any:
        name = f"{img.name} mask"
        labels = mask.astype(np.uint8)
        if name in self.viewer.layers and self.viewer.layers[name].data.shape == labels.shape:
            layer = self.viewer.layers[name]
            layer.data = labels
        else:
            if name in self.viewer.layers:
                self.viewer.layers.remove(name)
            ndim = labels.ndim
            layer = self.viewer.add_labels(
                labels, name=name, opacity=0.45,
                metadata={_layers.ROLE: "mask", _layers.IMAGE_KEY: img.name},
                scale=img.scale[-ndim:], translate=img.translate[-ndim:],
            )
            self.viewer.layers.selection.active = img
        return layer

    def preview(self) -> None:
        """Threshold the visible plane into a 2-D Labels layer."""
        img = self.image()
        if img is None:
            return
        mask = self._mask(_layers.current_plane(self.viewer, img), self._roi(img), update_ui=True)
        self._show_mask(img, mask)
        self.say(f"Threshold ({self.method.currentText()}): {int(mask.sum())} px foreground "
                 f"({100 * mask.mean():.2f}%).")

    def apply_all(self) -> None:
        """Threshold every plane (background job) into a Labels layer matching the image."""
        img = self.image()
        if img is None:
            return
        data = _layers.image_data(img)
        n_lead = max(0, img.ndim - 2)
        lead_shape = data.shape[:n_lead]
        total = int(np.prod(lead_shape)) if n_lead else 1
        roi = self._roi(img)

        def _job(progress: Any, cancelled: Any) -> Any:
            out = np.zeros(data.shape[:n_lead] + data.shape[-2:], dtype=bool)
            for k in range(total):
                if cancelled():
                    return None
                idx = np.unravel_index(k, lead_shape) if n_lead else ()
                out[idx] = self._mask(_layers.plane(img, idx), roi)
                progress(int((k + 1) / total * 100), f"Threshold {k + 1}/{total}")
            return out

        def _done(mask: Any) -> None:
            if mask is not None:
                self._show_mask(img, mask)
                self.say(f"Thresholded {total} plane(s).")

        self.run_worker(_job, _done, progress=self.progress, label="Thresholding all frames…")

    # ------------------------------------------------------------ particles
    def _popts(self) -> ParticleOptions:
        return ParticleOptions(
            min_area_px=int(self.p_min.value()), max_area_px=int(self.p_max.value()) or None,
            min_circularity=float(self.c_min.value()), max_circularity=float(self.c_max.value()),
            exclude_edges=self.edges.isChecked(), include_holes=self.holes.isChecked(),
            watershed_split=self.p_ws.isChecked(),
        )

    def analyze(self) -> None:
        """Measure connected components of the mask (current plane or all frames)."""
        img = self.image()
        if img is None:
            return
        opts = self._popts()
        roi = self._roi(img)
        base = _layers.current_index(self.viewer, img)
        if self.p_all.isChecked():
            planes = [(t, z) for t in range(_layers.axis_size(img, "t")) for z in range(_layers.axis_size(img, "z"))]
        else:
            planes = [_layers.current_tz(self.viewer, img)]
        found: List[Tuple[int, int, Any]] = []
        for t, z in planes:
            mask = self._mask(_layers.plane(img, _layers.index_for_tz(img, t, z, base)), roi)
            for p in analyze_particles(mask, t, opts):
                found.append((t, z, p))
        self._particles = found
        self.table.set_rows([[t, z, p.area_px, p.perimeter_px, p.circularity, p.centroid_x, p.centroid_y, p.eq_diameter]
                             for t, z, p in found])
        self._overlay(img, found)
        self.session.audit("analyze_particles", image=img.name, count=len(found))
        self.say(f"{len(found)} particle(s) in {len(planes)} plane(s).")

    def _overlay(self, img: Any, found: List[Tuple[int, int, Any]]) -> None:
        name = f"{img.name} particles"
        if name in self.viewer.layers:
            self.viewer.layers.remove(name)
        if not found or not self.outlines.isChecked():
            return
        shapes, kinds = [], []
        for t, z, p in found:
            if p.outline and len(p.outline) >= 3:
                shapes.append(np.array([[y, x] for x, y in p.outline], dtype=float))
                kinds.append("polygon")
            else:
                shapes.append(_layers.rect_to_shape(tuple(float(v) for v in p.bbox)))  # (x, y, w, h)
                kinds.append("rectangle")
        self.viewer.add_shapes(shapes, shape_type=kinds, name=name, edge_color="cyan", face_color="transparent",
                               edge_width=1, metadata={_layers.ROLE: "particles", _layers.IMAGE_KEY: img.name},
                               scale=img.scale[-2:], translate=img.translate[-2:])
        self.viewer.layers.selection.active = img

    def _save(self) -> None:
        path = ask_save(self, "Save particles", "CSV (*.csv)", "particles.csv")
        if path:
            self.table.to_csv(path)
            self.say(f"Saved {path}")

    def to_annotations(self) -> None:
        """Commit particle centroids as annotations (source='particles')."""
        img = self.image()
        if img is None or not self._particles:
            self.say("Analyze particles first.")
            return
        ann = _layers.get_annotation_layer(self.viewer, img, "current")
        self.session.push_undo("particles to annotations", [ann])
        kps = [Keypoint(image_id=0, image_name=img.name, t=t, z=z, y=float(p.centroid_y), x=float(p.centroid_x),
                        label=self.session.current_label, source="particles",
                        meta={"area_px": int(p.area_px), "circularity": float(p.circularity),
                              "annotator": self.session.current_user})
               for t, z, p in self._particles]
        _layers.keypoints_to_layers(self.viewer, img, kps)
        self.session.audit("annotation_added", count=len(kps), source="particles")
        self.say(f"Added {len(kps)} annotation(s) from particle centroids.")
