"""SMLM panel: ThunderSTORM-style localisation (internal / Fiji subprocess / PyImageJ)."""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from qtpy.QtWidgets import QLineEdit, QPlainTextEdit

from phage_annotator.algorithms.smlm_thunderstorm import Localization, SmlmParams
from phage_annotator.core.annotation import Keypoint
from phage_annotator.smlm.backends import ThunderstormBridgeConfig, run_thunderstorm_backend
from phage_annotator.smlm.presets import PRESETS

from .. import _layers
from .._qt_common import (
    PhageWidget,
    ask_save,
    button,
    check,
    combo,
    dspin,
    path_edit,
    progress_bar,
    row,
    spin,
)

BACKENDS = ["internal", "fiji_subprocess", "fiji_pyimagej"]


def frame_range(img: Any, start: int, stop: int) -> List[int]:
    """Clamp a [start, stop) frame range to the image's time axis (stop 0 = end)."""
    n = _layers.axis_size(img, "t")
    stop = n if stop <= 0 or stop > n else stop
    return list(range(max(0, start), stop))


def roi_setup(viewer: Any, img: Any, use_roi: bool) -> Tuple[Optional[np.ndarray], Tuple[float, float, float, float]]:
    """(roi_mask, roi_rect) for SMLM/Deep-STORM runs; whole frame when no ROI."""
    h, w = _layers.image_data(img).shape[-2:]
    geom = _layers.roi_geometry(viewer, img) if use_roi else None
    if geom is None:
        return None, (0.0, 0.0, float(w), float(h))
    x, y, rw, rh = geom["rect"]
    x0, y0 = max(0.0, np.floor(x)), max(0.0, np.floor(y))
    rect = (x0, y0, min(float(w) - x0, np.ceil(rw) + 1), min(float(h) - y0, np.ceil(rh) + 1))
    return _layers.roi_mask(geom, (h, w)), rect


def show_sr(viewer: Any, img: Any, sr: np.ndarray, rect: Sequence[float], upsample: int, name: str) -> Any:
    """Add/replace a super-resolved image aligned with the source pixels."""
    if name in viewer.layers:
        viewer.layers.remove(name)
    scale = np.asarray(img.scale[-2:], dtype=float) / max(1, int(upsample))
    origin = np.asarray(img.translate[-2:], dtype=float) + np.asarray([rect[1], rect[0]]) * np.asarray(img.scale[-2:])
    layer = viewer.add_image(
        sr, name=name, colormap="magma", blending="additive", scale=scale, translate=origin,
        metadata={_layers.ROLE: "sr", _layers.IMAGE_KEY: img.name},
        contrast_limits=(0.0, float(np.percentile(sr, 99.9)) or 1.0) if sr.size else None,
    )
    return layer


def show_locs(viewer: Any, img: Any, yx: np.ndarray, feats: pd.DataFrame, name: str, color_by: str = "frame") -> Any:
    """Add/replace a 2-D localisation Points layer (broadcast over all frames)."""
    if name in viewer.layers:
        viewer.layers.remove(name)
    if len(yx) == 0:
        return None
    return viewer.add_points(
        yx, name=name, size=1.5, symbol="disc", border_width=0, features=feats,
        face_color=color_by if color_by in feats else "#00e5ff", face_colormap="viridis",
        metadata={_layers.ROLE: "localizations", _layers.IMAGE_KEY: img.name},
        scale=img.scale[-2:], translate=img.translate[-2:],
    )


