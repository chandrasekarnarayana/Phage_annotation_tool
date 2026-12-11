"""A short image -> prediction -> annotation workflow."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import numpy as np
from qtpy.QtWidgets import QComboBox, QLabel, QProgressBar

from phage_annotator.core.annotation import Keypoint, keypoints_to_dataframe, save_keypoints_json

from .. import _layers
from .._qt_common import PhageWidget, ask_open, ask_save, button, center_on, row
from .kinetics import default_unet_path
from .project import read_annotation_path


class PointEditorWidget(PhageWidget):
    """Predict with the bundled U-Net, then correct points directly on the image."""

    title = "Predict & annotate"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        self._images = []
        self._history = {}
        self._hooked = set()
        self._dragging = set()
        self._drag_recorded = set()
        self._busy = False
        self._worker = None
        self._predictor = None
        self._model_path = None

        f = self.group("1. Open an image")
        f.addRow(button("Open images…", self.open_images))
        self.images = QComboBox()
        self.images.currentIndexChanged.connect(self._select_image)
        f.addRow("Image", self.images)

        f = self.group("2. Predict phages")
        self.scope = QComboBox()
        self.scope.addItems(["Whole movie (all frames)", "Current frame / Z slice"])
        self.scope.currentIndexChanged.connect(self.refresh)
        f.addRow("Predict / annotate", self.scope)
        self.predict_btn = button("Predict phages", self.predict)
        self.cancel_btn = button("Cancel", self.cancel_prediction)
        self.cancel_btn.setEnabled(False)
        f.addRow(row(self.predict_btn, self.cancel_btn))
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        f.addRow(self.progress)
        self.prediction_count = QLabel("No predictions yet.")
        self.prediction_count.setWordWrap(True)
        f.addRow(self.prediction_count)
        self.use_btn = button("Use predictions as annotations", self.use_predictions)
        f.addRow(self.use_btn)

        f = self.group("3. Correct & save")
        f.addRow(row(button("Add points", lambda: self.edit("add")),
                     button("Move / select", lambda: self.edit("select")),
                     button("Delete selected", self.delete_selected)))
        help_text = QLabel("Add: click a phage. Move: drag a point. Delete: select points, then Delete. "
                           "Hold Space to pan; scroll to zoom.")
        help_text.setWordWrap(True)
        f.addRow(help_text)
        self.annotation_count = QLabel()
        f.addRow(self.annotation_count)
        self.undo_btn = button("Undo", self.undo)
        self.redo_btn = button("Redo", self.redo)
        f.addRow(row(self.undo_btn, self.redo_btn))
        f.addRow(row(button("Load annotations…", self.load_annotations),
                     button("Save annotations…", self.save_annotations)))
        self.session.subscribe("annotations", self._annotations_changed)
        self.session.subscribe("undo", self.refresh)
        self.viewer.layers.events.inserted.connect(self._sync_images)
        self.viewer.layers.events.removed.connect(self._sync_images)
        self.viewer.layers.selection.events.active.connect(self._active_changed)
        self.viewer.dims.events.current_step.connect(self.refresh)
        for key, fn in (("Control-z", self.undo), ("Control-Shift-z", self.redo)):
            self.viewer.bind_key(key, lambda *_a, f=fn: f(), overwrite=True)
        self._sync_images()
        self.say("Open an image, predict phages, then correct and save the points.")

    def image(self, required: bool = True) -> Any:
        i = self.images.currentIndex()
        img = self._images[i] if 0 <= i < len(self._images) else None
        if img is None and required:
            self.say("Open an image first.", "warning")
        return img

    def _sync_images(self, *_: Any) -> None:
        selected = self.image(False)
        self._images = _layers.image_layers(self.viewer)
        active = _layers.active_image_layer(self.viewer)
        target = selected if selected in self._images else active
        self.images.blockSignals(True)
        self.images.clear()
        self.images.addItems([img.name for img in self._images])
        if target in self._images:
            self.images.setCurrentIndex(self._images.index(target))
        self.images.blockSignals(False)
        self._update_scope()
        self._annotations_changed()

    def _active_changed(self, *_: Any) -> None:
        selected = self.viewer.layers.selection.active
        if selected is None:
            return  # napari briefly clears selection while inserting/removing a layer
        active = selected if selected in self._images else next(
            (img for img in self._images if img.name == (selected.metadata or {}).get(_layers.IMAGE_KEY)), None)
        if active in self._images and self.image(False) is not active:
            self.images.setCurrentIndex(self._images.index(active))

    def _select_image(self, *_: Any) -> None:
        img = self.image(False)
        if img is not None:
            self.viewer.layers.selection.active = img
            # Only the selected image and its points should cover the canvas.
            for layer in self.viewer.layers:
                if layer in self._images:
                    layer.visible = layer is img
                elif (layer.metadata or {}).get(_layers.IMAGE_KEY):
                    layer.visible = layer.metadata[_layers.IMAGE_KEY] == img.name
            self._update_scope()
        self.refresh()

    def _update_scope(self) -> None:
        img = self.image(False)
        movie = (img is not None and not img.rgb and _layers.axis_size(img, "t") > 1
                 and _layers.axis_size(img, "z") == 1 and img.ndim <= 4)
        self.scope.model().item(0).setEnabled(movie)
        if not movie:
            self.scope.setCurrentIndex(1)
        elif self.scope.property("image_name") != img.name:
            self.scope.setCurrentIndex(0)
        self.scope.setProperty("image_name", img.name if img is not None else "")

    def _scope(self) -> str:
        return "all" if self.scope.currentIndex() == 0 else "current"

    def open_images(self) -> None:
        paths = ask_open(self, "Open images", "TIFF images (*.tif *.tiff)", multi=True)
        if paths:
            try:
                self.viewer.open(paths, plugin="napari-phage-annotator", stack=False)
                self._sync_images()
                self._select_image()
                self.say("Choose an image and click Predict phages, or add points manually.")
            except Exception as exc:
                self.say(f"Could not open images: {exc}", "error")

    def _prediction_layer(self, img: Any) -> Any:
        return next((layer for layer in self.viewer.layers
                     if (layer.metadata or {}).get(_layers.ROLE) == "simple_predictions"
                     and layer.metadata.get(_layers.IMAGE_KEY) == img.name), None)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.cancel_btn.setEnabled(busy)
        self.progress.setVisible(busy)
        self.refresh()

    def cancel_prediction(self) -> None:
        self.cancel_workers()
        self.say("Cancelling prediction…")

    def predict(self) -> None:
        img = self.image()
        if img is None or self._busy:
            return
        if img.rgb or img.ndim > 4:
            self.say("Prediction needs a grayscale image or a TIFF time / Z stack.", "warning")
            return
        path = default_unet_path()
        if path is None:
            self.say("U-Net model not found. Restore models/unet_counter.pt, then try again.", "error")
            return
        scope = self._scope()
        t, z = _layers.current_tz(self.viewer, img)
        # Capture the target before the worker starts; changing images must not redirect results.
        stack = (_layers.stack_along(img, "t", self.viewer) if scope == "all"
                 else _layers.current_plane(self.viewer, img))
        self._set_busy(True)

        def job(progress, cancelled):
            from phage_annotator.unet.predict import UNetPredictor

            if self._predictor is None or self._model_path != str(path):
                self._predictor = UNetPredictor.from_file(path)
                self._model_path = str(path)
            return self._predictor.count_movie(
                stack, progress=lambda n, total: progress(int(100 * n / max(1, total)), "Predicting phages…"),
                is_cancelled=cancelled,
            )

        def done(result):
            if self._worker is not None and self._worker.cancel_flag["cancel"]:
                self.say("Prediction cancelled. Your annotations are unchanged.")
                return
            if img not in self.viewer.layers:
                self.say("The prediction image was closed; results were discarded.")
                return
            self._show_prediction(img, result, scope, t, z)

        try:
            self._worker = self.run_worker(job, done, progress=self.progress, label="Predicting phages…")
            self._worker.finished.connect(lambda: self._set_busy(False))
        except Exception as exc:
            self._set_busy(False)
            self.say(f"Could not start prediction: {exc}", "error")

    def _show_prediction(self, img: Any, result: Any, scope: str, t: int, z: int) -> None:
        selected = self.image(False)
        old = self._prediction_layer(img)
        if old is not None:
            self.viewer.layers.remove(old)
        points = [Keypoint(0, img.name, -1 if scope == "all" else t,
                           -1 if scope == "all" else z, float(y), float(x),
                           source=getattr(result, "info", {}).get("model_kind", "unet"),
                           meta={"model": getattr(result, "info", {}).get("model_kind", "unet"),
                                 "model_path": self._model_path})
                  for x, y in result.points_xy]
        ndim = 2 if scope == "all" else img.ndim
        coords, _ = _layers._keypoints_to_arrays(points, img, ndim)
        layer = self.viewer.add_points(
            coords, ndim=ndim, name=f"{img.name} predictions", size=9,
            face_color="transparent", border_color="#f1c40f", border_width=0.15,
            scale=img.scale[-ndim:], translate=img.translate[-ndim:],
            metadata={_layers.ROLE: "simple_predictions", _layers.IMAGE_KEY: img.name,
                      "keypoints": points, "scope": scope, "t": t, "z": z,
                      "count": result.count, "used": False},
        )
        layer.editable = False
        layer.metadata["model_kind"] = getattr(result, "info", {}).get("model_kind", "unet")
        # Show the model's actual analysis area, including its limit on large images.
        for roi in list(self.viewer.layers):
            if (roi.metadata or {}).get(_layers.ROLE) == "prediction_area" and roi.metadata.get(_layers.IMAGE_KEY) == img.name:
                self.viewer.layers.remove(roi)
        cx, cy, r = result.roi
        corners = np.array([[cy-r, cx-r], [cy-r, cx+r], [cy+r, cx+r], [cy+r, cx-r]])
        if ndim > 2:
            leading = _layers.index_for_tz(img, t, z)
            corners = np.column_stack([np.tile(leading, (4, 1)), corners])
        roi = self.viewer.add_shapes(
            [corners],
            shape_type="ellipse", name=f"{img.name} prediction area", face_color="transparent",
            edge_color="#f1c40f", edge_width=1, scale=img.scale[-ndim:], translate=img.translate[-ndim:],
            metadata={_layers.ROLE: "prediction_area", _layers.IMAGE_KEY: img.name},
        )
        roi.editable = False
        if selected is not None and selected is not img and selected in self._images:
            self.images.setCurrentIndex(self._images.index(selected))
            layer.visible = roi.visible = False
        self.say(f"Predicted {len(points)} spots in {img.name}, inside the yellow circle. "
                 "Use predictions to edit them, or add points manually.")
        self.refresh()

    def use_predictions(self) -> None:
        img = self.image()
        pred = self._prediction_layer(img) if img is not None else None
        if pred is None or pred.metadata["used"]:
            return
        points = pred.metadata["keypoints"]
        existing = _layers.image_keypoints(self.viewer, img)
        # Preserve manual work and avoid adding an overlapping copy on repeat predictions.
        points = [p for p in points if not any(
            p.t == q.t and p.z == q.z and (p.x-q.x)**2 + (p.y-q.y)**2 < 4 for q in existing)]
        layer = _layers.get_annotation_layer(self.viewer, img, pred.metadata["scope"])
        self._watch(layer)
        self.session.push_undo(f"use predictions for {img.name}", [layer])
        _layers.keypoints_to_layers(self.viewer, img, points)
        pred.metadata["used"] = True
        pred.visible = False
        self.scope.setCurrentIndex(0 if pred.metadata["scope"] == "all" else 1)
        self.viewer.layers.selection.active = layer
        layer.mode = "select"
        if pred.metadata["scope"] == "current":
            center_on(self.viewer, img, pred.metadata["t"], pred.metadata["z"],
                      img.data.shape[-2] / 2, img.data.shape[-1] / 2)
        self.session.audit("predictions_used", image=img.name, count=len(points))
        self.say(f"Added {len(points)} editable points. Move or delete mistakes, add missed phages, then Save annotations.")
        self.refresh()

    def _watch(self, layer: Any) -> None:
        if layer in self._hooked:
            return
        self._hooked.add(layer)
        self._history[layer] = self.session._capture_layer(layer)

        def changed(event):
            if _layers._QUIET[0]:
                return
            action = str(getattr(event, "action", "")).lower()
            if not any(action.endswith(a) for a in ("added", "removed", "changed")):
                return
            before = self._history[layer]
            now = self.session._capture_layer(layer)
            if not np.array_equal(before["data"], now["data"]):
                if layer not in self._drag_recorded:
                    self.session.push_undo_state("edit annotation points", {layer.name: before})
                    if layer in self._dragging:
                        self._drag_recorded.add(layer)
                self._history[layer] = now
            self.refresh()

        def drag(_layer, event):
            self._dragging.add(layer)
            try:
                yield
                while event.type == "mouse_move":
                    yield
            finally:
                self._dragging.discard(layer)
                self._drag_recorded.discard(layer)

        # Capture the previous canvas state before the core hook emits annotations.
        layer.events.data.connect(changed, position="first")
        layer.mouse_drag_callbacks.insert(0, drag)

    def _annotations_changed(self, **_: Any) -> None:
        for layer in _layers.annotation_layers(self.viewer):
            self._watch(layer)
            # Programmatic edits and undo use quiet(), followed by this session event.
            self._history[layer] = self.session._capture_layer(layer)
        self.refresh()

    def edit(self, mode: str) -> None:
        img = self.image()
        if img is None:
            return
        layer = _layers.get_annotation_layer(self.viewer, img, self._scope())
        self._watch(layer)
        self.viewer.layers.selection.active = layer
        layer.mode = mode
        if mode == "add":
            layer.selected_data = set()
            layer.feature_defaults = dict(_layers.ANNOTATION_COLUMNS)
            self.session.current_label = "phage"
        self.say("Click phages to add points." if mode == "add" else "Select points to move or delete them.")

    def delete_selected(self) -> None:
        img = self.image(False)
        layer = self.viewer.layers.selection.active
        if img is not None and layer in _layers.annotation_layers(self.viewer, img):
            layer.remove_selected()

    def undo(self) -> None:
        description = self.session.undo()
        if description:
            # A user can restore the same predictions after undoing their insertion.
            for layer in self.viewer.layers:
                if ((layer.metadata or {}).get(_layers.ROLE) == "simple_predictions"
                        and description == f"use predictions for {layer.metadata.get(_layers.IMAGE_KEY)}"):
                    layer.metadata["used"] = False
            self.say(f"Undid {description}.")
        self.refresh()

    def redo(self) -> None:
        description = self.session.redo()
        if description:
            for layer in self.viewer.layers:
                if ((layer.metadata or {}).get(_layers.ROLE) == "simple_predictions"
                        and description == f"use predictions for {layer.metadata.get(_layers.IMAGE_KEY)}"):
                    layer.metadata["used"] = True
            self.say(f"Redid {description}.")
        self.refresh()

    def load_annotations(self) -> None:
        img = self.image()
        if img is None:
            return
        paths = ask_open(self, "Load annotations", "Annotations (*.csv *.json)")
        if not paths:
            return
        try:
            points = read_annotation_path(Path(paths[0]), img.name, None, "phage", img)
            existing = {p.annotation_id for p in _layers.image_keypoints(self.viewer, img)}
            points = [copy.deepcopy(p) for p in points if p.annotation_id not in existing]
            for p in points:
                p.image_name = img.name
            layers = [_layers.get_annotation_layer(self.viewer, img, scope) for scope in ("current", "all")]
            self.session.push_undo("load annotations", layers)
            _layers.keypoints_to_layers(self.viewer, img, points)
            self.say(f"Loaded {len(points)} annotations. Existing points were kept.")
        except Exception as exc:
            self.say(f"Could not load annotations: {exc}", "error")

    def save_annotations(self) -> None:
        img = self.image()
        if img is None:
            return
        path = ask_save(self, "Save annotations", "CSV (*.csv);;JSON (*.json)", f"{img.name}_annotations.csv")
        if not path:
            return
        try:
            points = _layers.image_keypoints(self.viewer, img)
            if Path(path).suffix.lower() == ".json":
                save_keypoints_json(points, Path(path), meta={"image": img.name, "annotation_count": len(points)},
                                    include_provenance=True)
            else:
                # Keep stable IDs and model provenance on CSV round-trips too.
                frame = keypoints_to_dataframe(points, include_provenance=True)
                frame["annotation_id"] = [p.annotation_id for p in points]
                frame["meta"] = [json.dumps(p.meta) for p in points]
                frame.to_csv(path, index=False)
            self.say(f"Saved {len(points)} annotations to {path}. Unused predictions are not included.")
        except Exception as exc:
            self.say(f"Could not save annotations: {exc}", "error")

    def refresh(self, *_: Any, **__: Any) -> None:
        img = self.image(False)
        self.predict_btn.setEnabled(img is not None and not self._busy)
        self.images.setEnabled(not self._busy)
        self.scope.setEnabled(not self._busy)
        pred = self._prediction_layer(img) if img is not None else None
        self.use_btn.setEnabled(pred is not None and not pred.metadata["used"] and not self._busy)
        self.prediction_count.setText(
            f"{len(pred.data)} predicted spots · density estimate {pred.metadata['count']:.1f} phages\n"
            "Yellow circle = prediction area." if pred is not None else "No predictions yet.")
        count = len(_layers.image_keypoints(self.viewer, img)) if img is not None else 0
        self.annotation_count.setText(f"{count} annotations in this image")
        self.undo_btn.setEnabled(self.session.can_undo)
        self.redo_btn.setEnabled(self.session.can_redo)


class SimpleAnnotatorWidget(PointEditorWidget):
    """Four steps covering source, ROI, editing/batch inference and final graphs."""

    def __init__(self, napari_viewer):
        from qtpy.QtWidgets import QFormLayout, QToolBox, QWidget, QFileDialog, QLineEdit
        from .._qt_common import PlotCanvas, Table, check, dspin

        self._workflow_ready = False
        self._folders = {}
        self._folder = None
        self._restoring = False
        self._managed = {}
        self._memory_rois = {}
        super().__init__(napari_viewer)
        # Reuse the proven point editor, arranged as four short workflow steps.
        groups = [self.body.takeAt(0).widget() for _ in range(self.body.count())]
        groups[0].setTitle("Images and saved work")
        groups[1].setTitle("Predict current image")
        groups[2].setTitle("Correct annotations")
        self.steps = QToolBox()
        self.body.addWidget(self.steps)
        self.steps.addItem(groups[0], "1  Load image / folder")
        load = groups[0].layout()
        load.addRow(row(button("Add / open folder…", self.open_folder), button("Open saved session…", self.open_session)))
        self.folder_list = QComboBox()
        self.folder_list.currentIndexChanged.connect(self._choose_folder)
        load.addRow("Folder / dataset", self.folder_list)
        self.file_list = QComboBox()
        self.file_list.currentIndexChanged.connect(self._choose_file)
        load.addRow("Browse files", self.file_list)
        self.source_note = QLabel("Opening a folder restores its saved session and loads one image at a time.")
        self.source_note.setWordWrap(True)
        load.addRow(self.source_note)
        load.addRow(button("Choose results folder…", self.choose_results_folder))
        self.condition_enabled = check("Include this folder in concentration / control graph", False)
        load.addRow(self.condition_enabled)
        self.condition_fields = QWidget()
        cf = QFormLayout(self.condition_fields)
        self.antigen = QLineEdit()
        self.antigen_conc = dspin(0.1, 0, 1e6, 0.1, 4)
        self.antibody = QLineEdit()
        self.antibody_conc = dspin(21.5, 0, 1e9, 1, 4)
        self.dye = QLineEdit()
        self.injection = QLineEdit()
        self.injection.setPlaceholderText("YYYY-MM-DD HH:MM:SS, or leave blank")
        self.delay = dspin(60, 0, 1e6, 10, 1)
        cf.addRow("Antigen / nM (0 = control)", row(self.antigen, self.antigen_conc))
        cf.addRow("Phage antibody / pM", row(self.antibody, self.antibody_conc))
        cf.addRow("Dye / label", self.dye)
        cf.addRow("Injection time", self.injection)
        cf.addRow("Assumed first-movie delay (s)", self.delay)
        load.addRow(self.condition_fields)
        self.condition_fields.setVisible(False)
        self.condition_enabled.toggled.connect(self.condition_fields.setVisible)

        roi_page = QWidget()
        rf = QFormLayout(roi_page)
        self.steps.addItem(roi_page, "2  Draw and confirm ROI")
        roi_help = QLabel("Draw one ROI on the image, then confirm it for this image / folder.")
        roi_help.setWordWrap(True)
        rf.addRow(roi_help)
        self.roi_buttons = [button("Ellipse", lambda: self.draw_roi("add_ellipse")),
                            button("Rectangle", lambda: self.draw_roi("add_rectangle")),
                            button("Polygon", lambda: self.draw_roi("add_polygon"))]
        rf.addRow(row(*self.roi_buttons))
        rf.addRow(row(button("Default central circle", self.default_roi),
                      button("Move / resize ROI", self.edit_roi)))
        self.confirm_btn = button("Confirm ROI for image / folder", self.confirm_roi)
        rf.addRow(self.confirm_btn)
        self.pixel_size = dspin(0.069, 0.0001, 100, 0.001, 4)
        rf.addRow("Pixel size (µm / px)", self.pixel_size)
        self.roi_note = QLabel("ROI required before annotation or prediction.")
        self.roi_note.setWordWrap(True)
        rf.addRow(self.roi_note)
        note = QLabel("The same ROI coordinates are used for the folder. Different image sizes are flagged. "
                      "Only points inside the confirmed ROI contribute to the results.")
        note.setWordWrap(True)
        rf.addRow(note)

        edit_page = QWidget()
        from qtpy.QtWidgets import QVBoxLayout, QTabWidget
        el = QVBoxLayout(edit_page)
        el.setContentsMargins(0, 0, 0, 0)
        for g in groups[1:]:
            el.addWidget(g)
        self.steps.addItem(edit_page, "3  Annotate, predict and process folder")
        self.model_choice = QComboBox()
        self.model_choice.addItem("DINOv3 + MLP (default)", "dino_mlp")
        self.model_choice.addItem("U-Net density counter", "unet")
        groups[1].layout().insertRow(0, "Prediction model", self.model_choice)
        self.model_device = QComboBox()
        self.model_device.addItems(["cpu", "auto", "cuda"])
        groups[1].layout().insertRow(1, "Compute device", self.model_device)
        self.model_note = QLabel()
        self.model_note.setWordWrap(True)
        groups[1].layout().insertRow(2, self.model_note)
        self.model_choice.currentIndexChanged.connect(self._model_changed)
        self.model_device.currentIndexChanged.connect(self._model_changed)
        self.review_btn = button("Use my corrected annotations for this result", self.review_annotations)
        groups[-1].layout().addRow(self.review_btn)
        self.reuse = check("Reuse matching saved predictions", True)
        groups[-1].layout().addRow(self.reuse)
        self.batch_btn = button("Process full folder and save", self.process_folder)
        groups[-1].layout().addRow(self.batch_btn)

        results_page = QWidget()
        res = QFormLayout(results_page)
        self.steps.addItem(results_page, "4  Results, graphs and export")
        self.result_note = QLabel("Process images or confirm reviewed annotations to build the graph.")
        self.result_note.setWordWrap(True)
        res.addRow(self.result_note)
        res.addRow(row(button("Save session / results", self.save_session),
                       button("Export all results…", self.export_all)))
        res.addRow(row(button("Refresh graphs", self.update_results),
                       button("Open graph in window", self.open_graph)))
        self.log_x = check("Log X", False)
        self.log_y = check("Log Y", False)
        res.addRow("Graph axes", row(self.log_x, self.log_y))
        scale_note = QLabel("Log axes hide zero / negative values. CSV values and fits are unchanged.")
        scale_note.setWordWrap(True)
        res.addRow(scale_note)
        self.log_x.toggled.connect(self.update_results)
        self.log_y.toggled.connect(self.update_results)
        self.fraction = dspin(0.2, 0.001, 1, 0.05, 3)
        res.addRow("Effective concentration fraction", self.fraction)
        self.graph_tabs = QTabWidget()
        self.folder_plot = PlotCanvas(height=4)
        self.binding_plot = PlotCanvas(height=4)
        self.graph_tabs.addTab(self.folder_plot, "Folder counts / density")
        self.graph_tabs.addTab(self.binding_plot, "Concentrations / binding")
        self.fit_summary = QLabel("")
        self.fit_summary.setWordWrap(True)
        res.addRow(self.fit_summary)
        res.addRow(self.graph_tabs)
        self.result_table = Table(["File", "Count", "Density / µm²", "Count source", "Model", "Status"])
        self.result_table.doubleClicked.connect(self._show_result_file)
        res.addRow(self.result_table)
        self._result_paths = []
        self._workflow_ready = True
        self._model_changed()
        self.setMinimumWidth(460)
        self.refresh()
        self.say("1 Load an image or folder → 2 Confirm ROI → 3 Annotate / predict → 4 Graph and export.")

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        # QToolBox's collapsed pages otherwise make the dock appear narrower than its forms.
        self.setMinimumWidth(460)

    def _store_for(self, img):
        if img is None:
            return None
        path = (img.metadata or {}).get("phage_path")
        return next((s for s in self._folders.values() if path and str(Path(path).resolve()) in s.files), None)

    def _selected_model(self):
        from .._models import model_path
        kind = self.model_choice.currentData()
        # Keep the existing U-Net override available to embedders and tests.
        path = (default_unet_path() or model_path(kind)) if kind == "unet" else model_path(kind)
        return kind, path

    def _model_changed(self, *_):
        if not self._workflow_ready:
            return
        from .._models import MODEL_NAMES
        kind, path = self._selected_model()
        if self._folder is not None:
            self._folder.select_model(kind)
        self._predictor = None
        self.model_note.setText(f"{MODEL_NAMES[kind]}: {path.name if path else 'model file missing'}. "
                               "Predictions are estimates; accuracy on this acquisition is not independently validated.")
        self.model_note.setToolTip(str(path or "Install the bundled model files."))
        if not getattr(self, "_activating_folder", False):
            self.update_results()

    def _capture_condition(self):
        if self._folder is None:
            return
        self._folder.pixel_um = self.pixel_size.value()
        self._folder.phage_fraction = self.fraction.value()
        self._folder.model_kind = self.model_choice.currentData()
        self._folder.log_x, self._folder.log_y = self.log_x.isChecked(), self.log_y.isChecked()
        self._folder.condition = ({"antigen": self.antigen.text().strip(), "antigen_nM": self.antigen_conc.value(),
                                  "antibody": self.antibody.text().strip(), "antibody_nM": self.antibody_conc.value()/1000,
                                  "label": self.dye.text().strip(), "injection": self.injection.text().strip(),
                                  "first_delay_s": self.delay.value()}
                                 if self.condition_enabled.isChecked() else {})

    def _flush_current(self):
        if not self._workflow_ready or self._restoring:
            return
        self._capture_condition()
        img = self.image(False)
        store = self._store_for(img)
        if store is not None:
            from dataclasses import asdict
            r = store.record(img.metadata["phage_path"])
            points = [asdict(p) for p in _layers.image_keypoints(self.viewer, img)]
            if points != r["annotations"]:
                r["reviewed"] = False
                r["annotations"] = points

    def _annotations_changed(self, **payload):
        super()._annotations_changed(**payload)
        self._flush_current()

    def open_images(self):
        paths = ask_open(self, "Open image", "TIFF images (*.tif *.tiff)", multi=True)
        if paths:
            self.load_source(Path(paths[0]).parent, paths)

    def open_folder(self):
        from qtpy.QtWidgets import QFileDialog
        path = QFileDialog.getExistingDirectory(self, "Open a folder of TIFF images")
        if path:
            self.load_source(path)

    def load_source(self, folder, files=None, session_file=None):
        from .._simple_workflow import FolderSession
        from phage_annotator.analysis.binding_kinetics import Condition, list_movies

        if self._busy:
            return
        try:
            self._flush_current()
            files = list_movies(Condition(str(folder))) if files is None and session_file is None else files
            existing = self._folders.get(str(Path(folder).resolve())) if session_file is None else None
            store = existing or FolderSession(folder, files, session_file)
            if existing is not None and files is not None:
                store.files = [str(Path(p).resolve()) for p in files]
            if not store.files:
                self.say("No TIFF images found in that source.", "warning")
                return
            self._folders[str(store.folder)] = store
            self.folder_list.blockSignals(True)
            self.folder_list.clear()
            self.folder_list.addItems(list(self._folders))
            self.folder_list.setCurrentText(str(store.folder))
            self.folder_list.blockSignals(False)
            self._activate_folder(store)
            self.update_results()
            self.steps.setCurrentIndex(1)
        except Exception as exc:
            self.say(f"Could not load source: {exc}", "error")

    def _choose_folder(self, index):
        if index >= 0 and not self._busy:
            self._flush_current()
            self._activate_folder(list(self._folders.values())[index])

    def _activate_folder(self, store):
        from .kinetics import guess_condition

        self._activating_folder = True
        self._folder = store
        self.model_choice.blockSignals(True)
        self.model_choice.setCurrentIndex(max(0, self.model_choice.findData(store.model_kind)))
        self.model_choice.blockSignals(False)
        self.log_x.blockSignals(True); self.log_y.blockSignals(True)
        self.log_x.setChecked(store.log_x); self.log_y.setChecked(store.log_y)
        self.log_x.blockSignals(False); self.log_y.blockSignals(False)
        self._model_changed()
        self.pixel_size.setValue(store.pixel_um)
        if len(self._folders) == 1:
            self.fraction.setValue(store.phage_fraction)
        c = store.condition or guess_condition(str(store.folder))
        self.condition_enabled.setChecked(bool(store.condition))
        self.antigen.setText(c.get("antigen", ""))
        self.antigen_conc.setValue(c.get("antigen_nM", 0.1))
        self.antibody.setText(c.get("antibody", ""))
        self.antibody_conc.setValue(c.get("antibody_nM", 0)*1000)
        self.dye.setText(c.get("label", ""))
        self.injection.setText(c.get("injection", ""))
        self.delay.setValue(c.get("first_delay_s", 60))
        self.file_list.blockSignals(True)
        self.file_list.clear()
        self.file_list.addItems([Path(p).name for p in store.files])
        self.file_list.blockSignals(False)
        self.images.setVisible(False)
        label = self.images.parentWidget().layout().labelForField(self.images)
        if label is not None:
            label.setVisible(False)
        self.source_note.setText(f"{len(store.files)} images. Saved session: {store.session_file}")
        self._choose_file(0)
        self._activating_folder = False
        self.update_results()

    def _choose_file(self, index):
        if self._busy or self._folder is None or index < 0:
            return
        self._flush_current()
        path = self._folder.files[index]
        self._restoring = True
        try:
            # Only images opened by this workflow are unloaded. Their points are in the session.
            for old_path, img in list(self._managed.items()):
                if old_path == path and img in self.viewer.layers:
                    self.images.setCurrentIndex(self._images.index(img))
                    return
                for layer in list(self.viewer.layers):
                    if layer is img or (layer.metadata or {}).get(_layers.IMAGE_KEY) == img.name:
                        self.viewer.layers.remove(layer)
                self._managed.pop(old_path, None)
            self.session.clear_history()
            img = self.viewer.open(path, plugin="napari-phage-annotator")[0]
            self._managed[path] = img
            self.images.setCurrentIndex(self._images.index(img))
            r = self._folder.record(path)
            from dataclasses import asdict
            # Lab sidecars are annotations; they are restored without silently declaring them reviewed.
            if not r.get("sidecars_checked") and not r["annotations"]:
                candidates = [Path(path).with_suffix(".json"), Path(path).with_suffix(".csv"),
                              Path(path).with_name(Path(path).stem+"_annotations.csv")]
                for sidecar in candidates:
                    if sidecar.exists():
                        try:
                            r["annotations"] = [asdict(p) for p in read_annotation_path(
                                sidecar, img.name, None, "phage", img)]
                            break
                        except Exception as exc:
                            self.say(f"Could not read {sidecar.name}: {exc}", "warning")
                r["sidecars_checked"] = True
            if r["annotations"]:
                points = [Keypoint(**p) for p in r["annotations"]]
                for p in points:
                    p.image_name = img.name
                _layers.keypoints_to_layers(self.viewer, img, points)
            self._restore_roi(img)
            pred = r.get("prediction")
            if pred:
                self._display_saved_prediction(img, pred)
            else:
                self._load_previous_positions(img, path)
            self.viewer.layers.selection.active = img
            self._select_image()
            self.say(f"Loaded {Path(path).name}: {len(r['annotations'])} saved annotations"
                     + (" and a saved prediction." if pred else "."))
        except Exception as exc:
            self.say(f"Could not open this image: {exc}", "error")
            import logging
            logging.getLogger(__name__).exception("Failed to open image %s", path)
        finally:
            self._restoring = False
            self.refresh()

    def _display_saved_prediction(self, img, pred):
        from types import SimpleNamespace
        from .._simple_workflow import signature, roi_key
        v = np.asarray(pred["roi"]["vertices"])
        cy, cx = v.mean(axis=0)
        result = SimpleNamespace(points_xy=np.asarray(pred["xy"]).reshape(-1, 2), count=pred["count"],
                                 roi=(cx, cy, 1), info={"area_px": pred["area_px"],
                                                       "model_kind": pred.get("model_kind", "unet")})
        self._show_prediction(img, result, pred["scope"], pred["t"], pred["z"])
        self._prediction_layer(img).metadata["roi_key"] = roi_key(pred["roi"])
        self._prediction_layer(img).metadata["source_valid"] = (
            pred["source_signature"] == signature(img.metadata["phage_path"]))

    def _load_previous_positions(self, img, path):
        """Restore common exported prediction CSVs as unverified, reviewable positions."""
        import pandas as pd
        from types import SimpleNamespace
        candidates = [Path(path).parent/"phage_results"/"predictions"/(Path(path).stem+".csv"),
                      Path(path).parent/"predictions"/(Path(path).stem+".csv")]
        for candidate in candidates:
            if not candidate.exists():
                continue
            try:
                frame = pd.read_csv(candidate, comment="#")
                columns = {str(c).strip().lower(): c for c in frame.columns}
                x, y = columns.get("x", columns.get("x px")), columns.get("y", columns.get("y px"))
                if x is None or y is None:
                    raise ValueError("Prediction CSV needs x,y or x px,y px columns.")
                xy = frame[[x, y]].to_numpy(dtype=float)
                h, w = _layers.image_data(img).shape[-2:]
                if not np.isfinite(xy).all() or np.any(xy < 0) or np.any(xy >= [w, h]):
                    raise ValueError("Prediction coordinates must be finite and inside this image.")
                result = SimpleNamespace(points_xy=xy, count=float(len(xy)), roi=(w/2, h/2, min(h,w)/2))
                self._show_prediction(img, result, "all" if self._scope() == "all" else "current", 0, 0)
                self._prediction_layer(img).metadata["legacy"] = True
                self._prediction_layer(img).metadata["prediction_file"] = str(candidate)
                for p in self._prediction_layer(img).metadata["keypoints"]:
                    p.source = "previous_prediction"
                    p.meta = {"prediction_file": str(candidate), "original_roi_unknown": True}
                for layer in list(self.viewer.layers):
                    if layer.metadata.get(_layers.ROLE) == "prediction_area" and layer.metadata.get(_layers.IMAGE_KEY) == img.name:
                        self.viewer.layers.remove(layer)
                self.refresh()
            except Exception as exc:
                self.say(f"Could not restore predictions from {candidate.name}: {exc}", "warning")
            break

    def open_session(self):
        paths = ask_open(self, "Open saved session or exported project", "JSON (*.json)")
        if not paths:
            return
        try:
            path = Path(paths[0])
            js = json.loads(path.read_text(encoding="utf-8"))
            if "sessions" in js:
                for relative in js["sessions"]:
                    sf = path.parent/relative
                    data = json.loads(sf.read_text(encoding="utf-8"))
                    self.load_source(data["folder"], session_file=sf)
                self.fraction.setValue(js.get("phage_fraction", 0.2))
            else:
                self.load_source(js["folder"], session_file=path)
        except Exception as exc:
            self.say(f"Could not restore session: {exc}", "error")

    def choose_results_folder(self):
        if self._busy or self._folder is None:
            return
        from qtpy.QtWidgets import QFileDialog
        import hashlib
        directory = QFileDialog.getExistingDirectory(self, "Choose a working folder for results")
        if directory:
            tag = self._folder.folder.name + "_" + hashlib.sha256(str(self._folder.folder).encode()).hexdigest()[:8]
            self._folder.session_file = Path(directory)/tag/"session.json"
            self.source_note.setText(f"{len(self._folder.files)} images. Saved session: {self._folder.session_file}")
            self.say("Results location selected. Use Open saved session to restore this custom location later.")

    def _roi_layer(self, img, create=True):
        layer = next((l for l in self.viewer.layers if l.metadata.get(_layers.ROLE) == "simple_roi"
                      and l.metadata.get(_layers.IMAGE_KEY) == img.name), None)
        if layer is None and create:
            layer = self.viewer.add_shapes(ndim=2, name=f"{img.name} ROI", face_color="transparent",
                                          edge_color="#ffcc00", edge_width=2,
                                          scale=img.scale[-2:], translate=img.translate[-2:],
                                          metadata={_layers.ROLE: "simple_roi", _layers.IMAGE_KEY: img.name})
            layer.events.data.connect(lambda *_: self.refresh())
        return layer

    def _restore_roi(self, img):
        roi = self._folder.roi if self._folder is not None else self._memory_rois.get(img)
        if roi:
            layer = self._roi_layer(img)
            layer.data = []
            layer.add(np.asarray(roi["vertices"]), shape_type=roi["shape_type"])
            layer.mode = "pan_zoom"

    def default_roi(self):
        img = self.image()
        if img is None or self._busy:
            return
        h, w = _layers.image_data(img).shape[-2:]
        r = min(300, h/2, w/2)
        layer = self._roi_layer(img)
        layer.data = []
        layer.add(np.array([[h/2-r,w/2-r],[h/2-r,w/2+r],[h/2+r,w/2+r],[h/2+r,w/2-r]]), shape_type="ellipse")
        self.viewer.layers.selection.active = layer
        self.say("Central circle drawn. Confirm the ROI to use it for this image / folder.")

    def draw_roi(self, mode):
        img = self.image()
        if img is not None and not self._busy:
            layer = self._roi_layer(img)
            self.viewer.layers.selection.active = layer
            layer.mode = mode
            self.say("Draw the ROI on the image. For a polygon, double-click to finish; then Confirm ROI.")

    def edit_roi(self):
        img = self.image()
        if img is not None and not self._busy:
            layer = self._roi_layer(img)
            self.viewer.layers.selection.active = layer
            layer.mode = "select"

    def _drawn_roi(self, img):
        layer = self._roi_layer(img, False)
        if layer is None or not len(layer.data):
            return None
        return {"vertices": np.asarray(layer.data[-1])[:, -2:].tolist(), "shape_type": str(layer.shape_type[-1]),
                "image_shape": list(_layers.image_data(img).shape[-2:])}

    def _confirmed_roi(self, img):
        from .._simple_workflow import roi_key
        store = self._store_for(img)
        roi = store.roi if store is not None else self._memory_rois.get(img)
        drawn = self._drawn_roi(img)
        return roi if roi and drawn and roi_key(roi) == roi_key(drawn) else None

    def confirm_roi(self):
        from .._simple_workflow import roi_mask
        img = self.image()
        if img is None or self._busy:
            return
        try:
            roi = self._drawn_roi(img)
            if roi is None:
                raise ValueError("Draw an ROI or choose Default central circle first.")
            mask = roi_mask(roi, roi["image_shape"])
            store = self._store_for(img)
            if store is not None:
                store.roi = roi
                store.pixel_um = self.pixel_size.value()
            else:
                self._memory_rois[img] = roi
            self._roi_layer(img).mode = "pan_zoom"
            self.say(f"ROI confirmed: {mask.sum()} pixels; area {mask.sum()*self.pixel_size.value()**2:.3f} µm².")
            self.steps.setCurrentIndex(2)
            self.refresh()
        except Exception as exc:
            self.say(str(exc), "warning")

    def edit(self, mode):
        img = self.image()
        if img is not None and self._confirmed_roi(img) is None:
            self.say("Draw and confirm the ROI first (step 2).", "warning")
            return
        super().edit(mode)

    def use_predictions(self):
        img = self.image(False)
        if img is None or self._busy:
            return
        from .._simple_workflow import roi_key
        roi = self._confirmed_roi(img)
        pred = self._prediction_layer(img)
        if roi is not None and pred is not None and pred.metadata.get("legacy"):
            from .._simple_workflow import roi_mask, inside
            points = pred.metadata["keypoints"]
            keep = inside([[p.x, p.y] for p in points], roi_mask(roi, roi["image_shape"]))
            pred.metadata["keypoints"] = [p for p, ok in zip(points, keep) if ok]
            pred.metadata["roi_key"] = roi_key(roi)
            for p in pred.metadata["keypoints"]:
                p.source = "previous_prediction"
        if (roi is None or pred is None or pred.metadata.get("roi_key") != roi_key(roi)
                or not pred.metadata.get("source_valid", True)):
            self.say("The prediction must match the confirmed ROI. Run prediction again.", "warning")
            return
        if img.ndim == 2:
            existing = _layers.image_keypoints(self.viewer, img)
            pred.metadata["keypoints"] = [p for p in pred.metadata["keypoints"] if not any(
                (p.x-q.x)**2 + (p.y-q.y)**2 < 4 for q in existing)]
        super().use_predictions()

    def _show_prediction(self, img, result, scope, t, z):
        super()._show_prediction(img, result, scope, t, z)
        from .._simple_workflow import roi_key
        roi = self._confirmed_roi(img)
        if roi:
            self._prediction_layer(img).metadata["roi_key"] = roi_key(roi)
            for layer in list(self.viewer.layers):
                if layer.metadata.get(_layers.ROLE) == "prediction_area" and layer.metadata.get(_layers.IMAGE_KEY) == img.name:
                    self.viewer.layers.remove(layer)
            self.say(f"{len(result.points_xy)} predicted spots; model count {result.count:.2f} inside your ROI.")

    def predict(self):
        from .._simple_workflow import model_digest, predict_roi
        img = self.image()
        roi = self._confirmed_roi(img) if img is not None else None
        if img is None or self._busy:
            return
        if roi is None:
            self.say("Confirm the ROI before prediction.", "warning")
            return
        kind, path = self._selected_model()
        if path is None or img.rgb or img.ndim > 4:
            self.say("Prediction needs the selected model file and a grayscale image / time movie.", "warning")
            return
        scope, (t, z) = self._scope(), _layers.current_tz(self.viewer, img)
        stack = _layers.stack_along(img, "t", self.viewer) if scope == "all" else _layers.current_plane(self.viewer, img)
        store = self._store_for(img)
        source = img.metadata.get("phage_path")
        device = self.model_device.currentText()
        self._set_busy(True)

        def job(progress, cancelled):
            from .._models import load_predictor
            digest = model_digest(path)
            if self._predictor is None or self._model_path != str(path) or getattr(self, "_model_digest", None) != digest:
                self._predictor = load_predictor(kind, path, device)
                self._model_path = str(path)
                self._model_digest = digest
            result = predict_roi(self._predictor, stack, roi,
                                 progress=lambda n, total: progress(int(100*n/max(total,1)), "Predicting inside ROI…"),
                                 cancelled=cancelled)
            return result, digest

        def done(payload):
            if self._worker.cancel_flag["cancel"] or img not in self.viewer.layers:
                return
            result, digest = payload
            if store is not None:
                store.put_prediction(source, result, digest, "all" if img.ndim == 2 else scope, t, z)
            self._show_prediction(img, result, scope, t, z)
            self.update_results()

        try:
            self._worker = self.run_worker(job, done, progress=self.progress, label="Predicting inside ROI…")
            self._worker.finished.connect(lambda: self._set_busy(False))
        except Exception as exc:
            self._set_busy(False)
            self.say(str(exc), "error")

    def review_annotations(self):
        from dataclasses import asdict
        img = self.image()
        store = self._store_for(img)
        if store is None or self._confirmed_roi(img) is None:
            self.say("Load a file and confirm its ROI before using annotations as a result.", "warning")
            return
        try:
            self._flush_current()
            points = _layers.image_keypoints(self.viewer, img)
            if img.ndim == 2:
                for p in points:
                    p.t = p.z = -1
            store.review(img.metadata["phage_path"], [asdict(p) for p in points])
            self.update_results()
            self.say("This image now uses your reviewed ROI annotation count in the results.")
        except Exception as exc:
            self.say(str(exc), "warning")

    def process_folder(self):
        from .._simple_workflow import model_digest
        if self._busy or self._folder is None:
            return
        img = self.image(False)
        if img is None or self._confirmed_roi(img) is None:
            self.say("Confirm the ROI for this folder first.", "warning")
            return
        self._flush_current()
        rows = self._folder.rows()
        if rows and all(r["method"] == "reviewed annotations" for r in rows):
            from .._simple_workflow import save_folder_outputs
            try:
                save_folder_outputs(self._folder)
                self.update_results()
                self.steps.setCurrentIndex(3)
                self.say("All images use reviewed annotations. Results and folder graph saved.")
            except Exception as exc:
                self.say(f"Could not save reviewed results: {exc}", "error")
            return
        kind, path = self._selected_model()
        if path is None:
            self.say("Selected model file not found.", "error")
            return
        self._flush_current()
        store, reuse = self._folder, self.reuse.isChecked()
        device = self.model_device.currentText()
        self._set_busy(True)

        def job(progress, cancelled):
            from .._models import load_predictor
            pred = load_predictor(kind, path, device)
            return store.process(pred, model_digest(path), progress, cancelled, reuse)

        def done(rows):
            from .._simple_workflow import save_folder_outputs
            try:
                save_folder_outputs(store)
            except Exception as exc:
                self.say(f"Counts completed but summary export failed: {exc}", "error")
                return
            failed = sum(bool(r["error"]) for r in rows)
            complete = sum(r["count"] != "" for r in rows)
            self.update_results()
            self.steps.setCurrentIndex(3)
            self.say(f"{complete}/{len(rows)} results saved; {failed} errors. "
                     "Review the table and graphs, then Export all results.")

        try:
            self._worker = self.run_worker(job, done, progress=self.progress, label="Processing full folder…")
            self._worker.finished.connect(lambda: self._batch_finished(store))
        except Exception as exc:
            self._set_busy(False)
            self.say(str(exc), "error")

    def _batch_finished(self, store):
        self._set_busy(False)
        img = self.image(False)
        if self._store_for(img) is store:
            pred = store.record(img.metadata["phage_path"]).get("prediction")
            if pred:
                self._display_saved_prediction(img, pred)
                self.refresh()

    def save_session(self):
        if self._busy:
            return
        try:
            self._flush_current()
            from .._simple_workflow import save_folder_outputs
            for store in self._folders.values():
                store.phage_fraction = self.fraction.value()
                save_folder_outputs(store)
            self.update_results()
            self.say("Saved sessions, predictions, ROI and editable annotations in each folder's phage_results directory.")
        except Exception as exc:
            self.say(f"Could not save: {exc}", "error")

    def update_results(self):
        from .._simple_workflow import plot_folders, binding_report
        from phage_annotator.analysis import binding_kinetics as BK
        if not self._workflow_ready:
            return
        try:
            if not self._busy:
                self._flush_current()
            stores = list(self._folders.values())
            rows = [r for s in stores for r in s.rows()]
            ready = sum(r["count"] != "" for r in rows)
            self._result_paths = [r["path"] for r in rows]
            self.result_table.set_rows([[r["file"], r["count"], r["density_um2"], r["method"],
                                         r["model"], r["error"] or ("estimate; unvalidated" if r["count"] != "" else "not processed for selected model / ROI")]
                                        for r in rows], self._result_paths)
            plot_folders(stores, self.folder_plot.figure, self.log_x.isChecked(), self.log_y.isChecked())
            self.folder_plot.draw()
            try:
                self._binding = binding_report(stores, self.fraction.value())
                BK.plot_report(self._binding, self.binding_plot.figure,
                               log_x=self.log_x.isChecked(), log_y=self.log_y.isChecked())
                self.fit_summary.setText("\n".join(
                    (f"{name}: kon={fit['kon']:.3g} M⁻¹s⁻¹; koff={fit['koff']:.3g} s⁻¹; "
                     f"KD={BK._fmt_molar(fit['KD'])}; χ²/dof={fit['chi2_red']:.3g}. "
                     + ("Parameter at fit bound." if fit.get("at_bound") else ""))
                    if fit.get("ok") else f"{name}: {fit.get('message', 'fit unavailable')}"
                    for name, fit in self._binding.systems.items()))
                self.result_note.setText(f"{ready}/{len(rows)} results ready. Both graph types are available. "
                                        "Binding uses the injection time or the displayed assumed delay.")
            except ValueError as exc:
                self._binding = None
                self.fit_summary.setText("")
                self.binding_plot.figure.clear()
                ax = self.binding_plot.figure.add_subplot(111)
                ax.text(0.5, 0.5, str(exc), ha="center", va="center", wrap=True, transform=ax.transAxes)
                ax.set_axis_off()
                self.result_note.setText(f"{ready}/{len(rows)} results ready. Folder graph shows completed results. Binding: {exc}")
            self.binding_plot.draw()
        except Exception as exc:
            self.say(f"Could not build results: {exc}", "error")

    def open_graph(self):
        self.update_results()
        import matplotlib.pyplot as plt
        from .._simple_workflow import plot_folders
        from phage_annotator.analysis import binding_kinetics as BK
        fig = plt.figure(figsize=(12, 5))
        if self.graph_tabs.currentIndex() == 1:
            if self._binding is None:
                plt.close(fig)
                self.say("Add the concentration series and matched controls first.", "warning")
                return
            BK.plot_report(self._binding, fig, log_x=self.log_x.isChecked(), log_y=self.log_y.isChecked())
        else:
            plot_folders(list(self._folders.values()), fig, self.log_x.isChecked(), self.log_y.isChecked())
        fig.canvas.manager.set_window_title("Simple mode — final graph")
        fig.show()

    def export_all(self):
        from qtpy.QtWidgets import QFileDialog
        from .._simple_workflow import export_results
        if self._busy:
            return
        destination = QFileDialog.getExistingDirectory(self, "Export results, annotations and final graphs")
        if not destination:
            return
        try:
            self._flush_current()
            message = export_results(list(self._folders.values()), destination, self.fraction.value(),
                                     self.log_x.isChecked(), self.log_y.isChecked())
            self.say(f"Exported CSV tables, sessions, predictions, annotations and PNG/SVG folder graphs. {message}")
        except Exception as exc:
            self.say(f"Could not export: {exc}", "error")

    def _show_result_file(self, *_):
        paths = self.result_table.selected_keys()
        if not paths:
            return
        path = paths[0]
        for i, store in enumerate(self._folders.values()):
            if path in store.files:
                self.folder_list.setCurrentIndex(i)
                self.file_list.setCurrentIndex(store.files.index(path))
                self.steps.setCurrentIndex(2)
                break

    def refresh(self, *args, **kwargs):
        super().refresh(*args, **kwargs)
        if not self._workflow_ready:
            return
        from .._simple_workflow import roi_key
        img = self.image(False)
        roi = self._confirmed_roi(img) if img is not None else None
        self.predict_btn.setEnabled(img is not None and roi is not None and not self._busy)
        self.batch_btn.setEnabled(self._folder is not None and roi is not None and not self._busy)
        self.review_btn.setEnabled(self._folder is not None and roi is not None and not self._busy)
        for w in [self.file_list, self.folder_list, self.confirm_btn, self.pixel_size,
                  self.model_choice, self.model_device, *self.roi_buttons]:
            w.setEnabled(not self._busy)
        if img is not None:
            pred = self._prediction_layer(img)
            if pred is not None:
                matching = (roi is not None and pred.metadata.get("roi_key") == roi_key(roi)
                            and pred.metadata.get("source_valid", True)
                            and pred.metadata.get("model_kind", "unet") == self.model_choice.currentData())
                if pred.metadata.get("legacy"):
                    matching = roi is not None
                self.use_btn.setEnabled(matching and not pred.metadata["used"] and not self._busy)
                if pred.metadata.get("legacy"):
                    self.prediction_count.setText(f"{len(pred.data)} previous positions loaded (original ROI/model count unknown). "
                                                  "Confirm ROI, use positions and review, or rerun prediction.")
                else:
                    self.prediction_count.setText(f"{pred.metadata.get('model_kind', 'unet')}: {len(pred.data)} positions; model estimate {pred.metadata['count']:.2f}. "
                                                  + ("Confirmed ROI." if matching else "Saved / changed ROI or image: rerun before use."))
        self.roi_note.setText("ROI confirmed for this image / folder." if roi else "Draw or adjust the ROI, then Confirm ROI.")
        if self._folder is not None:
            self.batch_btn.setText(f"Process all {len(self._folder.files)} loaded files and save")

    def _set_busy(self, busy):
        if busy:
            self._read_only = [(layer, layer.editable) for layer in self.viewer.layers
                               if layer.metadata.get(_layers.ROLE) in ("annotations", "simple_roi")]
            for layer, _ in self._read_only:
                layer.editable = False
        else:
            for layer, editable in getattr(self, "_read_only", []):
                if layer in self.viewer.layers:
                    layer.editable = editable
            self._read_only = []
        super()._set_busy(busy)
