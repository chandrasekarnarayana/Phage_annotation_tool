"""Review panel: reviewer identity, review states, assignment, queue filters, analytics."""

from __future__ import annotations

import json
from typing import Any, List, Tuple

import numpy as np
from qtpy.QtWidgets import QInputDialog, QLineEdit, QPlainTextEdit

from phage_annotator.analysis.reviewer_analytics import build_reviewer_dashboard_text, compute_reviewer_metrics

from .. import _layers
from .._qt_common import PhageWidget, Table, ask_save, button, center_on, combo, row

QUEUE_FILTERS = ["All", "My Queue", "Needs Review", "Blocked By QC"]


class ReviewWidget(PhageWidget):
    """Multi-reviewer workflow: the app's Review menu."""

    title = "Review"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Reviewer")
        self.user = QLineEdit(self.session.current_user)
        self.user.editingFinished.connect(self._set_user)
        f.addRow("Current user", self.user)

        f = self.group("Selected annotations")
        f.addRow(row(
            button("Mark: In Review", lambda: self.mark("in_review")),
            button("Mark: Approved", lambda: self.mark("approved")),
        ))
        f.addRow(row(
            button("Mark: Needs Changes", lambda: self.mark("needs_changes")),
            button("Assign selected…", self.assign),
        ))

        f = self.group("Review queue")
        self.filter = combo(QUEUE_FILTERS)
        self.filter.currentTextChanged.connect(lambda *_: self.refresh())
        f.addRow("Filter", self.filter)
        self.table = Table(["id", "label", "t", "z", "y", "x", "review", "assignee", "reviewer"])
        self.table.cellDoubleClicked.connect(lambda r, _c: self._jump(self.table.key_at(r)))
        self.table.itemSelectionChanged.connect(self._select_from_table)
        f.addRow(self.table)
        f.addRow(row(button("Refresh", self.refresh), button("Jump to", self._jump_selected)))

        f = self.group("Reviewer analytics")
        self.analytics = QPlainTextEdit()
        self.analytics.setReadOnly(True)
        self.analytics.setMinimumHeight(140)
        f.addRow(self.analytics)
        self.metrics = Table(["user", "edits", "reviews", "accepted", "rejected", "velocity/h"])
        f.addRow(self.metrics)
        f.addRow(row(button("Update analytics", self.update_analytics), button("Export audit log…", self.export_audit)))

        self.session.subscribe("annotations", lambda **_: self.refresh())
        self.session.subscribe("qc", lambda **_: self.refresh())
        self.session.subscribe("user", lambda **_: self.user.setText(self.session.current_user))
        self.viewer.layers.selection.events.active.connect(lambda *_: self.refresh())
        self.refresh()
        self.update_analytics()

    def _set_user(self) -> None:
        self.session.current_user = self.user.text().strip() or "annotator"
        self.session.emit("user")
        self.refresh()

    def _selected(self) -> List[Tuple[Any, List[int]]]:
        img = self.image(required=False)
        if img is None:
            return []
        return [(lyr, sorted(lyr.selected_data)) for lyr in _layers.annotation_layers(self.viewer, img) if lyr.selected_data]

    def _update(self, column: str, value: str, audit: str) -> int:
        sel = self._selected()
        if not sel:
            self.say("Select annotations in the canvas or queue table first.")
            return 0
        self.session.push_undo(f"set {column}", [lyr for lyr, _ in sel])
        n = 0
        for layer, rows in sel:
            feats = layer.features.copy()
            for r in rows:
                feats.at[r, column] = value
                if column == "review_state":
                    feats.at[r, "reviewer"] = self.session.current_user
            with _layers.quiet():
                layer.features = feats
            _layers.refresh_annotation_colors(layer, self.session.taxonomy)
            n += len(rows)
        self.session.audit(audit, count=n, value=value)
        self.session.emit("annotations")
        return n

    def mark(self, state: str) -> None:
        """Set the review state of selected annotations."""
        n = self._update("review_state", state, "review_state_updated")
        if n:
            self.say(f"Marked {n} annotation(s) as {state}.")

    def assign(self) -> None:
        """Assign selected annotations to a reviewer."""
        name, ok = QInputDialog.getText(self, "Assign selected", "Assignee:", text=self.session.current_user)
        if ok and name.strip():
            n = self._update("assignee", name.strip(), "annotations_assigned")
            if n:
                self.say(f"Assigned {n} annotation(s) to {name.strip()}.")

    def refresh(self) -> None:
        """Rebuild the filtered review queue."""
        img = self.image(required=False)
        mode = self.filter.currentText()
        rows, keys = [], []
        if img is not None:
            t_axis, z_axis = _layers.leading_axes(img)
            for layer in _layers.annotation_layers(self.viewer, img):
                data = np.asarray(layer.data).reshape(-1, layer.ndim)
                feats = layer.features
                for i in range(len(data)):
                    f = feats.iloc[i]
                    state = str(f.get("review_state", "new"))
                    aid = str(f.get("annotation_id", ""))
                    if mode == "My Queue" and str(f.get("assignee", "")) != self.session.current_user:
                        continue
                    if mode == "Needs Review" and state == "approved":
                        continue
                    if mode == "Blocked By QC" and aid not in self.session.qc_blocked_ids:
                        continue
                    t = "all" if layer.ndim == 2 or t_axis is None else int(round(data[i, t_axis]))
                    z = "all" if layer.ndim == 2 or z_axis is None else int(round(data[i, z_axis]))
                    rows.append([aid[:8], f.get("label", ""), t, z, float(data[i, -2]), float(data[i, -1]),
                                 state, f.get("assignee", ""), f.get("reviewer", "")])
                    keys.append((layer.name, i))
        self.table.set_rows(rows, keys)
        self.status.setText(f"{len(rows)} annotation(s) in '{mode}'.")

    def _select_from_table(self) -> None:
        by_layer: dict = {}
        for key in self.table.selected_keys():
            if key:
                by_layer.setdefault(key[0], set()).add(int(key[1]))
        for name, idx in by_layer.items():
            if name in self.viewer.layers:
                self.viewer.layers[name].selected_data = idx

    def _jump_selected(self) -> None:
        keys = [k for k in self.table.selected_keys() if k]
        if keys:
            self._jump(keys[0])

    def _jump(self, key: Any) -> None:
        if not key or key[0] not in self.viewer.layers:
            return
        layer = self.viewer.layers[key[0]]
        img = self.image()
        p = np.asarray(layer.data)[int(key[1])]
        t_axis, z_axis = _layers.leading_axes(img)
        if layer.ndim == 2:
            center_on(self.viewer, img, None, None, p[-2], p[-1])
        else:
            center_on(self.viewer, img, int(p[t_axis]) if t_axis is not None else None,
                      int(p[z_axis]) if z_axis is not None else None, p[-2], p[-1])

    def update_analytics(self) -> None:
        """Per-user metrics and QC trend from the session audit log."""
        log = self.session.audit_log
        self.analytics.setPlainText(build_reviewer_dashboard_text(log))
        rows = []
        for user, m in compute_reviewer_metrics(log).items():
            edits = m["annotations_added"] + m["annotations_updated"] + m["annotations_deleted"]
            rows.append([user, int(edits), int(m["reviews_completed"]), int(m["suggestions_accepted"]),
                         int(m["suggestions_rejected"]), float(m["annotation_velocity_per_hour"])])
        self.metrics.set_rows(rows)

    def export_audit(self) -> None:
        """Write the session audit log as JSON."""
        path = ask_save(self, "Export audit log", "JSON (*.json)", "audit_log.json")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.session.audit_log, fh, indent=2, default=str)
            self.say(f"Wrote {len(self.session.audit_log)} events to {path}")
