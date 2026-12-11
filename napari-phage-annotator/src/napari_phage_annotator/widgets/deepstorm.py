"""Deep-STORM panel: PyTorch super-resolution with tiled, Hanning-blended inference."""

from __future__ import annotations

from typing import Any, Optional

import numpy as np
import pandas as pd

from phage_annotator.algorithms.deepstorm_infer import DeepStormParams, is_torch_available, run_deepstorm_stream
from phage_annotator.smlm.presets import PRESETS

from .. import _layers
from .._qt_common import PhageWidget, ask_save, button, check, combo, dspin, path_edit, progress_bar, row, spin
from .smlm import frame_range, roi_setup, show_locs, show_sr


def _devices() -> list:
    devices = ["auto", "cpu"]
    try:
        import torch

        if torch.cuda.is_available():
            devices.append("cuda")
        if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
            devices.append("mps")
    except Exception:
        pass
    return devices


class DeepStormWidget(PhageWidget):
    """Deep-STORM (ROI) from the app's SMLM menu."""

    title = "Deep-STORM"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Model")
        self.model = path_edit("Deep-STORM model (.pt / .pth, TorchScript or pickled module)", "PyTorch (*.pt *.pth)")
        self.device = combo(_devices())
        f.addRow("Model", self.model)
        f.addRow("Device", self.device)
        if not is_torch_available():
            f.addRow(button("PyTorch not installed — pip install 'phage-annotator[ml]'", lambda: None))

        f = self.group("Parameters")
        self.preset = combo(["(custom)"] + list(PRESETS), "Balanced")
        self.preset.currentTextChanged.connect(self._apply_preset)
        self.patch = spin(64, 32, 256, 16)
        self.overlap = spin(16, 0, 128, 4)
        self.upsample = spin(8, 1, 16)
        self.sigma = dspin(1.3, 0.3, 10.0, 0.1, 2)
        self.norm = combo(["per_patch", "global_roi"])
        self.window = spin(5, 1, 200)
        self.agg = combo(["mean", "stack"])
        f.addRow("Preset", self.preset)
        f.addRow("Patch / overlap / upsample", row(self.patch, self.overlap, self.upsample))
        f.addRow("PSF σ (px)", self.sigma)
        f.addRow("Normalisation", self.norm)
        f.addRow("Frame window / aggregation", row(self.window, self.agg))

        f = self.group("Run")
        self.start = spin(0, 0, 10000000)
        self.stop = spin(0, 0, 10000000, tip="0 = last frame")
        self.use_roi = check("Restrict to ROI", True)
        f.addRow("Frames [start, stop)", row(self.start, self.stop))
        f.addRow(self.use_roi)
        self.progress = progress_bar()
        f.addRow(row(button("Run Deep-STORM", self.run), button("Cancel", self.cancel_workers)))
        f.addRow(self.progress)
        f.addRow(row(button("Export SR TIFF…", self.export_sr), button("Export localisations CSV…", self.export_csv)))
        self._last: Optional[dict] = None
        self._apply_preset("Balanced")

    def _apply_preset(self, name: str) -> None:
        preset = PRESETS.get(name, {}).get("deep")
        if preset is None:
            return
        self.patch.setValue(preset.patch_size)
        self.overlap.setValue(preset.overlap)
        self.upsample.setValue(preset.upsample)
        self.sigma.setValue(preset.sigma_px)
        self.norm.setCurrentText(preset.normalize_mode)
        self.window.setValue(preset.window_size)
        self.agg.setCurrentText(preset.aggregation_mode)

    def _device(self) -> str:
        dev = self.device.currentText()
        if dev != "auto":
            return dev
        try:
            import torch

            if torch.cuda.is_available():
                return "cuda"
            if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
                return "mps"
        except Exception:
            pass
        return "cpu"

    def run(self) -> None:
        """Run tiled Deep-STORM inference (background job)."""
        img = self.image()
        if img is None:
            return
        if not is_torch_available():
            self.say("PyTorch is not installed (pip install 'phage-annotator[ml]').", "error")
            return
        model_path = self.model.edit.text().strip()
        if not model_path:
            self.say("Choose a model file first.", "warning")
            return
        params = DeepStormParams(
            model_path=model_path, patch_size=self.patch.value(), overlap=self.overlap.value(),
            upsample=self.upsample.value(), sigma_px=self.sigma.value(), normalize_mode=self.norm.currentText(),
            window_size=self.window.value(), aggregation_mode=self.agg.currentText(),
        )
        frames = frame_range(img, self.start.value(), self.stop.value())
        _mask, rect = roi_setup(self.viewer, img, self.use_roi.isChecked())
        x, y, w, h = (int(round(v)) for v in rect)
        _t, z = _layers.current_tz(self.viewer, img)
        base = _layers.current_index(self.viewer, img)
        device = self._device()

        def _iter() -> Any:
            for k, t in enumerate(frames):
                yield k, _layers.plane(img, _layers.index_for_tz(img, t, z, base))[y: y + h, x: x + w]

        def _job(progress: Any, cancelled: Any) -> Any:
            # Frames are cropped to the ROI, so the core sees an ROI at the origin.
            sr, locs = run_deepstorm_stream(_iter(), len(frames), (0.0, 0.0, float(w), float(h)), params, device,
                                            progress_cb=progress, is_cancelled=cancelled)
            return sr, locs

        def _done(result: Any) -> None:
            sr, locs = result
            df = pd.DataFrame([{"x_px": l.x_px + x, "y_px": l.y_px + y, "score": l.score} for l in locs],
                              columns=["x_px", "y_px", "score"])
            self._last = {"sr": sr, "locs": df}
            show_sr(self.viewer, img, np.asarray(sr, np.float32), rect, params.upsample, f"{img.name} SR (Deep-STORM)")
            show_locs(self.viewer, img, df[["y_px", "x_px"]].to_numpy(), df[["score"]], f"{img.name} Deep-STORM locs",
                      color_by="score")
            self.viewer.layers.selection.active = img
            self.session.audit("deepstorm_run", frames=len(frames), localizations=len(df), device=device)
            self.say(f"Deep-STORM: {len(df)} localisation(s) from {len(frames)} frame(s) on {device}.")

        self.run_worker(_job, _done, progress=self.progress, label="Running Deep-STORM…")

    def export_sr(self) -> None:
        """Save the SR reconstruction as TIFF."""
        import tifffile

        if not self._last:
            self.say("Run Deep-STORM first.")
            return
        path = ask_save(self, "Export SR image", "TIFF (*.tif)", "deepstorm_sr.tif")
        if path:
            tifffile.imwrite(path, np.asarray(self._last["sr"], dtype=np.float32))
            self.say(f"Saved {path}")

    def export_csv(self) -> None:
        """Save localisations extracted from the SR image."""
        if not self._last:
            self.say("Run Deep-STORM first.")
            return
        path = ask_save(self, "Export localisations", "CSV (*.csv)", "deepstorm_locs.csv")
        if path:
            self._last["locs"].to_csv(path, index=False)
            self.say(f"Saved {path}")
