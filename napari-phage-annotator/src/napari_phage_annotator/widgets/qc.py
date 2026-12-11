"""QC panel: annotation and image validators, issue table, jump-to-issue, reports."""

from __future__ import annotations

from collections import Counter
from dataclasses import fields, replace
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

from phage_annotator.analysis.qc_composite import QCValidator
from phage_annotator.analysis.qc_issue_types import IssueSeverity
from phage_annotator.io.qc_export import QCReportExporter
from phage_annotator.session.qc_thresholds import QCThresholds

from .. import _layers
from .._qt_common import PhageWidget, Table, ask_save, button, center_on, check, dspin, row, spin

SEVERITY_COLORS = {"error": "#e74c3c", "warning": "#f39c12", "info": "#3498db"}


class QCWidget(PhageWidget):
    """Quality control: the app's Validate QC, QC issues and QC thresholds panels."""

    title = "Quality Control"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        d = QCThresholds()
        f = self.group("Thresholds")
        self.dup = dspin(d.duplicate_distance_px, 0.0, 100.0, 0.5, 2)
        self.margin = dspin(d.border_safety_margin_px, 0.0, 500.0, 1.0, 1)
        self.grid = dspin(d.density_grid_size_px, 5.0, 2000.0, 5.0, 1)
        self.min_count = spin(d.density_min_annotations, 1, 10000)
        self.bleach = dspin(d.photobleaching_drop_percent, 0.0, 100.0, 1.0, 1)
        f.addRow("Duplicate distance (px)", self.dup)
        f.addRow("Border margin (px)", self.margin)
        f.addRow("Density grid (px)", self.grid)
        f.addRow("Density min count", self.min_count)
        f.addRow("Photobleaching drop (%)", self.bleach)
        self.checks: Dict[str, Any] = {}
        names = [fl.name for fl in fields(QCThresholds) if fl.name.startswith("enabled_")]
        for i in range(0, len(names), 2):
            boxes = []
            for name in names[i: i + 2]:
                box = check(name.replace("enabled_", "").replace("_check", "").replace("_", " "), True)
                self.checks[name] = box
                boxes.append(box)
            f.addRow(row(*boxes))
        self.use_image = check("Run image artifact checks on the whole stack", True)
        self.use_labels = check("Flag labels not in the taxonomy", True)
        f.addRow(self.use_image)
        f.addRow(self.use_labels)

        f = self.group("Issues")
        f.addRow(row(button("Validate QC (Ctrl+Shift+Q)", self.validate), button("Next issue", self.next_issue)))
        self.table = Table(["severity", "type", "message", "x", "y", "t", "z", "#ann"])
        self.table.cellDoubleClicked.connect(lambda r, _c: self.jump(self.table.key_at(r)))
        f.addRow(self.table)
        self.show_layer = check("Show issue markers layer", True)
        f.addRow(self.show_layer)
        f.addRow(row(
            button("Export CSV…", lambda: self.export("csv")),
            button("Export JSON…", lambda: self.export("json")),
            button("Export HTML…", lambda: self.export("html")),
        ))
        try:
            self.viewer.bind_key("Control-Shift-q", lambda *_: self.validate(), overwrite=True)
        except Exception:
            pass

    def _thresholds(self) -> QCThresholds:
        kw = {name: box.isChecked() for name, box in self.checks.items()}
        if not self.use_image.isChecked():
            for name in kw:
                if any(k in name for k in ("illumination", "photobleaching", "dust", "patterned", "clustered", "image_fano")):
                    kw[name] = False
        return replace(
            QCThresholds(),
            duplicate_distance_px=float(self.dup.value()),
            border_safety_margin_px=float(self.margin.value()),
            density_grid_size_px=float(self.grid.value()),
            density_min_annotations=int(self.min_count.value()),
            photobleaching_drop_percent=float(self.bleach.value()),
            **kw,
        )

    def validate(self) -> None:
        """Run all enabled validators for the current image."""
        img = self.image()
        if img is None:
            return
        kps = _layers.image_keypoints(self.viewer, img)
        data = _layers.image_data(img)
        shape = tuple(int(s) for s in data.shape[-2:])
        arr = None
        if self.use_image.isChecked():
            n_lead = max(0, img.ndim - 2)
            if n_lead == 0:
                arr = np.asarray(data, dtype=np.float32)
            else:
                lead = int(np.prod(data.shape[:n_lead]))
                take = np.linspace(0, lead - 1, min(lead, 32)).astype(int)
                flat = [np.asarray(data[np.unravel_index(k, data.shape[:n_lead])], dtype=np.float32) for k in take]
                arr = np.stack(flat)
        allowed = self.session.taxonomy.get_label_names() if self.use_labels.isChecked() else None
        issues = QCValidator.validate(kps, image_id=img.name, image_shape=shape, image_array=arr,
                                      allowed_labels=allowed, thresholds=self._thresholds())
        self.session.qc_issues = issues
        self.session.qc_cursor = -1
        blocked = set()
        for issue in issues:
            if issue.severity in (IssueSeverity.ERROR, IssueSeverity.WARNING):
                blocked.update(issue.affected_annotation_ids)
        self.session.qc_blocked_ids = blocked
        rows = []
        for k, issue in enumerate(issues):
            rows.append([issue.severity.value, issue.issue_type, issue.message,
                         "" if issue.location_x is None else float(issue.location_x),
                         "" if issue.location_y is None else float(issue.location_y),
                         "" if issue.location_t is None else int(issue.location_t),
                         "" if issue.location_z is None else int(issue.location_z),
                         len(issue.affected_annotation_ids)])
        self.table.set_rows(rows, list(range(len(issues))))
        counts = Counter(i.issue_type for i in issues)
        self.session.audit("qc_validation_completed", image_id=-1, total_issues=len(issues),
                           issue_counts_by_type=dict(counts))
        self.session.emit("qc")
        self._issue_layer(img, issues)
        sev = Counter(i.severity.value for i in issues)
        self.say(f"QC: {len(issues)} issue(s) — " + ", ".join(f"{k}={v}" for k, v in sorted(sev.items())) if issues
                 else "QC: no issues found.")

    def _issue_layer(self, img: Any, issues: List[Any]) -> None:
        name = f"{img.name} QC issues"
        located = [i for i in issues if i.location_x is not None and i.location_y is not None]
        if name in self.viewer.layers:
            self.viewer.layers.remove(name)
        if not self.show_layer.isChecked() or not located:
            return
        coords = np.array([[i.location_y, i.location_x] for i in located], dtype=float)
        self.viewer.add_points(
            coords, name=name, symbol="x", size=_layers._default_point_size(img) * 2.2,
            face_color=[SEVERITY_COLORS.get(i.severity.value, "#ffffff") for i in located],
            border_width=0, metadata={_layers.ROLE: "qc", _layers.IMAGE_KEY: img.name},
            features={"severity": [i.severity.value for i in located], "type": [i.issue_type for i in located]},
            text={"string": "{type}", "size": 8, "color": "white", "anchor": "upper_left"},
            scale=img.scale[-2:], translate=img.translate[-2:],
        )
        self.viewer.layers.selection.active = img

    def jump(self, k: Any) -> None:
        """Navigate to issue ``k`` and select its annotations."""
        issues = self.session.qc_issues
        if k is None or not (0 <= int(k) < len(issues)):
            return
        issue = issues[int(k)]
        self.session.qc_cursor = int(k)
        img = self.image()
        if img is None:
            return
        affected = set(issue.affected_annotation_ids)
        for layer in _layers.annotation_layers(self.viewer, img):
            ids = layer.features["annotation_id"].astype(str).to_numpy()
            layer.selected_data = set(np.flatnonzero(np.isin(ids, list(affected))).tolist())
        if issue.location_x is not None and issue.location_y is not None:
            center_on(self.viewer, img, issue.location_t, issue.location_z, float(issue.location_y), float(issue.location_x))
        self.say(str(issue))

    def next_issue(self) -> None:
        """Advance to the next QC issue (wraps around)."""
        if not self.session.qc_issues:
            self.say("Run QC validation first.")
            return
        self.jump((self.session.qc_cursor + 1) % len(self.session.qc_issues))

    def export(self, kind: str) -> None:
        """Export the last QC run via the core report exporter."""
        issues = self.session.qc_issues
        if not issues:
            self.say("Nothing to export — run QC validation first.")
            return
        filt = {"csv": "CSV (*.csv)", "json": "JSON (*.json)", "html": "HTML (*.html)"}[kind]
        path = ask_save(self, "Export QC report", filt, f"qc_report.{kind}")
        if not path:
            return
        exporter = {"csv": QCReportExporter.export_csv, "json": QCReportExporter.export_json,
                    "html": QCReportExporter.export_html_report}[kind]
        ok = exporter(issues, Path(path))
        self.say(f"Exported {len(issues)} issue(s) to {path}" if ok is not False else "Export failed.",
                 "info" if ok is not False else "error")
