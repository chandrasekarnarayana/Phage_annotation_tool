"""Assist panel: model suggestions, review queue (A/R/N/P), explain, ranker, timed sessions."""

from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from qtpy.QtWidgets import QLabel, QPlainTextEdit

from phage_annotator.analysis.suggestion_model import LocalPeakSuggestionModel
from phage_annotator.analysis.suggestion_ranker import (
    LightweightSuggestionRanker,
    feature_vector_from_suggestion,
)
from phage_annotator.core.annotation import Keypoint, PointSuggestion
from phage_annotator.spotnet.predictor import DinoMLPSuggestionModel

from .. import _layers
from .._qt_common import (
    PhageWidget,
    PlotCanvas,
    Table,
    ask_open,
    ask_save,
    button,
    center_on,
    check,
    combo,
    dspin,
    path_edit,
    progress_bar,
    row,
    spin,
)

STRATEGIES = [
    "current_view",
    "raw",
    "corrected",
    "mean_projection",
    "max_projection",
    "evidence_consensus",
    "evidence_contradiction",
]
DETECTORS = ["DINOv3 + MLP (learned)", "Rule-based (local peaks)"]
MOVIE_MODALITIES = ("mean_stack", "max_projection")


def default_spotnet_path() -> Optional[Path]:
    """Model file from ``PHAGE_SPOTNET_MODEL`` or ``models/spotnet_dinov3_vits16.pt`` in the source tree.

    Set ``PHAGE_SPOTNET_MODEL=none`` to start with the rule-based detector.
    """
    env = os.environ.get("PHAGE_SPOTNET_MODEL")
    if env is not None and env.strip().lower() in ("", "none", "0", "off"):
        return None
    if env and Path(env).exists():
        return Path(env)
    import phage_annotator

    for base in Path(phage_annotator.__file__).resolve().parents:
        cand = base / "models" / "spotnet_dinov3_vits16.pt"
        if cand.exists():
            return cand
    from .._models import model_path
    return model_path("dino_mlp")


QUEUE_ORDERS = ["most confident first", "most uncertain first", "warmup (balanced A/R)", "position"]
PROPAGATE_SCOPES = ["remaining T at current Z", "remaining Z at current T", "remaining T/Z (grid)"]


def _roi_args(geom: Optional[Dict[str, Any]]) -> Tuple[str, Tuple[float, float, float, float]]:
    if geom is None or geom["shape"] == "polygon":
        return "none", (0.0, 0.0, 0.0, 0.0)
    return ("box" if geom["shape"] == "box" else "circle"), tuple(geom["rect"])  # type: ignore[return-value]


def _filter_polygon(rows: List[PointSuggestion], geom: Optional[Dict[str, Any]], shape: Tuple[int, int]) -> List[PointSuggestion]:
    if geom is None or geom["shape"] != "polygon":
        return rows
    mask = _layers.roi_mask(geom, shape)
    return [s for s in rows if mask[int(np.clip(round(s.y), 0, shape[0] - 1)), int(np.clip(round(s.x), 0, shape[1] - 1))]]


def predict_plane(
    model: Any,
    frame: np.ndarray,
    *,
    image_name: str,
    t: int,
    z: int,
    label: str,
    strategy: str,
    roi: Optional[Dict[str, Any]],
    stack: Optional[np.ndarray] = None,
) -> List[PointSuggestion]:
    """Run a suggestion model on one plane with a GUI strategy key.

    ``model`` is the rule-based :class:`LocalPeakSuggestionModel` or the learned
    :class:`DinoMLPSuggestionModel`. The learned model scores the movie (temporal
    mean plus per-frame dynamics) whenever ``stack`` is given, as it was trained;
    otherwise it scores the plane. The rule-specific strategies (corrected,
    consensus, contradiction) do not apply to it.
    """
    roi_shape, roi_rect = _roi_args(roi)
    kw = dict(image_id=0, image_name=image_name, t=t, z=z, label=label, roi_shape=roi_shape, roi_rect=roi_rect)
    strategy = strategy or "current_view"
    if isinstance(model, DinoMLPSuggestionModel):
        if stack is not None and stack.shape[0] > 1:
            rows = model.predict_from_stack(stack, image_id=0, image_name=image_name, label=label, z_frame=z,
                                            roi_shape=roi_shape, roi_rect=roi_rect)
            for s in rows:
                s.t = t
        else:
            rows = model.predict(frame, **kw)
        return _filter_polygon(rows, roi, frame.shape)
    if strategy == "mean_projection" and stack is not None and stack.shape[0] > 1:
        rows = model.predict_from_stack(stack, image_id=0, image_name=image_name, label=label, z_frame=z,
                                        roi_shape=roi_shape, roi_rect=roi_rect)
        for s in rows:
            s.t = t
    elif strategy == "max_projection" and stack is not None and stack.shape[0] > 1:
        rows = model.predict(np.max(stack, axis=0), strategy="raw", **kw)
        for s in rows:
            s.source_modality = "max_projection"
    elif strategy == "corrected":
        rows = model.predict(frame, strategy="corrected", **kw)
    elif strategy == "evidence_consensus":
        rows = model.predict(frame, strategy="consensus", **kw)
    elif strategy == "evidence_contradiction":
        raw = model.predict(frame, strategy="raw", **kw)
        corr = model.predict(frame, strategy="corrected", **kw)
        r2 = float(model.min_distance_px) ** 2

        def _unmatched(a: List[PointSuggestion], b: List[PointSuggestion]) -> List[PointSuggestion]:
            if not b:
                return list(a)
            bxy = np.array([[s.y, s.x] for s in b])
            return [s for s in a if np.min(np.sum((bxy - [s.y, s.x]) ** 2, axis=1)) > r2]

        rows = _unmatched(raw, corr) + _unmatched(corr, raw)
        for s in rows:
            s.uncertainty_reason = "raw/corrected disagreement"
    else:
        rows = model.predict(frame, strategy="raw", **kw)
    return _filter_polygon(rows, roi, frame.shape)


