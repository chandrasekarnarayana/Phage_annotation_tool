"""Annotate panel: labels, scope, annotation table, metadata editing, snapping, navigation."""

from __future__ import annotations

import json
from typing import Any, List, Optional, Tuple

import numpy as np
from qtpy.QtWidgets import QInputDialog, QLineEdit

from phage_annotator.annotation.label_taxonomy import LabelDefinition, LabelTaxonomy

from .. import _layers
from .._qt_common import (
    PhageWidget,
    Table,
    ask_open,
    ask_save,
    button,
    center_on,
    check,
    combo,
    dspin,
    row,
    spin,
)

REVIEW_STATES = ["new", "in_review", "approved", "needs_changes"]
STATUSES = ["active", "accepted", "suggested", "conflict", "rejected"]


class AnnotateWidget(PhageWidget):
    """Keypoint annotation: the napari counterpart of the app's Annotate menu and annotation table."""

    title = "Annotate"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        s = self.session

        # --- Labels & scope -------------------------------------------------
        f = self.group("Label & scope")
        self.label_combo = combo(s.taxonomy.get_label_names(), s.current_label, editable=True)
        self.label_combo.currentTextChanged.connect(self._on_label_changed)
        f.addRow("Current label", row(self.label_combo, button("+", self._add_label, "Add a label to the taxonomy")))
        f.addRow(row(
            button("Load taxonomy…", self._load_taxonomy),
            button("Save taxonomy…", self._save_taxonomy),
        ))
        self.scope_combo = combo(["current slice (T/Z)", "all frames"])
        self.scope_combo.setToolTip(
            "current slice: the point belongs to the visible T/Z plane.\n"
            "all frames: the point is shown on every frame (Keypoint t=z=-1)."
        )
        f.addRow("Scope", self.scope_combo)
        f.addRow(button("Start annotating (add mode)", self._start_annotating,
                        "Select the annotation layer for this image and switch to point-add mode"))
        self.user_edit = QLineEdit(s.current_user)
        self.user_edit.editingFinished.connect(self._on_user_changed)
        f.addRow("Annotator", self.user_edit)

        # --- Table ----------------------------------------------------------
        f = self.group("Annotations (current image)")
        self.table = Table(["id", "label", "t", "z", "y", "x", "source", "status", "review", "conf", "notes"])
        self.table.itemSelectionChanged.connect(self._on_table_selection)
        self.table.doubleClicked.connect(lambda *_: self._jump_to_selected())
        f.addRow(self.table)
        self.count_label = self.status
        f.addRow(row(
            button("Refresh", self.refresh),
            button("Jump to", self._jump_to_selected),
            button("Delete selected", self._delete_selected),
        ))

        # --- Metadata editor ------------------------------------------------
        f = self.group("Edit selected (bulk metadata)")
        self.ed_label = combo([""] + s.taxonomy.get_label_names(), "", editable=True)
        self.ed_status = combo([""] + STATUSES, "")
        self.ed_review = combo([""] + REVIEW_STATES, "")
        self.ed_conf = dspin(-1.0, -1.0, 1.0, 0.05, 2, "-1 leaves confidence unchanged")
        self.ed_uncertain = combo(["", "true", "false"], "")
        self.ed_notes = QLineEdit()
        self.ed_notes.setPlaceholderText("(unchanged)")
        f.addRow("Label", self.ed_label)
        f.addRow("Status", self.ed_status)
        f.addRow("Review state", self.ed_review)
        f.addRow("Confidence", self.ed_conf)
        f.addRow("Uncertain", self.ed_uncertain)
        f.addRow("Notes", self.ed_notes)
        f.addRow(button("Apply to selected points", self._apply_metadata,
                        "Applies non-empty fields to points selected in the canvas or table"))

        # --- Refinement -----------------------------------------------------
        f = self.group("Refine")
        self.snap_radius = spin(3, 1, 25, tip="Search radius (px) for the local maximum")
        self.snap_fit = check("Sub-pixel Gaussian fit", True)
        f.addRow("Snap radius", self.snap_radius)
        f.addRow(self.snap_fit)
        f.addRow(button("Snap selected to local maximum", self.snap_selected))

        # --- Navigation & undo ---------------------------------------------
        f = self.group("Navigate")
        self.jump_t = spin(0, 0, 100000)
        self.jump_z = spin(0, 0, 100000)
        f.addRow("Frame (T)", row(self.jump_t, button("Go", lambda: self._jump_axis("t"))))
        f.addRow("Slice (Z)", row(self.jump_z, button("Go", lambda: self._jump_axis("z"))))
        self.undo_btn = button("Undo (plugin)", self.undo, "Undo the last plugin command (Ctrl+Z)")
        self.redo_btn = button("Redo (plugin)", self.redo, "Redo (Ctrl+Shift+Z)")
        f.addRow(row(self.undo_btn, self.redo_btn))

        s.subscribe("annotations", lambda **_: self.refresh())
        s.subscribe("undo", lambda **_: self._sync_undo())
        self.viewer.layers.selection.events.active.connect(lambda *_: self.refresh())
        self.viewer.layers.events.inserted.connect(lambda *_: self.refresh())
        self.viewer.layers.events.removed.connect(lambda *_: self.refresh())
        self._rows: List[Tuple[str, int]] = []
        self.refresh()
        self._sync_undo()

    # ----------------------------------------------------------------- labels
    def _on_label_changed(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        self.session.current_label = text
        img = self.image(required=False)
        if img is None:
            return
        for layer in _layers.annotation_layers(self.viewer, img):
            defaults = dict(layer.feature_defaults.iloc[0]) if hasattr(layer.feature_defaults, "iloc") else {}
            defaults["label"] = text
            layer.feature_defaults = defaults
            definition = self.session.taxonomy.get_label(text)
            if definition is not None:
                layer.current_face_color = definition.color

    def _add_label(self) -> None:
        name, ok = QInputDialog.getText(self, "Add label", "Label name:")
        name = (name or "").strip()
        if not ok or not name:
            return
        palette = ["#3498DB", "#9B59B6", "#1ABC9C", "#F39C12", "#E74C3C", "#95A5A6"]
        color = palette[len(self.session.taxonomy.labels) % len(palette)]
        if self.session.taxonomy.get_label(name) is None:
            self.session.taxonomy.add_label(LabelDefinition(name=name, display_name=name, color=color))
        self._reload_label_combos(name)

    def _reload_label_combos(self, current: Optional[str] = None) -> None:
        names = self.session.taxonomy.get_label_names()
        for c, extra in ((self.label_combo, []), (self.ed_label, [""])):
            c.blockSignals(True)
            c.clear()
            c.addItems(extra + names)
            c.blockSignals(False)
        if current:
            self.label_combo.setCurrentText(current)
            self._on_label_changed(current)

    def _load_taxonomy(self) -> None:
        paths = ask_open(self, "Load label taxonomy", "JSON (*.json)")
        if not paths:
            return
        with open(paths[0], "r", encoding="utf-8") as fh:
            self.session.taxonomy = LabelTaxonomy.from_dict(json.load(fh))
        self._reload_label_combos(self.session.taxonomy.get_label_names()[0] if self.session.taxonomy.labels else None)
        self.say(f"Loaded {len(self.session.taxonomy.labels)} labels.")

    def _save_taxonomy(self) -> None:
        path = ask_save(self, "Save label taxonomy", "JSON (*.json)", "labels.json")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.session.taxonomy.to_dict(), fh, indent=2)
            self.say(f"Saved taxonomy to {path}")

    def _on_user_changed(self) -> None:
        self.session.current_user = self.user_edit.text().strip() or "annotator"
        self.session.emit("user")

    # ----------------------------------------------------------- annotating
    def _scope(self) -> str:
        return "all" if self.scope_combo.currentIndex() == 1 else "current"

    def _start_annotating(self) -> None:
        img = self.image()
        if img is None:
            return
        layer = _layers.get_annotation_layer(self.viewer, img, self._scope())
        self._on_label_changed(self.label_combo.currentText())
        self.viewer.layers.selection.active = layer
        layer.mode = "add"
        self.say(f"Click on the image to add '{self.session.current_label}' points to “{layer.name}”.")

    # ----------------------------------------------------------------- table
    def refresh(self) -> None:
        """Rebuild the annotation table for the current image."""
        img = self.image(required=False)
        rows, keys = [], []
        self._rows = []
        if img is not None:
            t_axis, z_axis = _layers.leading_axes(img)
            for layer in _layers.annotation_layers(self.viewer, img):
                data = np.asarray(layer.data).reshape(-1, layer.ndim)
                feats = layer.features
                for i in range(len(data)):
                    f = feats.iloc[i]
                    if layer.ndim == 2:
                        t, z = "all", "all"
                    else:
                        t = int(round(data[i, t_axis])) if t_axis is not None else 0
                        z = int(round(data[i, z_axis])) if z_axis is not None else 0
                    conf = f.get("confidence", np.nan)
                    rows.append([
                        str(f.get("annotation_id", ""))[:8], f.get("label", ""), t, z,
                        float(data[i, -2]), float(data[i, -1]), f.get("source", ""),
                        f.get("status", ""), f.get("review_state", ""),
                        "" if conf is None or (isinstance(conf, float) and np.isnan(conf)) else float(conf),
                        f.get("notes", ""),
                    ])
                    keys.append((layer.name, i))
        self.table.set_rows(rows, keys)
        self.status.setText(f"{len(rows)} annotation(s)" + (f" on “{img.name}”" if img is not None else ""))

    def _on_table_selection(self) -> None:
        by_layer: dict = {}
        for key in self.table.selected_keys():
            if key is None:
                continue
            name, i = key
            by_layer.setdefault(name, set()).add(int(i))
        for name, idx in by_layer.items():
            if name in self.viewer.layers:
                self.viewer.layers[name].selected_data = idx

    def _jump_to_selected(self) -> None:
        keys = [k for k in self.table.selected_keys() if k]
        if not keys:
            return
        name, i = keys[0]
        if name not in self.viewer.layers:
            return
        layer = self.viewer.layers[name]
        img = self.image()
        p = np.asarray(layer.data)[i]
        if layer.ndim == 2:
            center_on(self.viewer, img, None, None, p[-2], p[-1])
        else:
            t_axis, z_axis = _layers.leading_axes(img)
            center_on(self.viewer, img,
                      int(p[t_axis]) if t_axis is not None else None,
                      int(p[z_axis]) if z_axis is not None else None, p[-2], p[-1])

    def _selected(self) -> List[Tuple[Any, List[int]]]:
        """(layer, rows) for points selected in the canvas (falls back to table selection)."""
        img = self.image(required=False)
        out = []
        if img is None:
            return out
        for layer in _layers.annotation_layers(self.viewer, img):
            sel = sorted(layer.selected_data)
            if sel:
                out.append((layer, sel))
        return out

    def _delete_selected(self) -> None:
        sel = self._selected()
        if not sel:
            self.say("Select points in the canvas or table first.")
            return
        self.session.push_undo("delete annotations", [layer for layer, _ in sel])
        n = 0
        for layer, rows in sel:
            _layers.remove_rows(layer, rows)
            _layers.refresh_annotation_colors(layer, self.session.taxonomy)
            n += len(rows)
        self.session.audit("annotation_deleted", count=n)
        self.session.emit("annotations")
        self.say(f"Deleted {n} annotation(s).")

    # --------------------------------------------------------------- metadata
    def _apply_metadata(self) -> None:
        sel = self._selected()
        if not sel:
            self.say("Select points in the canvas or table first.")
            return
        updates = {}
        if self.ed_label.currentText().strip():
            updates["label"] = self.ed_label.currentText().strip()
        if self.ed_status.currentText():
            updates["status"] = self.ed_status.currentText()
        if self.ed_review.currentText():
            updates["review_state"] = self.ed_review.currentText()
        if self.ed_conf.value() >= 0:
            updates["confidence"] = float(self.ed_conf.value())
        if self.ed_uncertain.currentText():
            updates["uncertain"] = self.ed_uncertain.currentText() == "true"
        if self.ed_notes.text():
            updates["notes"] = self.ed_notes.text()
        if not updates:
            self.say("Nothing to apply: all fields are empty/unchanged.")
            return
        self.session.push_undo("edit metadata", [layer for layer, _ in sel])
        n = 0
        for layer, rows in sel:
            feats = layer.features.copy()
            for col, val in updates.items():
                for r in rows:
                    feats.at[r, col] = val
            if "review_state" in updates:
                for r in rows:
                    feats.at[r, "reviewer"] = self.session.current_user
            with _layers.quiet():
                layer.features = feats
            _layers.refresh_annotation_colors(layer, self.session.taxonomy)
            n += len(rows)
        self.session.audit("annotation_updated", count=n, fields=sorted(updates))
        self.session.emit("annotations")
        self.say(f"Updated {n} annotation(s): {', '.join(sorted(updates))}.")

    # ------------------------------------------------------------------- snap
    def snap_selected(self) -> None:
        """Move selected points to the brightest pixel (optionally Gaussian-refined) nearby."""
        from phage_annotator.algorithms.peak_detection import fit_gaussian_2d

        img = self.image()
        sel = self._selected()
        if img is None or not sel:
            self.say("Select points to snap.")
            return
        r = int(self.snap_radius.value())
        self.session.push_undo("snap to local maximum", [layer for layer, _ in sel])
        moved = 0
        for layer, rows in sel:
            data = np.asarray(layer.data, dtype=float).copy()
            for i in rows:
                p = data[i]
                if layer.ndim == 2:
                    frame = _layers.current_plane(self.viewer, img)
                else:
                    frame = _layers.plane(img, [int(round(v)) for v in p[:-2]])
                y, x = int(round(p[-2])), int(round(p[-1]))
                y0, y1 = max(0, y - r), min(frame.shape[0], y + r + 1)
                x0, x1 = max(0, x - r), min(frame.shape[1], x + r + 1)
                patch = frame[y0:y1, x0:x1]
                if patch.size == 0:
                    continue
                py, px = np.unravel_index(int(np.argmax(patch)), patch.shape)
                ny, nx = float(y0 + py), float(x0 + px)
                if self.snap_fit.isChecked() and min(patch.shape) >= 3:
                    try:
                        _amp, fx, fy, _sig, _off, _cov = fit_gaussian_2d(patch)
                        if 0 <= fx < patch.shape[1] and 0 <= fy < patch.shape[0]:
                            ny, nx = float(y0 + fy), float(x0 + fx)
                    except Exception:
                        pass
                data[i, -2], data[i, -1] = ny, nx
                moved += 1
            with _layers.quiet():
                layer.data = data
        self.session.audit("annotation_updated", count=moved, action="snap_to_local_max")
        self.session.emit("annotations")
        self.say(f"Snapped {moved} point(s) to the local maximum.")

    # -------------------------------------------------------------- navigation
    def _jump_axis(self, which: str) -> None:
        img = self.image()
        if img is None:
            return
        t, z = _layers.current_tz(self.viewer, img)
        value = int(self.jump_t.value() if which == "t" else self.jump_z.value())
        size = _layers.axis_size(img, which)
        if value >= size:
            self.say(f"{which.upper()} must be < {size}.", "warning")
            return
        if which == "t":
            t = value
        else:
            z = value
        y, x = self.viewer.camera.center[-2:]
        idx =_layers.index_for_tz(img, t, z, _layers.current_index(self.viewer, img))
        world = img.data_to_world(np.asarray(list(idx) + [0.0, 0.0], dtype=float))
        offset = self.viewer.dims.ndim - len(world)
        for ax in range(len(idx)):
            self.viewer.dims.set_point(offset + ax, float(world[ax]))
        self.viewer.camera.center = (y, x)

    # ------------------------------------------------------------------- undo
    def undo(self) -> None:
        """Undo the last plugin command."""
        desc = self.session.undo()
        self.say(f"Undid: {desc}" if desc else "Nothing to undo.")

    def redo(self) -> None:
        """Redo the last undone plugin command."""
        desc = self.session.redo()
        self.say(f"Redid: {desc}" if desc else "Nothing to redo.")

    def _sync_undo(self) -> None:
        self.undo_btn.setEnabled(self.session.can_undo)
        self.redo_btn.setEnabled(self.session.can_redo)