class SmlmWidget(PhageWidget):
    """ThunderSTORM (ROI) and Re-run Last SMLM from the app's SMLM menu and dock."""

    title = "SMLM (ThunderSTORM)"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        d = SmlmParams()
        f = self.group("Backend")
        self.backend = combo(BACKENDS)
        self.backend.currentTextChanged.connect(self._on_backend)
        f.addRow("Backend", self.backend)
        self.fiji = path_edit("Fiji executable (ImageJ-win64.exe / ImageJ-linux64 / Fiji.app)")
        self.macro = path_edit("ThunderSTORM macro (.ijm) — optional", "ImageJ macro (*.ijm)")
        self.timeout = spin(900, 10, 86400)
        self.retries = spin(1, 0, 10)
        f.addRow("Fiji", self.fiji)
        f.addRow("Macro", self.macro)
        f.addRow("Timeout (s) / retries", row(self.timeout, self.retries))
        f.addRow(row(button("Auto-discover Fiji", self.discover), button("Preflight check", self.preflight)))
        self.preflight_out = QPlainTextEdit()
        self.preflight_out.setReadOnly(True)
        self.preflight_out.setMaximumHeight(110)
        self.preflight_out.setVisible(False)
        f.addRow(self.preflight_out)

        f = self.group("Parameters")
        self.preset = combo(["(custom)"] + list(PRESETS), "Balanced")
        self.preset.currentTextChanged.connect(self._apply_preset)
        f.addRow("Preset", self.preset)
        self.pixel_nm = dspin(100.0, 0.0, 10000.0, 1.0, 2, "Camera pixel size (nm); 0 = unknown")
        self.sigma = dspin(d.sigma_px, 0.3, 10.0, 0.1, 2)
        self.fit_r = spin(d.fit_radius_px, 1, 20)
        self.filt = combo(["wavelet_bspline", "dog"], d.filter_type)
        self.dog1 = dspin(d.dog_sigma1, 0.1, 10.0, 0.1, 2)
        self.dog2 = dspin(d.dog_sigma2, 0.1, 20.0, 0.1, 2)
        self.thr = dspin(d.detection_thr_sigma, 0.5, 20.0, 0.1, 2, "Detection threshold in MAD-sigmas")
        self.max_c = spin(d.max_candidates_per_frame, 10, 1000000)
        self.merge = dspin(d.merge_radius_px, 0.0, 10.0, 0.1, 2)
        self.min_ph = dspin(d.min_photons, 0.0, 1e7, 5.0, 1)
        self.max_unc = dspin(d.max_uncertainty_nm, 0.0, 1e4, 1.0, 1)
        self.upsample = spin(d.upsample, 1, 32)
        self.render = combo(["histogram", "gaussian"], d.render_mode)
        self.render_sigma = dspin(d.render_sigma_nm, 0.1, 1000.0, 1.0, 1)
        f.addRow("Pixel size (nm)", self.pixel_nm)
        f.addRow("PSF σ (px) / fit radius", row(self.sigma, self.fit_r))
        f.addRow("Filter", self.filt)
        f.addRow("DoG σ1 / σ2", row(self.dog1, self.dog2))
        f.addRow("Threshold (σ) / max cand.", row(self.thr, self.max_c))
        f.addRow("Merge radius (px)", self.merge)
        f.addRow("Min photons / max unc. (nm)", row(self.min_ph, self.max_unc))
        f.addRow("Render upsample / mode", row(self.upsample, self.render))
        f.addRow("Render σ (nm)", self.render_sigma)

        f = self.group("Run")
        self.start = spin(0, 0, 10000000)
        self.stop = spin(0, 0, 10000000, tip="0 = last frame")
        self.use_roi = check("Restrict to ROI", True)
        f.addRow("Frames [start, stop)", row(self.start, self.stop))
        f.addRow(self.use_roi)
        self.progress = progress_bar()
        f.addRow(row(button("Run ThunderSTORM", self.run), button("Re-run last on ROI", self.rerun)))
        f.addRow(button("Cancel", self.cancel_workers))
        f.addRow(self.progress)
        f.addRow(row(button("Export localisations CSV…", self.export_csv), button("Export SR TIFF…", self.export_sr)))
        f.addRow(row(button("Add as annotations", self.to_annotations), button("Save runbook…", self.save_runbook)))
        self._last: Optional[Dict[str, Any]] = None
        self._apply_preset("Balanced")
        self._on_backend(self.backend.currentText())

    # ------------------------------------------------------------- setup
    def _on_backend(self, name: str) -> None:
        fiji = name != "internal"
        for w in (self.fiji, self.macro, self.timeout, self.retries):
            w.setEnabled(fiji)

    def _apply_preset(self, name: str) -> None:
        preset = PRESETS.get(name, {}).get("thunder")
        if preset is None:
            return
        self.sigma.setValue(preset.sigma_px)
        self.fit_r.setValue(preset.fit_radius_px)
        self.thr.setValue(preset.detection_thr_sigma)
        self.merge.setValue(preset.merge_radius_px)
        self.min_ph.setValue(preset.min_photons)

    def params(self) -> SmlmParams:
        """Current parameters as the core dataclass."""
        return SmlmParams(
            sigma_px=self.sigma.value(), fit_radius_px=self.fit_r.value(), filter_type=self.filt.currentText(),
            dog_sigma1=self.dog1.value(), dog_sigma2=self.dog2.value(), detection_thr_sigma=self.thr.value(),
            max_candidates_per_frame=self.max_c.value(), merge_radius_px=self.merge.value(),
            min_photons=self.min_ph.value(), max_uncertainty_nm=self.max_unc.value(),
            upsample=self.upsample.value(), render_mode=self.render.currentText(),
            render_sigma_nm=self.render_sigma.value(),
        )

    def config(self) -> ThunderstormBridgeConfig:
        """Bridge configuration as the core dataclass."""
        fiji = self.fiji.edit.text().strip()
        return ThunderstormBridgeConfig(
            backend=self.backend.currentText(), fiji_executable=fiji, macro_path=self.macro.edit.text().strip(),
            pyimagej_app_path=str(Path(fiji).parent) if fiji else "", timeout_sec=self.timeout.value(),
            retry_count=self.retries.value(), plugin_parameters={},
        )

    def discover(self) -> None:
        """Find Fiji in standard locations / FIJI_EXECUTABLE / FIJI_APP."""
        from phage_annotator.smlm.backends_discovery import auto_discover_fiji

        found = auto_discover_fiji()
        if found:
            self.fiji.edit.setText(found)
            self.say(f"Found Fiji: {found}")
        else:
            self.say("Fiji not found. Set FIJI_EXECUTABLE or browse to it.", "warning")

    def preflight(self) -> None:
        """Validate the bridge configuration before a long run."""
        from phage_annotator.smlm.preflight import report_to_text, run_preflight

        try:
            report = run_preflight(self.config())
            text = report_to_text(report)
        except Exception as exc:
            text = f"Preflight failed: {exc}"
        self.preflight_out.setVisible(True)
        self.preflight_out.setPlainText(text)

    # --------------------------------------------------------------- run
    def run(self, params: Optional[SmlmParams] = None, config: Optional[ThunderstormBridgeConfig] = None,
            frames_sel: Optional[Tuple[int, int]] = None) -> None:
        """Localise emitters over the frame range (background job)."""
        img = self.image()
        if img is None:
            return
        params = params or self.params()
        config = config or self.config()
        start, stop = frames_sel or (self.start.value(), self.stop.value())
        frames = frame_range(img, start, stop)
        if not frames:
            self.say("Empty frame range.", "warning")
            return
        roi_mask, rect = roi_setup(self.viewer, img, self.use_roi.isChecked())
        pixel_nm = float(self.pixel_nm.value()) or None
        _t, z = _layers.current_tz(self.viewer, img)
        base = _layers.current_index(self.viewer, img)

        def _iter() -> Any:
            for t in frames:
                yield t, _layers.plane(img, _layers.index_for_tz(img, t, z, base))

        def _job(progress: Any, cancelled: Any) -> Any:
            started = time.time()
            locs, sr, info = run_thunderstorm_backend(
                _iter(), total_frames=len(frames), roi_mask=roi_mask, roi_rect=rect, crop_offset=(0, 0),
                params=params, pixel_size_nm=pixel_nm, config=config,
                progress_cb=progress,
                is_cancelled=cancelled,
            )
            return locs, sr, dict(info or {}, runtime_s=time.time() - started)

        def _done(result: Any) -> None:
            locs, sr, info = result
            self._last = {"params": params, "config": config, "frames": (start, stop), "rect": rect,
                          "locs": locs, "sr": sr, "pixel_nm": pixel_nm, "image": img.name, "info": info}
            self.session.last_smlm = self._last
            self._show(img, locs, sr, rect, params.upsample)
            self.session.audit("smlm_run", backend=config.backend, localizations=len(locs), frames=len(frames))
            self.say(f"{len(locs)} localisation(s) from {len(frames)} frame(s) "
                     f"[{info.get('backend', config.backend)}, {info.get('runtime_s', 0):.1f}s].")

        self.run_worker(_job, _done, progress=self.progress, label="Running ThunderSTORM…")

    def rerun(self) -> None:
        """Repeat the last run's parameters on the current ROI."""
        last = self.session.last_smlm
        if not last:
            self.say("No previous SMLM run in this session.")
            return
        self.run(params=last["params"], config=last["config"], frames_sel=last["frames"])

    def _show(self, img: Any, locs: Sequence[Localization], sr: np.ndarray, rect: Sequence[float], upsample: int) -> None:
        df = self._dataframe(locs)
        yx = df[["y_px", "x_px"]].to_numpy() if len(df) else np.empty((0, 2))
        show_locs(self.viewer, img, yx, df[["frame", "photons", "sigma_px", "uncertainty_px"]] if len(df) else df,
                  f"{img.name} localizations")
        show_sr(self.viewer, img, np.asarray(sr, dtype=np.float32), rect, upsample, f"{img.name} SR (ThunderSTORM)")
        self.viewer.layers.selection.active = img

    @staticmethod
    def _dataframe(locs: Sequence[Localization]) -> pd.DataFrame:
        return pd.DataFrame(
            [{"frame": l.frame_index, "x_px": l.x_px, "y_px": l.y_px, "sigma_px": l.sigma_px, "photons": l.photons,
              "background": l.background, "uncertainty_px": l.uncertainty_px} for l in locs],
            columns=["frame", "x_px", "y_px", "sigma_px", "photons", "background", "uncertainty_px"],
        )

    # ------------------------------------------------------------ export
    def export_csv(self) -> None:
        """Write localisations in ThunderSTORM CSV layout (nm when the pixel size is known)."""
        if not self._last:
            self.say("Run ThunderSTORM first.")
            return
        path = ask_save(self, "Export localisations", "CSV (*.csv)", "localizations.csv")
        if not path:
            return
        df = self._dataframe(self._last["locs"])
        px = self._last["pixel_nm"]
        out = pd.DataFrame({"id": np.arange(1, len(df) + 1), "frame": df["frame"] + 1})
        if px:
            out["x [nm]"], out["y [nm]"] = df["x_px"] * px, df["y_px"] * px
            out["sigma [nm]"], out["uncertainty [nm]"] = df["sigma_px"] * px, df["uncertainty_px"] * px
        else:
            out["x [px]"], out["y [px]"] = df["x_px"], df["y_px"]
            out["sigma [px]"], out["uncertainty [px]"] = df["sigma_px"], df["uncertainty_px"]
        out["intensity [photon]"], out["offset [photon]"] = df["photons"], df["background"]
        out.to_csv(path, index=False)
        self.say(f"Wrote {len(out)} localisations to {path}")

    def export_sr(self) -> None:
        """Save the rendered SR image as TIFF."""
        import tifffile

        if not self._last:
            self.say("Run ThunderSTORM first.")
            return
        path = ask_save(self, "Export SR image", "TIFF (*.tif)", "sr.tif")
        if path:
            tifffile.imwrite(path, np.asarray(self._last["sr"], dtype=np.float32))
            self.say(f"Saved {path}")

    def to_annotations(self) -> None:
        """Commit localisations as per-frame annotations (label 'localization')."""
        img = self.image()
        if img is None or not self._last:
            self.say("Run ThunderSTORM first.")
            return
        ann = _layers.get_annotation_layer(self.viewer, img, "current")
        self.session.push_undo("SMLM to annotations", [ann])
        _t, z = _layers.current_tz(self.viewer, img)
        kps = [Keypoint(image_id=0, image_name=img.name, t=int(l.frame_index), z=z, y=l.y_px, x=l.x_px,
                        label="localization", source="smlm",
                        meta={"photons": l.photons, "sigma_px": l.sigma_px, "uncertainty_px": l.uncertainty_px,
                              "background": l.background})
               for l in self._last["locs"]]
        _layers.keypoints_to_layers(self.viewer, img, kps)
        self.session.audit("annotation_added", count=len(kps), source="smlm")
        self.say(f"Added {len(kps)} localisation annotations.")

    def save_runbook(self) -> None:
        """Reproducibility runbook: exact parameters, backend config and run info."""
        if not self._last:
            self.say("Run ThunderSTORM first.")
            return
        path = ask_save(self, "Save runbook", "JSON (*.json)", "smlm_runbook.json")
        if not path:
            return
        last = self._last
        payload = {
            "tool": "napari-phage-annotator",
            "method": "thunderstorm",
            "image": last["image"],
            "frames": list(last["frames"]),
            "roi_rect": list(last["rect"]),
            "pixel_size_nm": last["pixel_nm"],
            "params": asdict(last["params"]),
            "config": {k: v for k, v in asdict(last["config"]).items()},
            "info": last["info"],
            "localizations": len(last["locs"]),
        }
        macro = last["config"].macro_path
        if macro and Path(macro).exists():
            payload["macro_text"] = Path(macro).read_text(encoding="utf-8", errors="ignore")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, default=str)
        self.say(f"Saved runbook to {path}")