class AssistWidget(PhageWidget):
    """Model-in-the-loop suggestion review: the app's Assist menu, review queue and explain panel."""

    title = "Assist & Review Queue"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        s = self.session
        self._queue: List[str] = []
        self._focus = -1

        # --- Generation -----------------------------------------------------
        f = self.group("Suggest points")
        self.detector = combo(DETECTORS)
        self.detector.setToolTip("Learned: DoG proposals scored by DINOv3 features + MLP. Rule-based: hand-tuned peak scoring.")
        self.detector.currentIndexChanged.connect(self._on_detector)
        f.addRow("Detector", self.detector)
        self.model_path = path_edit("DINOv3+MLP model (.pt)", "SpotNet model (*.pt)")
        f.addRow("Model file", self.model_path)
        self.model_info = QLabel("")
        self.model_info.setWordWrap(True)
        f.addRow(self.model_info)
        f.addRow(row(button("Load model", self.load_spotnet), button("Save model…", self.save_spotnet),
                     button("Fine-tune on this image", self.finetune_spotnet)))
        f.addRow(button("Batch count folder of movies…", self.batch_count))
        self.use_movie = check("Learned model: score the whole movie (temporal mean + dynamics)", True,
                               "The model was trained on 20-frame movies; scoring a single frame is noisier.")
        f.addRow(self.use_movie)
        self.strategy = combo(STRATEGIES, s.strategy)
        self.strategy.currentTextChanged.connect(self._on_strategy)
        f.addRow("Strategy (rule-based)", self.strategy)
        self.min_dist = spin(6, 1, 100, tip="Minimum distance between proposals (px)")
        self.quantile = dspin(0.995, 0.5, 0.99999, 0.001, 5, "Intensity quantile used to threshold candidates")
        self.sigma = dspin(1.0, 0.3, 10.0, 0.1, 2, "Expected spot sigma (px)")
        f.addRow("Min distance (px)", self.min_dist)
        f.addRow("Threshold quantile", self.quantile)
        f.addRow("Spot sigma (px)", self.sigma)
        self.use_roi = check("Restrict to ROI", False, "Use the selected shape on the image's ROI layer")
        self.replace = check("Replace existing suggestions", False)
        self.all_frames = check("Accept movie-level suggestions as all-frames points", True,
                                "Suggestions computed on the movie (mean projection) describe spots present in every "
                                "frame; accept them with the 'all frames' scope instead of on the current frame only.")
        f.addRow(self.use_roi)
        f.addRow(self.replace)
        f.addRow(self.all_frames)
        self.progress = progress_bar()
        f.addRow(row(
            button("Suggest (current slice)", self.suggest_current),
            button("Suggest (all slices)", self.suggest_all),
        ))
        self.prop_scope = combo(PROPAGATE_SCOPES)
        f.addRow("Propagate", row(self.prop_scope, button("Run", self.propagate)))
        f.addRow(row(self.progress, button("Cancel", self.cancel_workers)))

        # --- Display --------------------------------------------------------
        f = self.group("Display")
        self.score_thr = dspin(s.score_threshold, 0.0, 1.0, 0.05, 2, "Hide suggestions with score below this")
        self.score_thr.valueChanged.connect(self._on_thresholds)
        self.green_thr = dspin(s.green_threshold, 0.0, 1.0, 0.05, 2, "p(accept) at or above this is 'green'")
        self.green_thr.valueChanged.connect(self._on_thresholds)
        f.addRow("Score threshold", self.score_thr)
        f.addRow("Green threshold", self.green_thr)
        self.show_all = check("Show all predictions (ignore threshold)", False)
        self.show_all.toggled.connect(lambda *_: self._on_thresholds())
        self.overlay = check("Show suggestion overlay", True)
        self.overlay.toggled.connect(self._on_overlay)
        f.addRow(self.show_all)
        f.addRow(self.overlay)

        # --- Batch ----------------------------------------------------------
        f = self.group("Batch actions")
        f.addRow(row(
            button("Accept visible", lambda: self.accept_rows(self._visible_rows(), "accept_visible")),
            button("Accept all green", lambda: self.accept_rows(self._green_rows(), "accept_green")),
        ))
        f.addRow(row(
            button("Accept in ROI", lambda: self.accept_rows(self._roi_rows(), "accept_in_roi")),
            button("Reject visible", lambda: self.reject_rows(self._visible_rows(), "reject_visible")),
        ))
        f.addRow(button("Clear suggestions", self.clear))
        self.bc_n = spin(25, 1, 100000)
        self.bc_dx = dspin(0.0, -500, 500, 0.5, 2)
        self.bc_dy = dspin(0.0, -500, 500, 0.5, 2)
        f.addRow("Batch-correct top-N uncertain", self.bc_n)
        f.addRow("Offset dx / dy (px)", row(self.bc_dx, self.bc_dy))
        f.addRow(button("Apply offset", self.batch_correct))

        # --- Review queue ---------------------------------------------------
        f = self.group("Review queue")
        keys = QLabel("Keys: A accept · R reject · N next · P previous · Shift+A accept selected points")
        keys.setWordWrap(True)
        f.addRow(keys)
        self.order = combo(QUEUE_ORDERS)
        self.order.currentTextChanged.connect(lambda *_: self.rebuild_queue())
        self.queue_scope = combo(["current slice", "whole image"])
        self.queue_scope.currentTextChanged.connect(lambda *_: self.rebuild_queue())
        f.addRow("Order", row(self.order, self.queue_scope))
        self.table = Table(["#", "p(accept)", "score", "t", "z", "y", "x", "uncert.", "source"])
        self.table.cellClicked.connect(lambda r, _c: self._focus_key(self.table.key_at(r)))
        f.addRow(self.table)
        f.addRow(row(button("◀ Prev (P)", self.prev), button("Next (N) ▶", self.next)))
        f.addRow(row(button("Accept (A)", self.accept_focused), button("Reject (R)", self.reject_focused)))
        self.explain = QPlainTextEdit()
        self.explain.setReadOnly(True)
        self.explain.setMaximumHeight(150)
        f.addRow("Explain", self.explain)
        self.snap = PlotCanvas(height=2.2)
        f.addRow("Snap view", self.snap)

        # --- Learning -------------------------------------------------------
        f = self.group("Ranker (interactive learning)")
        self.ranker_info = QLabel("Ranker untrained — accept/reject suggestions, then train.")
        self.ranker_info.setWordWrap(True)
        f.addRow(self.ranker_info)
        f.addRow(row(
            button("Train ranker now", self.train_ranker),
            button("Calibration…", self.show_calibration),
        ))
        f.addRow(row(button("Save ranker…", self.save_ranker), button("Load ranker…", self.load_ranker)))
        self.calib = PlotCanvas(height=2.2)
        self.calib.setVisible(False)
        f.addRow(self.calib)

        # --- Timed sessions -------------------------------------------------
        f = self.group("Timed session")
        self.timed_label = QLabel("No session running.")
        f.addRow(self.timed_label)
        f.addRow(row(
            button("Start (with assist)", lambda: self.start_timed(True)),
            button("Start (without)", lambda: self.start_timed(False)),
        ))
        f.addRow(button("Stop and report", self.stop_timed))

        s.subscribe("suggestions", lambda **_: self.rebuild_queue())
        s.subscribe("audit", lambda **_: self._update_timed())
        self.viewer.dims.events.current_step.connect(self._on_dims)
        self._bind_keys(self.viewer)
        for layer in self.viewer.layers:
            if (layer.metadata or {}).get(_layers.ROLE) == "suggestions":
                self._bind_keys(layer)
        self.viewer.layers.events.inserted.connect(self._on_inserted)
        path = getattr(s, "spotnet_path", None) or default_spotnet_path()
        if path:
            self.model_path.edit.setText(str(path))
        if getattr(s, "spotnet", None) is not None:
            self._show_model_info(s.spotnet)
        elif path:
            self.load_spotnet(quiet=True)
        if getattr(s, "spotnet", None) is None:
            self.detector.setCurrentIndex(1)
            self.model_info.setText("No learned model loaded - using the rule-based detector. "
                                    "Train one with phage-annotator-train-spotnet, then load it here.")
        self.rebuild_queue()

    # ------------------------------------------------------------- key binds
    def _bind_keys(self, target: Any) -> None:
        for key, fn in (
            ("a", lambda *_: self.accept_focused()),
            ("r", lambda *_: self.reject_focused()),
            ("n", lambda *_: self.next()),
            ("p", lambda *_: self.prev()),
            ("Shift-a", lambda *_: self.accept_selected()),
        ):
            try:
                target.bind_key(key, fn, overwrite=True)
            except Exception:
                pass

    def _on_inserted(self, event: Any) -> None:
        layer = event.value
        if (layer.metadata or {}).get(_layers.ROLE) == "suggestions":
            self._bind_keys(layer)

    # ------------------------------------------------------------------ setup
    def _learned(self) -> bool:
        return self.detector.currentIndex() == 0

    def _on_detector(self, *_: Any) -> None:
        if self._learned() and getattr(self.session, "spotnet", None) is None and not self.load_spotnet(quiet=True):
            self.say("Load a DINOv3+MLP model file first.", "warning")
            self.detector.setCurrentIndex(1)
            return
        # learned scores are probabilities with a tuned cut-off; rule scores are not
        model = getattr(self.session, "spotnet", None)
        self.score_thr.setValue(float(model.threshold) if self._learned() and model is not None else 0.0)

    def _show_model_info(self, model: DinoMLPSuggestionModel) -> None:
        net = model.net
        cv = (net.metrics or {}).get("dinov3_mlp") or {}
        txt = f"{net.config.backbone} + MLP · threshold {net.threshold:.2f}"
        if cv:
            txt += f" · cross-validated P {cv.get('precision', 0):.2f} / R {cv.get('recall', 0):.2f} / F1 {cv.get('f1', 0):.2f}"
        if net.info.get("finetuned"):
            txt += f" · fine-tuned ×{net.info['finetuned']}"
        self.model_info.setText(txt)

    def load_spotnet(self, quiet: bool = False) -> bool:
        """Load the DINOv3+MLP model named in the model-file box."""
        path = self.model_path.edit.text().strip()
        if not path or not Path(path).exists():
            if not quiet:
                self.say("Choose an existing model file (.pt).", "warning")
            return False
        try:
            model = DinoMLPSuggestionModel.from_file(path)
        except Exception as exc:  # noqa: BLE001 - surface any load problem to the user
            self.say(f"Could not load model: {exc}", "error")
            return False
        self.session.spotnet = model
        self.session.spotnet_path = path
        self.session.score_threshold = float(model.threshold)
        self.score_thr.setValue(float(model.threshold))
        self._show_model_info(model)
        self.detector.setCurrentIndex(0)
        self.session.audit("spotnet_loaded", path=path)
        if not quiet:
            self.say(f"Loaded learned model {Path(path).name}.")
        return True

    def save_spotnet(self) -> None:
        """Save the current (possibly fine-tuned) learned model."""
        model = getattr(self.session, "spotnet", None)
        if model is None:
            self.say("No learned model loaded.")
            return
        path = ask_save(self, "Save DINOv3+MLP model", "SpotNet model (*.pt)", "spotnet_finetuned.pt")
        if path:
            model.net.save(path)
            self.session.spotnet_path = path
            self.model_path.edit.setText(path)
            self.say(f"Saved model to {path}.")

    def finetune_spotnet(self) -> None:
        """Adapt the learned model to this image's annotations (background job).

        Every proposal inside the ROI (or the whole image) that is not near an
        annotation counts as a negative, so annotate the region completely first.
        Rejected suggestions are added as negatives too.
        """
        from phage_annotator.spotnet.train import finetune_on_image

        img = self.image()
        model = getattr(self.session, "spotnet", None)
        if img is None or model is None:
            self.say("Load a learned model and select an annotated image.", "warning")
            return
        kps = _layers.image_keypoints(self.viewer, img)
        if not kps:
            self.say("Annotate this image first (all spots in the ROI or image).", "warning")
            return
        pts = np.unique(np.round([[k.x, k.y] for k in kps], 1), axis=0)
        h, w = _layers.image_data(img).shape[-2:]
        geom = _layers.roi_geometry(self.viewer, img) if self.use_roi.isChecked() else None
        if geom is not None and geom.get("rect"):
            x, y, rw, rh = geom["rect"]
            region = (max(0, int(x)), max(0, int(y)), min(w, int(np.ceil(x + rw))), min(h, int(np.ceil(y + rh))))
        else:
            region = (0, 0, int(w), int(h))
        rejected = np.array([[d.x, d.y] for d, ok in self.session.decisions if not ok and d.image_name == img.name],
                            float).reshape(-1, 2)
        stack = _layers.stack_along(img, "t", self.viewer) if _layers.axis_size(img, "t") > 1 else None
        mean = stack.mean(axis=0) if stack is not None else np.asarray(_layers.current_plane(self.viewer, img), np.float32)

        def _job(progress: Any, cancelled: Any) -> Any:
            progress(5, "Computing DINOv3 features…")
            return finetune_on_image(model.net, mean, stack, pts, region, negatives_xy=rejected,
                                     progress=lambda p: progress(10 + int(0.9 * p), "Fine-tuning MLP…"),
                                     is_cancelled=cancelled)

        def _done(result: Any) -> None:
            if result is None:
                return
            net, stats = result
            self.session.spotnet = DinoMLPSuggestionModel(net=net)
            self._show_model_info(self.session.spotnet)
            b, a = stats["before"], stats["after"]
            self.session.audit("spotnet_finetuned", image=img.name, positives=stats["positives"])
            self.say(f"Fine-tuned on {stats['positives']} points / {stats['candidates']} proposals. "
                     f"On this image F1 {b['f1']:.2f} → {a['f1']:.2f} (training data, not a test score). "
                     "Save the model to keep it.")

        self.run_worker(_job, _done, progress=self.progress, label="Fine-tune learned model")

    def batch_count(self, folder: Optional[str] = None, out: Optional[str] = None) -> None:
        """Count spots in every movie under a folder with the learned model; writes a counts CSV."""
        from qtpy.QtWidgets import QFileDialog

        from phage_annotator.spotnet.count import count_movies, find_movies, write_rows

        model = getattr(self.session, "spotnet", None)  # current model, including any fine-tuning
        if model is None:
            self.say("Load a learned model first.", "warning")
            return
        folder = folder or QFileDialog.getExistingDirectory(self, "Folder of movies to count")
        if not folder:
            return
        out = out or ask_save(self, "Save counts", "CSV (*.csv)", str(Path(folder) / "spotnet_counts.csv"))
        if not out:
            return
        movies = find_movies(folder)
        if not movies:
            self.say("No .tif movies found in that folder.", "warning")
            return
        points_dir = str(Path(out).with_suffix("")) + "_points"

        def _job(progress: Any, cancelled: Any) -> Any:
            return count_movies(model, movies, root=folder, points_dir=points_dir, progress=progress,
                                is_cancelled=cancelled)

        def _done(rows: Any) -> None:
            if rows is None:
                return
            write_rows(rows, out)
            ok = [r for r in rows if "count" in r]
            total = sum(r["count"] for r in ok)
            self.session.audit("spotnet_batch_count", folder=folder, movies=len(ok), total=total)
            self.say(f"Counted {len(ok)} movie(s), {total} spots in total → {out} (points in {points_dir}).")

        self.run_worker(_job, _done, progress=self.progress, label="Batch count")

    def _model(self) -> Any:
        if self._learned() and getattr(self.session, "spotnet", None) is not None:
            return self.session.spotnet
        return LocalPeakSuggestionModel(
            min_distance_px=int(self.min_dist.value()),
            threshold_quantile=float(self.quantile.value()),
            scale_sigma=float(self.sigma.value()),
        )

    def _on_strategy(self, text: str) -> None:
        self.session.strategy = text
        self.session.audit("strategy_changed", strategy=text)

    def _on_thresholds(self, *_: Any) -> None:
        self.session.score_threshold = float(self.score_thr.value())
        self.session.green_threshold = float(self.green_thr.value())
        layer = self._layer(create=False)
        if layer is not None:
            _layers.refresh_suggestion_display(layer, self.session, show_all=self.show_all.isChecked())
        self.rebuild_queue()

    def _on_overlay(self, on: bool) -> None:
        layer = self._layer(create=False)
        if layer is not None:
            layer.visible = bool(on)

    def _layer(self, create: bool = True) -> Optional[Any]:
        img = self.image(required=create)
        if img is None:
            return None
        layer = _layers.get_suggestion_layer(self.viewer, img, create=create)
        if layer is not None and create:
            self._bind_keys(layer)
        return layer

    def _on_dims(self, *_: Any) -> None:
        if self.queue_scope.currentIndex() == 0:
            self.rebuild_queue()

    # ------------------------------------------------------------- generation
    def _finish_generation(self, img: Any, rows: List[PointSuggestion], what: str) -> None:
        if rows is None:
            self.say(f"{what} cancelled.")
            return
        session = self.session
        for s_ in rows:
            s_.meta["generated_at_ts"] = time.time()
            s_.meta.setdefault("generator_score", float(s_.score))
        if session.ranker_trained and rows:
            session.ranker.apply_to_suggestions(rows)
        with _layers.quiet():
            _layers.add_suggestions(self.viewer, img, rows, replace=self.replace.isChecked())
        layer = _layers.get_suggestion_layer(self.viewer, img)
        self._bind_keys(layer)
        _layers.refresh_suggestion_display(layer, session, show_all=self.show_all.isChecked())
        session.audit("suggestions_generated", count=len(rows), strategy=self.strategy.currentText(), scope=what)
        source = (f"learned model (threshold {self.session.spotnet.threshold:.2f})"
                  if self._learned() and getattr(self.session, "spotnet", None) is not None
                  else f"strategy '{self.strategy.currentText()}'")
        self.say(f"{what}: {len(rows)} suggestion(s) from {source}.")
        self.rebuild_queue()

    def suggest_current(self) -> None:
        """Suggest points on the visible plane."""
        img = self.image()
        if img is None:
            return
        t, z = _layers.current_tz(self.viewer, img)
        frame = _layers.current_plane(self.viewer, img)
        strategy = self.strategy.currentText()
        model = self._model()
        learned = isinstance(model, DinoMLPSuggestionModel)
        stack = None
        wants_stack = (learned and self.use_movie.isChecked()) or (
            not learned and strategy in ("mean_projection", "max_projection"))
        if wants_stack and _layers.axis_size(img, "t") > 1:
            stack = _layers.stack_along(img, "t", self.viewer)
        elif learned and wants_stack and _layers.axis_size(img, "z") > 1:
            self.say(f"{img.name} is read as Z planes, so only the current plane is scored. If it is a movie, "
                     "set Project > 'Interpret 3-D stack as: time' for movie-level suggestions.", level="warning")
        roi = _layers.roi_geometry(self.viewer, img) if self.use_roi.isChecked() else None
        label = self.session.current_label
        what = "Suggest (movie)" if (learned and stack is not None) else "Suggest (current slice)"
        if not learned:
            rows = predict_plane(model, frame, image_name=img.name, t=t, z=z, label=label, strategy=strategy,
                                 roi=roi, stack=stack)
            self._finish_generation(img, rows, what)
            return

        def _job(progress: Any, cancelled: Any) -> Optional[List[PointSuggestion]]:
            progress(10, "DINOv3 features + MLP…")
            out = predict_plane(model, frame, image_name=img.name, t=t, z=z, label=label, strategy=strategy,
                                roi=roi, stack=stack)
            return None if cancelled() else out

        self.run_worker(_job, lambda rows: self._finish_generation(img, rows, what), progress=self.progress, label=what)

    def _targets(self, img: Any, scope: str) -> List[Tuple[int, int]]:
        t0, z0 = _layers.current_tz(self.viewer, img)
        nt, nz = _layers.axis_size(img, "t"), _layers.axis_size(img, "z")
        if scope == "all":
            return [(t, z) for t in range(nt) for z in range(nz)]
        if scope == PROPAGATE_SCOPES[0]:
            return [(t, z0) for t in range(t0 + 1, nt)]
        if scope == PROPAGATE_SCOPES[1]:
            return [(t0, z) for z in range(z0 + 1, nz)]
        return [(t, z) for t in range(t0, nt) for z in range(nz) if not (t == t0 and z <= z0)]

    def _run_many(self, scope: str, what: str) -> None:
        img = self.image()
        if img is None:
            return
        targets = self._targets(img, scope)
        if not targets:
            self.say("No slices to process.")
            return
        model = self._model()
        strategy = self.strategy.currentText()
        if strategy in ("mean_projection", "max_projection"):
            strategy = "raw"  # projections are slice-independent; run per-slice detection instead
        roi = _layers.roi_geometry(self.viewer, img) if self.use_roi.isChecked() else None
        label = self.session.current_label
        base = _layers.current_index(self.viewer, img)

        def _job(progress: Any, cancelled: Any) -> Optional[List[PointSuggestion]]:
            out: List[PointSuggestion] = []
            for k, (t, z) in enumerate(targets):
                if cancelled():
                    return None
                frame = _layers.plane(img, _layers.index_for_tz(img, t, z, base))
                out.extend(predict_plane(model, frame, image_name=img.name, t=t, z=z, label=label,
                                         strategy=strategy, roi=roi))
                progress(int((k + 1) / len(targets) * 100), f"{what}: {k + 1}/{len(targets)} slices")
            return out

        self.run_worker(_job, lambda rows: self._finish_generation(img, rows, what), progress=self.progress, label=what)

    def suggest_all(self) -> None:
        """Suggest points on every T/Z slice (background job)."""
        self._run_many("all", "Suggest (all slices)")

    def propagate(self) -> None:
        """Generate suggestions on the remaining slices after the current one."""
        self._run_many(self.prop_scope.currentText(), "Propagate suggestions")

    # ------------------------------------------------------------ row helpers
    def _row_conf(self, layer: Any, i: int) -> float:
        return _layers.suggestion_confidence(layer.features.iloc[i])

    def _on_current_slice(self, layer: Any, img: Any) -> np.ndarray:
        n = len(layer.data)
        if n == 0 or layer.ndim == 2:
            return np.ones(n, dtype=bool)
        idx = np.asarray(_layers.current_index(self.viewer, img), dtype=float)
        lead = np.round(np.asarray(layer.data)[:, : layer.ndim - 2])
        return np.all(lead == idx[: layer.ndim - 2], axis=1)

    def _visible_rows(self) -> List[int]:
        layer, img = self._layer(create=False), self.image(required=False)
        if layer is None or img is None:
            return []
        mask = self._on_current_slice(layer, img) & np.asarray(layer.shown, dtype=bool)
        return list(np.flatnonzero(mask))

    def _green_rows(self) -> List[int]:
        layer = self._layer(create=False)
        if layer is None:
            return []
        return [i for i in range(len(layer.data))
                if self._row_conf(layer, i) >= self.session.green_threshold and bool(layer.shown[i])]

    def _roi_rows(self) -> List[int]:
        layer, img = self._layer(create=False), self.image(required=False)
        if layer is None or img is None:
            return []
        geom = _layers.roi_geometry(self.viewer, img)
        if geom is None:
            self.say("Draw an ROI first (ROI panel).", "warning")
            return []
        shape = _layers.image_data(img).shape[-2:]
        mask = _layers.roi_mask(geom, shape)
        data = np.asarray(layer.data)
        out = []
        for i in range(len(data)):
            y, x = int(round(data[i, -2])), int(round(data[i, -1]))
            if 0 <= y < shape[0] and 0 <= x < shape[1] and mask[y, x] and bool(layer.shown[i]):
                out.append(i)
        return out

    # ---------------------------------------------------------------- decide
    def accept_rows(self, rows: Sequence[int], reason: str = "accept") -> int:
        """Commit suggestion rows as annotations; returns how many were accepted."""
        img = self.image()
        layer = self._layer(create=False)
        rows = sorted(set(int(r) for r in rows))
        if img is None or layer is None or not rows:
            self.say("No suggestions to accept.")
            return 0
        pending = [(i, _layers.suggestion_from_row(layer, img, i, self.session)) for i in rows]
        any_movie = self.all_frames.isChecked() and any(s_.source_modality in MOVIE_MODALITIES for _, s_ in pending)
        targets = [layer, _layers.get_annotation_layer(self.viewer, img, "current")]
        if any_movie:
            targets.append(_layers.get_annotation_layer(self.viewer, img, "all"))
        self.session.push_undo(reason, targets)
        kps: List[Keypoint] = []
        for i, s_ in pending:
            conf = self._row_conf(layer, i)
            movie_level = self.all_frames.isChecked() and s_.source_modality in MOVIE_MODALITIES
            kp = Keypoint(
                image_id=0, image_name=img.name, t=-1 if movie_level else s_.t, z=-1 if movie_level else s_.z,
                y=s_.y, x=s_.x, label=s_.label,
                source="assist", meta={
                    "suggestion_id": s_.suggestion_id,
                    "generator_score": float(s_.meta.get("generator_score", s_.score)),
                    "annotator": self.session.current_user,
                    "timestamp": time.time(),
                    "source_modality": s_.source_modality,
                },
            )
            kp.confidence = float(conf)
            kps.append(kp)
            s_.status = "accepted"
            self.session.decisions.append((copy.deepcopy(s_), True))
            self.session.audit("suggestion_command", command="accept_suggestion", suggestion_id=s_.suggestion_id)
        with _layers.quiet():
            _layers.keypoints_to_layers(self.viewer, img, kps)
            _layers.remove_rows(layer, rows)
        _layers.refresh_suggestion_display(layer, self.session, show_all=self.show_all.isChecked())
        self.session.emit("suggestions")
        self.session.emit("annotations")
        self.say(f"Accepted {len(rows)} suggestion(s).")
        return len(rows)

    def reject_rows(self, rows: Sequence[int], reason: str = "reject") -> int:
        """Discard suggestion rows (recorded as negative examples for the ranker)."""
        img = self.image()
        layer = self._layer(create=False)
        rows = sorted(set(int(r) for r in rows))
        if img is None or layer is None or not rows:
            self.say("No suggestions to reject.")
            return 0
        self.session.push_undo(reason, [layer])
        for i in rows:
            s_ = _layers.suggestion_from_row(layer, img, i, self.session)
            s_.status = "rejected"
            self.session.decisions.append((copy.deepcopy(s_), False))
            self.session.audit("suggestion_command", command="reject_suggestion", suggestion_id=s_.suggestion_id)
        _layers.remove_rows(layer, rows)
        _layers.refresh_suggestion_display(layer, self.session, show_all=self.show_all.isChecked())
        self.session.emit("suggestions")
        self.say(f"Rejected {len(rows)} suggestion(s).")
        return len(rows)

    def clear(self) -> None:
        """Remove all pending suggestions for the image (not recorded as rejections)."""
        layer = self._layer(create=False)
        if layer is None or len(layer.data) == 0:
            return
        self.session.push_undo("clear suggestions", [layer])
        _layers.set_points(layer, np.empty((0, layer.ndim)), _layers.empty_features(_layers.SUGGESTION_COLUMNS))
        self.session.audit("suggestions_cleared")
        self.session.emit("suggestions")
        self.say("Cleared suggestions.")

    def batch_correct(self) -> None:
        """Shift the top-N most uncertain visible suggestions by (dx, dy)."""
        layer, img = self._layer(create=False), self.image()
        rows = self._visible_rows()
        if layer is None or img is None or not rows:
            self.say("No visible suggestions to batch-correct.")
            return
        rows = sorted(rows, key=lambda i: abs(self._row_conf(layer, i) - 0.5))[: int(self.bc_n.value())]
        dx, dy = float(self.bc_dx.value()), float(self.bc_dy.value())
        h, w = _layers.image_data(img).shape[-2:]
        self.session.push_undo("batch correct offset", [layer])
        data = np.asarray(layer.data, dtype=float).copy()
        for i in rows:
            data[i, -2] = float(np.clip(data[i, -2] + dy, 0, h - 1))
            data[i, -1] = float(np.clip(data[i, -1] + dx, 0, w - 1))
            sid = str(layer.features.iloc[i]["suggestion_id"])
            obj = self.session.suggestion_objects.get(sid)
            if obj is not None:
                obj.meta.update({"batch_corrected": True, "batch_dx": dx, "batch_dy": dy})
        with _layers.quiet():
            layer.data = data
        self.session.audit("suggestions_batch_corrected", count=len(rows), dx=dx, dy=dy)
        self.session.emit("suggestions")
        self.say(f"Batch-corrected {len(rows)} suggestion(s) by dx={dx:.2f}, dy={dy:.2f}.")

    # ----------------------------------------------------------------- queue
    def rebuild_queue(self) -> None:
        """Re-rank the pending suggestions shown in the queue."""
        layer, img = self._layer(create=False), self.image(required=False)
        if layer is None or img is None or len(layer.data) == 0:
            self._queue, self._focus = [], -1
            self.table.set_rows([])
            self.explain.setPlainText("")
            return
        candidates = np.asarray(layer.shown, dtype=bool)
        if self.queue_scope.currentIndex() == 0:
            candidates &= self._on_current_slice(layer, img)
        idx = list(np.flatnonzero(candidates))
        conf = {i: self._row_conf(layer, i) for i in idx}
        order = self.order.currentText()
        if order == QUEUE_ORDERS[0]:
            idx.sort(key=lambda i: -conf[i])
        elif order == QUEUE_ORDERS[1]:
            idx.sort(key=lambda i: abs(conf[i] - 0.5))
        elif order == QUEUE_ORDERS[2]:
            hi = sorted(idx, key=lambda i: -conf[i])
            interleaved: List[int] = []
            lo_ptr, hi_ptr = len(hi) - 1, 0
            while hi_ptr <= lo_ptr:
                interleaved.append(hi[hi_ptr])
                if hi_ptr != lo_ptr:
                    interleaved.append(hi[lo_ptr])
                hi_ptr, lo_ptr = hi_ptr + 1, lo_ptr - 1
            idx = interleaved
        else:
            data = np.asarray(layer.data)
            idx.sort(key=lambda i: tuple(data[i]))
        feats = layer.features
        data = np.asarray(layer.data)
        t_axis, z_axis = _layers.leading_axes(img)
        prev_key = self._queue[self._focus] if 0 <= self._focus < len(self._queue) else None
        self._queue = [str(feats.iloc[i]["suggestion_id"]) for i in idx]
        rows = []
        for rank, i in enumerate(idx, 1):
            f = feats.iloc[i]
            p = f.get("p_accept", np.nan)
            u = f.get("uncertainty", np.nan)
            rows.append([
                rank, "" if pd.isna(p) else float(p), float(f["score"]),
                int(round(data[i, t_axis])) if t_axis is not None else 0,
                int(round(data[i, z_axis])) if z_axis is not None else 0,
                float(data[i, -2]), float(data[i, -1]),
                "" if pd.isna(u) else float(u), f.get("source_modality", ""),
            ])
        self.table.set_rows(rows, self._queue)
        self._focus = self._queue.index(prev_key) if prev_key in self._queue else (0 if self._queue else -1)
        self._render_focus(move_camera=False)

    def _row_of(self, sid: str) -> Optional[int]:
        layer = self._layer(create=False)
        if layer is None:
            return None
        hits = np.flatnonzero(layer.features["suggestion_id"].astype(str).to_numpy() == sid)
        return int(hits[0]) if hits.size else None

    def _focus_key(self, sid: Any) -> None:
        if sid in self._queue:
            self._focus = self._queue.index(sid)
            self._render_focus(move_camera=True)

    def _render_focus(self, move_camera: bool = True) -> None:
        layer, img = self._layer(create=False), self.image(required=False)
        if layer is None or img is None or not (0 <= self._focus < len(self._queue)):
            self.explain.setPlainText("Queue empty." if not self._queue else "")
            return
        sid = self._queue[self._focus]
        i = self._row_of(sid)
        if i is None:
            return
        for r in range(self.table.rowCount()):
            if self.table.key_at(r) == sid:
                self.table.blockSignals(True)
                self.table.selectRow(r)
                self.table.blockSignals(False)
                break
        with _layers.quiet():
            layer.selected_data = {i}
        s_ = _layers.suggestion_from_row(layer, img, i, self.session)
        if move_camera:
            center_on(self.viewer, img, s_.t, s_.z, s_.y, s_.x)
        self._explain(layer, i, s_)
        self._snap_view(img, s_)

    def _explain(self, layer: Any, i: int, s_: PointSuggestion) -> None:
        conf = self._row_conf(layer, i)
        lines = [
            f"Suggestion {self._focus + 1}/{len(self._queue)}  id={s_.suggestion_id}",
            f"label={s_.label}  p(accept)/score={conf:.3f}  generator score={float(s_.meta.get('generator_score', s_.score)):.3f}",
            f"position t={s_.t} z={s_.z} y={s_.y:.2f} x={s_.x:.2f}  source={s_.source_modality}",
        ]
        if s_.uncertainty_reason:
            lines.append(f"uncertainty: {s_.uncertainty_reason}")
        comps = dict(s_.score_components or {})
        if comps:
            lines.append("score components:")
            for k, v in sorted(comps.items(), key=lambda kv: -abs(float(kv[1])) if isinstance(kv[1], (int, float)) else 0):
                lines.append(f"  {k:<28} {v:.4f}" if isinstance(v, (int, float)) else f"  {k:<28} {v}")
        self.explain.setPlainText("\n".join(lines))

    def _snap_view(self, img: Any, s_: PointSuggestion, r: int = 16) -> None:
        frame = _layers.plane(img, _layers.index_for_tz(img, s_.t, s_.z, _layers.current_index(self.viewer, img)))
        y, x = int(round(s_.y)), int(round(s_.x))
        y0, x0 = max(0, y - r), max(0, x - r)
        patch = frame[y0: y + r + 1, x0: x + r + 1]
        ax = self.snap.axes()
        if patch.size:
            ax.imshow(patch, cmap="gray", interpolation="nearest")
            ax.plot([s_.x - x0], [s_.y - y0], "o", mfc="none", mec="#2ecc71", ms=14, mew=1.5)
        ax.set_xticks([])
        ax.set_yticks([])
        self.snap.draw()

    def next(self) -> None:
        """Focus the next suggestion in the queue."""
        if self._queue:
            self._focus = (self._focus + 1) % len(self._queue)
            self._render_focus()

    def prev(self) -> None:
        """Focus the previous suggestion in the queue."""
        if self._queue:
            self._focus = (self._focus - 1) % len(self._queue)
            self._render_focus()

    def _decide_focused(self, accept: bool) -> None:
        if not (0 <= self._focus < len(self._queue)):
            self.say("Queue empty — generate suggestions first.")
            return
        sid = self._queue[self._focus]
        i = self._row_of(sid)
        if i is None:
            return
        keep_focus = self._focus
        (self.accept_rows if accept else self.reject_rows)([i])
        if self._queue:
            self._focus = min(keep_focus, len(self._queue) - 1)
            self._render_focus()

    def accept_focused(self) -> None:
        """Accept the focused suggestion and advance."""
        self._decide_focused(True)

    def reject_focused(self) -> None:
        """Reject the focused suggestion and advance."""
        self._decide_focused(False)

    def accept_selected(self) -> None:
        """Accept suggestions selected in the canvas (Shift+A)."""
        layer = self._layer(create=False)
        if layer is not None and layer.selected_data:
            self.accept_rows(sorted(layer.selected_data), "accept_selected")

    # ---------------------------------------------------------------- ranker
    def train_ranker(self) -> None:
        """Fit the calibrated logistic ranker on accept/reject decisions, then re-score."""
        decisions = self.session.decisions
        if len(decisions) < 4 or len({d for _, d in decisions}) < 2:
            self.say("Need at least 4 decisions including both accepts and rejects.", "warning")
            return
        feats, labels = [], []
        for s_, accepted in decisions:
            tmp = copy.copy(s_)
            tmp.score = float(s_.meta.get("generator_score", s_.score))
            feats.append(feature_vector_from_suggestion(tmp))
            labels.append(1.0 if accepted else 0.0)
        ranker = LightweightSuggestionRanker()
        ranker.fit(np.vstack(feats), np.asarray(labels))
        ranker.trained_samples = len(labels)
        self.session.ranker = ranker
        self.session.ranker_trained = True
        self._rescore_pending()
        self._update_ranker_info()
        self.session.audit("ranker_trained", samples=len(labels))
        self.say(f"Ranker trained on {len(labels)} decisions; pending suggestions re-scored.")

    def _rescore_pending(self) -> None:
        layer, img = self._layer(create=False), self.image(required=False)
        if layer is None or img is None or len(layer.data) == 0:
            return
        objs = [_layers.suggestion_from_row(layer, img, i, self.session) for i in range(len(layer.data))]
        for o in objs:
            o.meta.setdefault("generator_score", float(o.score))
            o.score = float(o.meta["generator_score"])
        self.session.ranker.apply_to_suggestions(objs)
        feats = layer.features.copy()
        feats["p_accept"] = [float(o.meta["p_accept"]) for o in objs]
        with _layers.quiet():
            layer.features = feats
        _layers.refresh_suggestion_display(layer, self.session, show_all=self.show_all.isChecked())
        self.rebuild_queue()

    def _update_ranker_info(self) -> None:
        r = self.session.ranker
        if not self.session.ranker_trained:
            self.ranker_info.setText("Ranker untrained.")
            return
        self.ranker_info.setText(
            f"Trained on {r.trained_samples} decisions · ECE={r.calibration_ece:.3f} · Brier={r.calibration_brier:.3f}"
        )

    def show_calibration(self) -> None:
        """Reliability diagram of the calibrated ranker."""
        bins = list(self.session.ranker.calibration_bins_payload or [])
        self.calib.setVisible(True)
        ax = self.calib.axes()
        ax.plot([0, 1], [0, 1], "--", color="#888", lw=1)
        if bins:
            used = [b for b in bins if float(b.get("count", 0)) > 0]
            xs = [float(b["mean_pred"]) for b in used]
            ys = [float(b["empirical"]) for b in used]
            ax.plot(xs, ys, "o-", color="#2a9d8f")
            for b, x_, y_ in zip(used, xs, ys):
                ax.annotate(str(int(b["count"])), (x_, y_), textcoords="offset points", xytext=(4, -10), fontsize=7)
        else:
            ax.text(0.5, 0.5, "train the ranker first", ha="center", va="center", transform=ax.transAxes)
        ax.set_xlabel("predicted p(accept)")
        ax.set_ylabel("observed accept rate")
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        self.calib.draw()

    def save_ranker(self) -> None:
        """Save the ranker weights and calibration to JSON."""
        path = ask_save(self, "Save ranker", "JSON (*.json)", "ranker.json")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.session.ranker.to_dict(), fh, indent=2)
            self.say(f"Saved ranker to {path}")

    def load_ranker(self) -> None:
        """Load a ranker saved by this plugin or the Qt app."""
        paths = ask_open(self, "Load ranker", "JSON (*.json)")
        if not paths:
            return
        with open(paths[0], "r", encoding="utf-8") as fh:
            self.session.ranker = LightweightSuggestionRanker.from_dict(json.load(fh))
        self.session.ranker_trained = True
        self._update_ranker_info()
        self._rescore_pending()
        self.say(f"Loaded ranker from {paths[0]}")

    # ----------------------------------------------------------------- timed
    def start_timed(self, assisted: bool) -> None:
        """Start a throughput session."""
        from .._session import TimedSession

        self.session.timed = TimedSession(assisted=assisted)
        self.overlay.setChecked(assisted)
        self.session.audit("timed_session_started", assisted=assisted)
        self._update_timed()

    def stop_timed(self) -> None:
        """Stop the session and report throughput."""
        timed = self.session.timed
        if timed is None:
            self.say("No timed session running.")
            return
        summary = timed.summary()
        self.session.timed = None
        self.session.audit("timed_session_stopped", **summary)
        msg = (f"Timed session ({summary['mode']}): {summary['elapsed_s']:.0f}s, "
               f"added={summary['added']} accepted={summary['accepted']} rejected={summary['rejected']}, "
               f"{summary['points_per_min']:.1f} points/min")
        self.timed_label.setText(msg)
        self.say(msg, popup=True)

    def _update_timed(self) -> None:
        timed = self.session.timed
        if timed is None:
            return
        s_ = timed.summary()
        self.timed_label.setText(
            f"Running ({s_['mode']}): {s_['elapsed_s']:.0f}s · added {s_['added']} · "
            f"accepted {s_['accepted']} · rejected {s_['rejected']}"
        )
