"""Project & I/O panel: open, import/export annotations, projects, view export, display sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qtpy.QtWidgets import QFileDialog, QPlainTextEdit

from phage_annotator.core.annotation import (
    Keypoint,
    keypoints_from_csv,
    keypoints_from_json,
    save_keypoints_csv,
    save_keypoints_json,
)
from phage_annotator.io.readers.annotations import (
    detect_format,
    parse_legacy_csv,
    parse_thunderstorm_csv,
    parse_xy_px_csv,
    xy_px_offset,
)

from .. import _layers
from .._qt_common import PhageWidget, ask_open, ask_save, button, check, combo, dspin, row, spin

PLUGIN = "napari-phage-annotator"


def mean_plane(layer: Any, max_planes: int = 20) -> np.ndarray:
    """Mean of up to ``max_planes`` leading-axis planes of an image layer (2-D float32)."""
    data = _layers.image_data(layer)
    lead = data.shape[:-2]
    n = int(np.prod(lead)) if lead else 1
    if n <= 1:
        return np.asarray(data, dtype=np.float32).reshape(data.shape[-2:])
    take = np.linspace(0, n - 1, min(n, max_planes)).astype(int)
    acc = np.zeros(data.shape[-2:], np.float64)
    for k in take:
        acc += np.asarray(data[np.unravel_index(int(k), lead)], dtype=np.float64)
    return (acc / len(take)).astype(np.float32)


def _offset_note(kps: List[Keypoint]) -> str:
    """Describe the crop offset applied to sidecar clicks (empty for other formats)."""
    if not kps or "crop_offset_xy" not in kps[0].meta:
        return ""
    ox, oy = kps[0].meta["crop_offset_xy"]
    ev = float(kps[0].meta.get("crop_offset_evidence", float("nan")))
    if ev == ev and ev < 6.0:
        return f" Crop offset ({ox:.0f}, {oy:.0f}) assumed — the clicks do not line up with spots; check them."
    return f" Clicks shifted by the crop offset ({ox:.0f}, {oy:.0f})" + (f", spot evidence {ev:.0f}." if ev == ev else ".")


def read_annotation_path(
    path: Path,
    image_name: str,
    pixel_size_nm: Optional[float],
    label: str,
    image: Any = None,
) -> List[Keypoint]:
    """Parse phage CSV/JSON, ``x px``/``y px`` sidecar, legacy x/y or ThunderSTORM CSV into keypoints.

    Sidecar clicks were made on a centred crop; the crop offset is estimated
    from ``image`` (an image layer) or from a TIF next to the CSV.
    """
    if path.suffix.lower() == ".json":
        return keypoints_from_json(path)
    fmt = detect_format(path)
    if fmt == "xy_px":
        mean = mean_plane(image) if image is not None else None
        ox, oy, evidence = xy_px_offset(path, mean_image=mean)
        kps = parse_xy_px_csv(path, image_name, label=label, offset_xy=(ox, oy))
        for kp in kps:
            kp.meta["crop_offset_evidence"] = evidence
        return kps
    if fmt == "thunderstorm":
        return parse_thunderstorm_csv(path, image_name, pixel_size_nm=pixel_size_nm)
    if fmt == "legacy":
        return parse_legacy_csv(path, image_name, label=label)
    return keypoints_from_csv(path)


class _ImageRecord:
    """Duck-typed image record accepted by ``phage_annotator.io.projects.save_project``."""

    def __init__(self, idx: int, layer: Any, path: Path) -> None:
        data = _layers.image_data(layer)
        md = layer.metadata or {}
        self.id = idx
        self.path = path
        self.name = path.name
        self.shape = tuple(int(s) for s in data.shape)
        self.dtype = str(data.dtype)
        self.has_time = bool(md.get("phage_has_time", _layers.leading_axes(layer)[0] is not None))
        self.has_z = bool(md.get("phage_has_z", _layers.leading_axes(layer)[1] is not None))
        self.ome_axes = md.get("phage_ome_axes", "")
        self.interpret_3d_as = "depth" if (self.has_z and not self.has_time) else ("time" if self.has_time else "auto")


class ProjectWidget(PhageWidget):
    """The app's File and Export menus, plus View > Copy Display Settings / Export View."""

    title = "Project & I/O"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Images")
        f.addRow(row(button("Open files…", self.open_files), button("Open folder…", self.open_folder)))
        f.addRow(row(button("Image metadata", self.show_metadata), button("Copy display settings to all", self.copy_display)))
        self.meta_out = QPlainTextEdit()
        self.meta_out.setReadOnly(True)
        self.meta_out.setMaximumHeight(140)
        self.meta_out.setVisible(False)
        f.addRow(self.meta_out)
        self.axis_mode = combo(["time", "depth"])
        self.axis_mode.setToolTip("How to read a 3-D stack: frames over time (movie) or Z planes")
        f.addRow("Interpret 3-D stack as", row(self.axis_mode, button("Apply to current image", self.apply_axis_mode)))

        f = self.group("Load annotations")
        self.pixel_nm = dspin(0.0, 0.0, 10000.0, 1.0, 2, "Pixel size (nm) for ThunderSTORM CSV in nm; 0 = unknown")
        self.replace = check("Replace existing annotations", False)
        f.addRow("ThunderSTORM pixel size (nm)", self.pixel_nm)
        f.addRow(self.replace)
        f.addRow(row(button("For current image…", self.load_current), button("For multiple files…", self.load_multi)))
        f.addRow(row(button("Load all now (sidecar files)", self.load_all), button("Reload current", self.reload_current)))

        f = self.group("Export annotations")
        self.scope = combo(["current image", "all images"])
        f.addRow("Scope", self.scope)
        f.addRow(row(button("Save CSV…", lambda: self.save_annotations("csv")),
                     button("Save JSON…", lambda: self.save_annotations("json"))))
        self.std_fmt = combo(["canonical CSV", "canonical JSON", "COCO keypoints", "evidence bundle (folder)"])
        f.addRow("Standard formats", row(self.std_fmt, button("Export…", self.export_standard)))

        f = self.group("Project (.phageproj)")
        f.addRow(row(button("Save project…", self.save_project), button("Load project…", self.load_project)))

        f = self.group("Export view")
        self.canvas_only = check("Canvas only", True)
        self.shot_scale = spin(1, 1, 8)
        f.addRow(row(self.canvas_only, self.shot_scale, button("Export view…", self.export_view)))

    # ---------------------------------------------------------------- open
    def open_files(self) -> None:
        """Open TIFF/OME-TIFF stacks with the phage reader (axis standardisation)."""
        paths = ask_open(self, "Open images", "TIFF (*.tif *.tiff)", multi=True)
        if paths:
            self.viewer.open(paths, plugin=PLUGIN, stack=False)
            self.say(f"Opened {len(paths)} image(s).")

    def open_folder(self) -> None:
        """Open every TIFF in a folder."""
        folder = QFileDialog.getExistingDirectory(self, "Open folder")
        if not folder:
            return
        paths = sorted(str(p) for p in Path(folder).iterdir() if p.suffix.lower() in (".tif", ".tiff"))
        if not paths:
            self.say("No TIFF files in that folder.", "warning")
            return
        self.viewer.open(paths, plugin=PLUGIN, stack=False)
        self.say(f"Opened {len(paths)} image(s) from {folder}.")

    def apply_axis_mode(self, mode: Optional[str] = None) -> None:
        """Treat the current 3-D image's stack as time frames or Z planes (as the app's axis setting)."""
        img = self.image()
        if img is None:
            return
        mode = mode or self.axis_mode.currentText()
        if _layers.set_stack_axis(img, mode):
            self.session.audit("axis_interpretation", image=img.name, mode=mode)
            self.say(f"{img.name}: stack read as {'time frames' if mode == 'time' else 'Z planes'}.")
        else:
            self.say(f"{img.name}: only single 3-D stacks can be re-interpreted.")

    def show_metadata(self) -> None:
        """Summarise TIFF/OME/Micro-Manager metadata for the current image."""
        img = self.image()
        if img is None:
            return
        path = (img.metadata or {}).get("phage_path") or getattr(img.source, "path", None)
        self.meta_out.setVisible(True)
        if not path:
            self.meta_out.setPlainText(f"{img.name}: shape={_layers.image_data(img).shape}, dtype={_layers.image_data(img).dtype}"
                                       " (no file on disk)")
            return
        try:
            from phage_annotator.io.metadata.reader import read_metadata_summary

            summary = read_metadata_summary(str(path))
            self.meta_out.setPlainText(json.dumps(summary, indent=2, default=str))
        except Exception as exc:
            self.meta_out.setPlainText(f"Could not read metadata: {exc}")

    def copy_display(self) -> None:
        """Copy contrast limits, colormap and gamma from the current image to all others."""
        img = self.image()
        if img is None:
            return
        n = 0
        for other in _layers.image_layers(self.viewer):
            if other is img:
                continue
            other.contrast_limits = img.contrast_limits
            other.colormap = img.colormap
            other.gamma = img.gamma
            n += 1
        self.say(f"Copied display settings to {n} image(s).")

    # ------------------------------------------------------------ annotations
    def _load_into(self, img: Any, kps: List[Keypoint], replace: bool) -> int:
        if replace:
            self.session.push_undo("replace annotations", _layers.annotation_layers(self.viewer, img))
        else:
            self.session.push_undo("load annotations", [_layers.get_annotation_layer(self.viewer, img, "current")])
        for kp in kps:
            kp.image_name = img.name
        if replace:
            for layer in _layers.annotation_layers(self.viewer, img):
                _layers.set_points(layer, np.empty((0, layer.ndim)), _layers.empty_features(_layers.ANNOTATION_COLUMNS))
        _layers.keypoints_to_layers(self.viewer, img, kps)
        self.session.audit("annotations_imported", image=img.name, count=len(kps))
        return len(kps)

    def load_current(self) -> None:
        """Import an annotation file into the current image."""
        img = self.image()
        if img is None:
            return
        paths = ask_open(self, "Load annotations", "Annotations (*.csv *.json)")
        if not paths:
            return
        kps = read_annotation_path(Path(paths[0]), img.name, self.pixel_nm.value() or None, self.session.current_label, img)
        n = self._load_into(img, kps, self.replace.isChecked())
        self.say(f"Loaded {n} annotation(s) into “{img.name}”." + _offset_note(kps))

    def _match_image(self, name: str) -> Optional[Any]:
        stem = Path(name).name.split(".")[0].lower()
        for layer in _layers.image_layers(self.viewer):
            if layer.name.lower() == stem or Path(str((layer.metadata or {}).get("phage_path", ""))).name.lower() == Path(name).name.lower():
                return layer
        for layer in _layers.image_layers(self.viewer):
            if stem.startswith(layer.name.lower()) or layer.name.lower().startswith(stem):
                return layer
        return None

    def load_multi(self) -> None:
        """Import several files, matching each annotation row to an open image by name."""
        paths = ask_open(self, "Load annotations for multiple files", "Annotations (*.csv *.json)", multi=True)
        total, unmatched = 0, 0
        for p in paths:
            path = Path(p)
            kps = read_annotation_path(path, path.name.split(".")[0], self.pixel_nm.value() or None, self.session.current_label,
                                       self._match_image(path.name))
            groups: Dict[str, List[Keypoint]] = {}
            for kp in kps:
                groups.setdefault(kp.image_name or path.name, []).append(kp)
            for name, group in groups.items():
                img = self._match_image(name) or self._match_image(path.name)
                if img is None:
                    unmatched += len(group)
                    continue
                total += self._load_into(img, group, self.replace.isChecked())
        self.say(f"Loaded {total} annotation(s)" + (f"; {unmatched} had no matching image" if unmatched else "") + ".")

    @staticmethod
    def _sidecars(img: Any) -> List[Path]:
        path = (img.metadata or {}).get("phage_path")
        if not path:
            return []
        p = Path(path)
        stem = p.name.split(".")[0]
        cands = [p.with_suffix(".annotations.json"), p.parent / f"{stem}.annotations.json",
                 p.parent / f"{stem}.json", p.parent / f"{stem}.csv", p.parent / f"{stem}_annotations.csv"]
        return [c for c in dict.fromkeys(cands) if c.exists()]

    def load_all(self) -> None:
        """Load sidecar annotation files next to every open image."""
        n_img, n_kp = 0, 0
        for img in _layers.image_layers(self.viewer):
            files = self._sidecars(img)
            if not files:
                continue
            kps = read_annotation_path(files[0], img.name, self.pixel_nm.value() or None, self.session.current_label, img)
            n_kp += self._load_into(img, kps, True)
            n_img += 1
        self.say(f"Loaded {n_kp} annotation(s) for {n_img} image(s)." if n_img else "No sidecar annotation files found.")

    def reload_current(self) -> None:
        """Replace the current image's annotations with its sidecar file."""
        img = self.image()
        if img is None:
            return
        files = self._sidecars(img)
        if not files:
            self.say("No sidecar annotation file found for this image.", "warning")
            return
        kps = read_annotation_path(files[0], img.name, self.pixel_nm.value() or None, self.session.current_label, img)
        n = self._load_into(img, kps, True)
        self.say(f"Reloaded {n} annotation(s) from {files[0].name}.")

    def _keypoints(self) -> List[Keypoint]:
        imgs = _layers.image_layers(self.viewer) if self.scope.currentIndex() == 1 else [self.image()]
        out: List[Keypoint] = []
        for i, img in enumerate(imgs):
            if img is not None:
                out.extend(_layers.image_keypoints(self.viewer, img, image_id=i))
        return out

    def save_annotations(self, kind: str) -> None:
        """Save annotations as phage CSV or JSON (with provenance columns)."""
        kps = self._keypoints()
        if not kps:
            self.say("No annotations to save.")
            return
        path = ask_save(self, f"Save annotations ({kind.upper()})", f"{kind.upper()} (*.{kind})", f"annotations.{kind}")
        if not path:
            return
        meta = {"tool": "PhageAnnotator", "exported_by": "napari-phage-annotator", "annotation_count": len(kps)}
        (save_keypoints_csv if kind == "csv" else save_keypoints_json)(kps, Path(path), meta=meta, include_provenance=True)
        self.session.audit("annotations_exported", format=kind, count=len(kps))
        self.say(f"Saved {len(kps)} annotation(s) to {path}")

    def export_standard(self) -> None:
        """Canonical CSV/JSON, COCO keypoints, or a review evidence bundle."""
        from phage_annotator.io import standard_exports as se

        kps = self._keypoints()
        fmt = self.std_fmt.currentText()
        if fmt.startswith("evidence"):
            folder = QFileDialog.getExistingDirectory(self, "Evidence bundle folder")
            if not folder:
                return
            accepted = sum(1 for _s, d in self.session.decisions if d)
            manifest = se.export_evidence_bundle(
                Path(folder), keypoints=kps, qc_issues=self.session.qc_issues, audit_log=self.session.audit_log,
                suggestion_metrics={"decisions": len(self.session.decisions), "accepted": accepted,
                                    "rejected": len(self.session.decisions) - accepted},
            )
            self.say(f"Evidence bundle written: {manifest}")
            return
        ext = {"canonical CSV": "csv", "canonical JSON": "json", "COCO keypoints": "json"}[fmt]
        path = ask_save(self, f"Export {fmt}", f"{ext.upper()} (*.{ext})", f"annotations_{ext}.{ext}")
        if not path:
            return
        problems = se.validate_keypoints_for_export(kps)
        if fmt == "canonical CSV":
            se.export_canonical_csv(kps, Path(path))
        elif fmt == "canonical JSON":
            se.export_canonical_json(kps, Path(path))
        else:
            imgs = _layers.image_layers(self.viewer) if self.scope.currentIndex() == 1 else [self.image()]
            records = []
            for i, img in enumerate(imgs):
                h, w = _layers.image_data(img).shape[-2:]
                records.append({"id": i, "file_name": Path(str((img.metadata or {}).get("phage_path", img.name))).name,
                                "width": int(w), "height": int(h)})
            se.export_coco_keypoints(kps, records, Path(path))
        self.say(f"Exported {len(kps)} annotation(s) as {fmt}." + (f" Warnings: {'; '.join(problems[:3])}" if problems else ""))

    # ---------------------------------------------------------------- project
    def save_project(self) -> None:
        """Write a .phageproj readable by this plugin and by the Qt app."""
        import tifffile

        from phage_annotator.io.projects.base import save_project
        from phage_annotator.roi.roi_serialization import roi_from_dict

        imgs = _layers.image_layers(self.viewer)
        if not imgs:
            self.say("Nothing to save — no images open.")
            return
        path = ask_save(self, "Save project", "Phage project (*.phageproj)", "project.phageproj")
        if not path:
            return
        proj = Path(path)
        records, annotations, display, rois = [], {}, {}, {}
        for idx, img in enumerate(imgs):
            src = (img.metadata or {}).get("phage_path")
            if not src or not Path(src).exists():
                src = str(proj.parent / f"{img.name}.tif")
                tifffile.imwrite(src, np.asarray(_layers.image_data(img)))
                img.metadata["phage_path"] = src
            rec = _ImageRecord(idx, img, Path(src))
            records.append(rec)
            annotations[idx] = _layers.image_keypoints(self.viewer, img, image_id=idx)
            lo, hi = img.contrast_limits
            display[idx] = {"vmin": float(lo), "vmax": float(hi), "lut": img.colormap.name, "gamma": float(img.gamma)}
            roi_layer = _layers.get_roi_layer(self.viewer, img, create=False)
            if roi_layer is not None and len(roi_layer.data):
                rois[idx] = [roi_from_dict(d, i) for i, d in enumerate(_layers.shapes_to_roi_dicts(roi_layer), 1)]
        settings = {
            "current_user": self.session.current_user,
            "current_label": self.session.current_label,
            "label_taxonomy": self.session.taxonomy.to_dict(),
            "suggestion_score_threshold": self.session.score_threshold,
            "suggestion_strategy": self.session.strategy,
            "ranker": self.session.ranker.to_dict() if self.session.ranker_trained else None,
            "saved_by": PLUGIN,
        }
        save_project(proj, records, annotations, settings, display_mappings=display, rois_by_image=rois)
        self.session.audit("project_saved", path=str(proj), images=len(records))
        self.say(f"Saved project with {len(records)} image(s) to {proj}")

    def load_project(self) -> None:
        """Open a .phageproj (images, annotations, ROIs, settings)."""
        from phage_annotator.analysis.suggestion_ranker import LightweightSuggestionRanker
        from phage_annotator.annotation.label_taxonomy import LabelTaxonomy
        from phage_annotator.io.projects.base import load_project

        paths = ask_open(self, "Load project", "Phage project (*.phageproj)")
        if not paths:
            return
        self.viewer.open(paths[0], plugin=PLUGIN)
        _images, settings, *_ = load_project(Path(paths[0]))
        s = self.session
        s.current_user = settings.get("current_user", s.current_user)
        s.current_label = settings.get("current_label", s.current_label)
        if settings.get("label_taxonomy"):
            try:
                s.taxonomy = LabelTaxonomy.from_dict(settings["label_taxonomy"])
            except Exception:
                pass
        if settings.get("ranker"):
            s.ranker = LightweightSuggestionRanker.from_dict(settings["ranker"])
            s.ranker_trained = True
        for layer in self.viewer.layers:
            if (layer.metadata or {}).get(_layers.ROLE) == "annotations":
                _layers._install_annotation_hooks(self.viewer, layer)
                _layers.refresh_annotation_colors(layer, s.taxonomy)
        s.emit("user")
        s.emit("annotations")
        self.say(f"Loaded project {paths[0]}")

    # ------------------------------------------------------------------ view
    def export_view(self) -> None:
        """Screenshot the canvas (or whole window) to PNG."""
        path = ask_save(self, "Export view", "PNG (*.png)", "view.png")
        if path:
            self.viewer.screenshot(path=path, canvas_only=self.canvas_only.isChecked(),
                                   scale=float(self.shot_scale.value()))
            self.say(f"Saved {path}")
