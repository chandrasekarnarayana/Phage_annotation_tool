"""Density panel: ONNX Runtime or PyTorch CNN density maps and particle counts."""

from __future__ import annotations

from typing import Any, Optional

import numpy as np

from .. import _layers, _onnx_subprocess
from .._qt_common import PhageWidget, Table, ask_save, button, check, combo, dspin, path_edit, progress_bar, row, spin


class DensityWidget(PhageWidget):
    """ONNX density / CNN density panels from the app's Advanced Panels."""

    title = "Density"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Model")
        self.backend = combo(["ONNX Runtime (.onnx)", "PyTorch CNN (.pt/.pth)"])
        self.backend.currentIndexChanged.connect(self._on_backend)
        self.model = path_edit("Density model", "Models (*.onnx *.pt *.pth)")
        # Provider discovery imports onnxruntime; keep it out of widget construction.
        self.provider = combo(["auto", "CPUExecutionProvider", "CUDAExecutionProvider", "CoreMLExecutionProvider"])
        self.layout_combo = combo(["NHWC", "NCHW"])
        self.device = combo(["auto", "cpu", "cuda"])
        f.addRow("Backend", self.backend)
        f.addRow("Model", self.model)
        f.addRow("Execution provider", row(self.provider, button("Detect", self._detect_providers)))
        f.addRow("Channel layout", self.layout_combo)
        f.addRow("Torch device", self.device)
        f.addRow(button("Show model metadata", self.metadata))

        f = self.group("Pre-processing & tiling")
        self.norm = combo(["percentile", "zscore", "minmax", "none"])
        self.p_low = dspin(1.0, 0.0, 50.0, 0.5, 2)
        self.p_high = dspin(99.0, 50.0, 100.0, 0.5, 2)
        self.invert = check("Invert intensities", False)
        self.tile = spin(256, 32, 4096, 32)
        self.overlap = spin(32, 0, 1024, 8)
        self.batch = spin(8, 1, 256)
        self.stitch = combo(["weighted", "flat"])
        self.count_scale = dspin(1.0, 0.0, 1e6, 0.1, 4, "Multiplier converting the summed map into a count")
        self.clip = dspin(0.0, 0.0, 1e6, 0.001, 4, "Zero density values below this")
        self.roi_only = check("Restrict to ROI", True)
        f.addRow("Normalise", self.norm)
        f.addRow("Percentiles low / high", row(self.p_low, self.p_high))
        f.addRow(self.invert)
        f.addRow("Tile / overlap / batch", row(self.tile, self.overlap, self.batch))
        f.addRow("Stitching", self.stitch)
        f.addRow("Count scale / clip min", row(self.count_scale, self.clip))
        f.addRow(self.roi_only)

        f = self.group("Run")
        self.all_frames = check("All frames (count per frame)", False)
        f.addRow(self.all_frames)
        self.progress = progress_bar()
        f.addRow(row(button("Run density inference", self.run), button("Cancel", self.cancel_workers)))
        f.addRow(self.progress)
        self.table = Table(["t", "z", "count (total)", "count (ROI)", "tiles", "ms"])
        f.addRow(self.table)
        f.addRow(row(button("Export counts CSV…", lambda: self._save_counts()), button("Export density TIFF…", self.export_map)))
        self._maps: Optional[np.ndarray] = None
        self._on_backend(0)

    def _detect_providers(self) -> None:
        """Replace the provider list with what this onnxruntime build offers."""
        try:
            if _onnx_subprocess.needs_subprocess():
                found = _onnx_subprocess.run("providers", {})
            else:
                from phage_annotator.algorithms.onnx_infer import list_available_providers

                found = list_available_providers()
            providers = ["auto"] + list(found)
        except Exception as exc:
            self.say(f"onnxruntime unavailable: {exc}", "warning")
            return
        current = self.provider.currentText()
        self.provider.clear()
        self.provider.addItems(providers)
        if current in providers:
            self.provider.setCurrentText(current)
        self.say("Providers: " + ", ".join(providers[1:]))

    def _on_backend(self, idx: int) -> None:
        onnx = idx == 0
        self.provider.setEnabled(onnx)
        self.layout_combo.setEnabled(onnx)
        self.device.setEnabled(not onnx)

    def metadata(self) -> None:
        """Print ONNX model inputs/outputs."""
        path = self.model.edit.text().strip()
        if not path:
            self.say("Choose a model first.")
            return
        try:
            if _onnx_subprocess.needs_subprocess():
                meta = _onnx_subprocess.run("metadata", {"model_path": path, "execution_provider": self.provider.currentText()})
            else:
                from phage_annotator.algorithms.onnx_infer import get_model_metadata, load_onnx_session

                meta = get_model_metadata(load_onnx_session(path, self.provider.currentText()))
            self.say(str(meta), popup=True)
        except Exception as exc:
            self.say(f"Could not read model metadata: {exc}", "error")

    def _planes(self, img: Any) -> list:
        if self.all_frames.isChecked():
            return [(t, z) for t in range(_layers.axis_size(img, "t")) for z in range(_layers.axis_size(img, "z"))]
        return [_layers.current_tz(self.viewer, img)]

    def run(self) -> None:
        """Run density inference on the current plane or every frame."""
        img = self.image()
        if img is None:
            return
        path = self.model.edit.text().strip()
        if not path:
            self.say("Choose a model file first.", "warning")
            return
        planes = self._planes(img)
        base = _layers.current_index(self.viewer, img)
        shape = _layers.image_data(img).shape[-2:]
        geom = _layers.roi_geometry(self.viewer, img) if self.roi_only.isChecked() else None
        onnx = self.backend.currentIndex() == 0
        isolated = onnx and _onnx_subprocess.needs_subprocess()
        mask = _layers.roi_mask(geom, tuple(shape)) if geom is not None else None
        if isolated:
            runner = None
        elif onnx:
            runner = self._onnx_runner(self._onnx_options(path, geom), mask)
        else:
            runner = self._torch_runner(path, geom)

        def _job(progress: Any, cancelled: Any) -> Any:
            if isolated:
                # Windows + PyQt5: run onnxruntime in a clean interpreter (see _onnx_subprocess).
                frames = np.stack([_layers.plane(img, _layers.index_for_tz(img, t, z, base)) for t, z in planes])
                progress(5, f"ONNX Runtime (separate process): {len(planes)} plane(s)…")
                out = _onnx_subprocess.run("density", self._onnx_options(path, geom), frames, mask, is_cancelled=cancelled)
                if out is None:
                    return None
                maps, raw = out
                rows = [[t, z, r[0], "" if r[1] is None else r[1], r[2], r[3]] for (t, z), r in zip(planes, raw)]
                return maps, rows
            maps, rows = [], []
            for k, (t, z) in enumerate(planes):
                if cancelled():
                    return None
                frame = _layers.plane(img, _layers.index_for_tz(img, t, z, base))
                dmap, total, roi_count, tiles, ms = runner(frame)
                maps.append(dmap)
                rows.append([t, z, total, "" if roi_count is None else roi_count, tiles, ms])
                progress(int((k + 1) / len(planes) * 100), f"Density {k + 1}/{len(planes)}")
            return np.stack(maps), rows

        def _done(result: Any) -> None:
            if result is None:
                return
            maps, rows = result
            self._maps = maps
            self.table.set_rows(rows)
            name = f"{img.name} density"
            if name in self.viewer.layers:
                self.viewer.layers.remove(name)
            data = maps[0] if len(maps) == 1 else maps
            ndim = data.ndim
            self.viewer.add_image(data, name=name, colormap="turbo", blending="additive", opacity=0.6,
                                  metadata={_layers.ROLE: "density", _layers.IMAGE_KEY: img.name},
                                  scale=img.scale[-ndim:] if ndim == 2 else (1.0,) + tuple(img.scale[-2:]),
                                  translate=img.translate[-ndim:] if ndim == 2 else (0.0,) + tuple(img.translate[-2:]))
            self.viewer.layers.selection.active = img
            total = sum(float(r[2]) for r in rows)
            self.session.audit("density_inference", planes=len(rows), total_count=total)
            self.say(f"Estimated count: {total:.1f} over {len(rows)} plane(s).")

        self.run_worker(_job, _done, progress=self.progress, label="Density inference…")

    def _onnx_options(self, path: str, geom: Any) -> dict:
        """Keyword arguments for the core ``OnnxDensityOptions``."""
        return dict(
            model_path=path, execution_provider=self.provider.currentText(),
            channel_format=self.layout_combo.currentText(), normalize_mode=self.norm.currentText(),
            p_low=self.p_low.value(), p_high=self.p_high.value(), invert=self.invert.isChecked(),
            tile_size=self.tile.value(), overlap=self.overlap.value(), batch_tiles=self.batch.value(),
            count_scale=self.count_scale.value(), threshold_clip_min=self.clip.value(),
            use_roi_only=geom is not None, stitch_mode=self.stitch.currentText(),
        )

    def _onnx_runner(self, options: dict, mask: Any) -> Any:
        from phage_annotator.algorithms.onnx_infer import OnnxDensityOptions, load_onnx_session, run_onnx_density

        opts = OnnxDensityOptions(**options)
        session = load_onnx_session(opts.model_path, opts.execution_provider)

        def _run(frame: np.ndarray) -> Any:
            res = run_onnx_density(frame, opts, session=session, roi_mask=mask)
            return res.density_map, res.count_total, res.count_roi, res.tiles_processed, res.runtime_ms

        return _run

    def _torch_runner(self, path: str, geom: Any) -> Any:
        from phage_annotator.algorithms.density_infer import DensityInferOptions, run_density_inference
        from phage_annotator.algorithms.density_model import DensityPredictor
        from phage_annotator.config.density import DensityConfig
        from phage_annotator.core.session_state import RoiSpec

        predictor = DensityPredictor()
        predictor.load(path, device=self.device.currentText())
        config = DensityConfig(normalize=self.norm.currentText(), p_low=self.p_low.value(), p_high=self.p_high.value(),
                               invert=self.invert.isChecked(), count_scale=self.count_scale.value(),
                               threshold_clip_min=self.clip.value())
        options = DensityInferOptions(tile_size=self.tile.value(), overlap=self.overlap.value(),
                                      batch_tiles=self.batch.value(), use_roi_only=geom is not None,
                                      stitch_mode=self.stitch.currentText(), return_full_frame=True)
        roi_spec = RoiSpec(rect=geom["rect"], shape="circle" if geom["shape"] == "circle" else "box") if geom else None

        def _run(frame: np.ndarray) -> Any:
            res = run_density_inference(frame, predictor, config, roi_spec=roi_spec, options=options)
            return res.density_map, res.count_total, res.count_roi, res.tiles_processed, res.runtime_ms

        return _run

    def _save_counts(self) -> None:
        path = ask_save(self, "Export counts", "CSV (*.csv)", "density_counts.csv")
        if path:
            self.table.to_csv(path)
            self.say(f"Saved {path}")

    def export_map(self) -> None:
        """Save the density map(s) as float32 TIFF."""
        import tifffile

        if self._maps is None:
            self.say("Run density inference first.")
            return
        path = ask_save(self, "Export density map", "TIFF (*.tif)", "density.tif")
        if path:
            tifffile.imwrite(path, self._maps.astype(np.float32))
            self.say(f"Saved {path}")
