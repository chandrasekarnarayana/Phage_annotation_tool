"""Kinetics panel: count every movie of several folders with the thesis U-Net and fit binding kinetics.

Each folder is one condition: the antigen on the surface (name, nM; 0 nM is a
negative control), the phage-displayed antibody (name, nM), an optional label
(dye) used to pair a control with its antigen folders, and the injection time.
Counts are densities in the central circular ROI; controls are fitted with
``A (1 - exp(-k t))`` and subtracted; each antigen-antibody system is fitted
globally with Eq. 4.39 of the thesis (kon, koff, KD).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qtpy.QtWidgets import QAbstractItemView, QFileDialog, QHeaderView, QLineEdit, QTableWidget, QTableWidgetItem

from .._qt_common import (PhageWidget, PlotCanvas, Table, ask_open, ask_save, button, check, combo, dspin, path_edit,
                          progress_bar, row, spin)

COLUMNS = ["Folder", "Antigen", "Antigen nM", "Antibody", "Antibody nM", "Label", "Injection (YYYY-MM-DD HH:MM:SS)",
           "First movie after injection (s)", "Include", "Movies"]
FIELDS = ["folder", "antigen", "antigen_nM", "antibody", "antibody_nM", "label", "injection", "first_delay_s", "include"]
COUNTERS = ["U-Net (thesis density map)", "DINOv3 + MLP (spot picker)"]


def default_unet_path() -> Optional[Path]:
    """``PHAGE_UNET_MODEL`` or ``models/unet_counter.pt`` in the source tree."""
    env = os.environ.get("PHAGE_UNET_MODEL", "").strip()
    if env and Path(env).exists():
        return Path(env)
    import phage_annotator

    for base in Path(phage_annotator.__file__).resolve().parents:
        cand = base / "models" / "unet_counter.pt"
        if cand.exists():
            return cand
    from .._models import model_path
    return model_path("unet")


_AG = re.compile(r"(?P<name>[A-Za-z][A-Za-z0-9]*?)[\s_-]*(?P<c>\d+(?:[.,]\d+)?)\s*(?P<u>[nput]M)", re.I)


def guess_condition(folder: str) -> Dict[str, Any]:
    """Best-effort fields from folder names such as ``Nef0.1nM/Nef19_Rho_21.5pM`` (always editable)."""
    parts = [p for p in re.split(r"[\\/]", folder) if p]
    out: Dict[str, Any] = {"folder": folder}
    scale = {"p": 1e-3, "n": 1.0, "u": 1e3, "t": 1.0}
    found = []
    for p in parts[-3:]:
        for m in _AG.finditer(p):
            found.append((m.group("name"), float(m.group("c").replace(",", ".")) * scale[m.group("u")[0].lower()], p))
    if found:
        out["antigen"], out["antigen_nM"] = found[0][0], found[0][1]
    if len(found) > 1:
        name, conc, part = found[-1]
        out["antibody"] = re.split(r"[_\s-]", part)[0] if part != found[0][2] else name
        out["antibody_nM"] = conc
        lab = [t for t in re.split(r"[_\s-]", part)[1:] if t and not re.fullmatch(r"\d+(?:[.,]\d+)?\s*[pnuµ]?M", t, re.I)]
        if lab:
            out["label"] = lab[0]
    return out


class KineticsWidget(PhageWidget):
    """Folders of movies -> U-Net counts -> density over time -> kon / koff / KD."""

    title = "Kinetics"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        self._results: List[Any] = []
        self._points: Dict[str, np.ndarray] = {}
        self._report = None

        f = self.group("Counting model")
        self.counter_kind = combo(COUNTERS)
        self.model_path = path_edit("Model file (.pt)", "Models (*.pt)")
        p = default_unet_path()
        if p is not None:
            self.model_path.edit.setText(str(p))  # type: ignore[attr-defined]
        self.counter_kind.currentIndexChanged.connect(self._on_counter)
        self.device = combo(["auto", "cuda", "cpu"])
        self.stride = spin(32, 16, 64, 8, "Tile step in pixels: 32 = overlapping tiles (best), 64 = 4x faster")
        self.radius = dspin(300.0, 20.0, 2000.0, 10.0, 0, "ROI radius in pixels (thesis: 300 px)")
        self.pixel = dspin(0.069, 0.001, 10.0, 0.001, 4, "Pixel size in µm (100x with 1.6x: 0.069)")
        self.fraction = dspin(0.2, 0.001, 1.0, 0.05, 3, "Effective phage concentration C = fraction x [Ab] (thesis: 0.2)")
        f.addRow("Counter", self.counter_kind)
        f.addRow("Model", self.model_path)
        f.addRow("Device / tile step", row(self.device, self.stride))
        f.addRow("ROI radius (px) / pixel (µm)", row(self.radius, self.pixel))
        f.addRow("Phage fraction f in C = f·[Ab]", self.fraction)

        f = self.group("Add a folder (one condition)")
        self.new_folder = path_edit("Folder with the movies", directory=True)
        self.new_antigen = QLineEdit()
        self.new_antigen.setPlaceholderText("e.g. Nef, CD16")
        self.new_ag_nM = dspin(0.1, 0.0, 1e6, 0.01, 4, "0 nM = negative control (no antigen)")
        self.new_antibody = QLineEdit()
        self.new_antibody.setPlaceholderText("e.g. Nef19, C28")
        self.new_ab_nM = dspin(0.0215, 0.0, 1e6, 0.001, 5, "Phage (antibody) concentration in nM; 21.5 pM = 0.0215")
        self.new_label = QLineEdit()
        self.new_label.setPlaceholderText("dye/tag, e.g. Rho, D488 (pairs controls)")
        self.new_injection = QLineEdit()
        self.new_injection.setPlaceholderText("blank = first movie minus the delay below")
        self.new_delay = dspin(60.0, 0.0, 1e6, 10.0, 1, "Seconds between injection and the first movie (used when no injection time)")
        self.new_include = QLineEdit("*.tif;*.tiff")
        self.new_include.setToolTip("Filename patterns separated by ';', e.g. *_100nm_*.tif")
        f.addRow("Folder", row(self.new_folder, button("Fill from name", self._fill_from_name,
                                                           "Guess antigen/antibody/concentrations from the folder names")))
        f.addRow("Antigen / nM", row(self.new_antigen, self.new_ag_nM))
        f.addRow("Antibody (phage) / nM", row(self.new_antibody, self.new_ab_nM))
        f.addRow("Label", self.new_label)
        f.addRow("Injection time / delay (s)", row(self.new_injection, self.new_delay))
        f.addRow("Include files", self.new_include)
        f.addRow(row(button("Add folder", self.add_folder), button("Remove selected", self.remove_selected),
                     button("Load list…", self.load_list), button("Save list…", self.save_list)))
        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.verticalHeader().setVisible(False)
        self.table.setMinimumHeight(150)
        f.addRow(self.table)

        f = self.group("Run")
        self.progress = progress_bar()
        f.addRow(row(button("Count all folders && fit", self.run), button("Refit (no recount)", self.refit),
                     button("Cancel", self.cancel_workers)))
        f.addRow(row(button("Load results…", self.load_results, "Reopen an exported run (movie_counts.csv) without recounting"),
                     button("Open plot in window", self.plot_window, "Show the kinetics plot in a large, zoomable window")))
        f.addRow(self.progress)
        self.fits = Table(["System", "kon (M⁻¹s⁻¹)", "koff (s⁻¹)", "KD", "χ²/dof", "points"])
        self.fits.setMinimumHeight(120)
        f.addRow(self.fits)
        self.plot = PlotCanvas(height=4.2)
        f.addRow(self.plot)
        self.movies = Table(["Condition", "File", "t (h)", "Count (ROI)", "Density (µm⁻²)", "Time from", "Error"])
        self.movies.doubleClicked.connect(lambda *_: self.show_selected())
        f.addRow(self.movies)
        f.addRow(row(button("Show selected movie with predictions", self.show_selected),
                     button("Export results…", self.export)))
        self.counter_kind.setCurrentIndex(1)

    # ---------------------------------------------------------------- folders
    def _on_counter(self, *_: Any) -> None:
        from .._models import model_path
        p = model_path("dino_mlp" if self.counter_kind.currentIndex() == 1 else "unet")
        self.model_path.edit.setText(str(p) if p else "")

    def _fill_from_name(self) -> None:
        folder = self.new_folder.edit.text().strip()  # type: ignore[attr-defined]
        if not folder:
            self.say("Choose a folder first.", "warning")
            return
        g = guess_condition(folder)
        if "antigen" in g:
            self.new_antigen.setText(str(g["antigen"]))
            self.new_ag_nM.setValue(float(g["antigen_nM"]))
        if "antibody" in g:
            self.new_antibody.setText(str(g["antibody"]))
            self.new_ab_nM.setValue(float(g["antibody_nM"]))
        if "label" in g:
            self.new_label.setText(str(g["label"]))
        self.say("Filled from the folder name - check the values before adding.")

    def add_condition(self, cond) -> None:
        from phage_annotator.analysis.binding_kinetics import list_movies

        r = self.table.rowCount()
        self.table.insertRow(r)
        vals = [cond.folder, cond.antigen, f"{cond.antigen_nM:g}", cond.antibody, f"{cond.antibody_nM:g}", cond.label,
                cond.injection, f"{cond.first_delay_s:g}", cond.include, str(len(list_movies(cond)))]
        for c, v in enumerate(vals):
            self.table.setItem(r, c, QTableWidgetItem(v))
        self.table.resizeColumnsToContents()

    def add_folder(self) -> None:
        from phage_annotator.analysis.binding_kinetics import Condition

        folder = self.new_folder.edit.text().strip()  # type: ignore[attr-defined]
        if not folder or not os.path.isdir(folder):
            self.say("Choose an existing folder.", "warning")
            return
        cond = Condition(folder=folder, antigen=self.new_antigen.text().strip(), antigen_nM=self.new_ag_nM.value(),
                         antibody=self.new_antibody.text().strip(), antibody_nM=self.new_ab_nM.value(),
                         label=self.new_label.text().strip(), injection=self.new_injection.text().strip(),
                         first_delay_s=self.new_delay.value(), include=self.new_include.text().strip() or "*.tif;*.tiff")
        self.add_condition(cond)
        n = self.table.item(self.table.rowCount() - 1, len(COLUMNS) - 1).text()
        self.say(f"Added {cond.name}{' (control)' if cond.is_control else ''}: {n} movies.")

    def remove_selected(self) -> None:
        for r in sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True):
            self.table.removeRow(r)

    def conditions(self):
        """Conditions as currently typed in the table."""
        from phage_annotator.analysis.binding_kinetics import Condition

        out = []
        for r in range(self.table.rowCount()):
            cell = lambda c: (self.table.item(r, c).text().strip() if self.table.item(r, c) else "")  # noqa: E731
            num = lambda c, d: float(cell(c).replace(",", ".")) if cell(c) else d  # noqa: E731
            out.append(Condition(folder=cell(0), antigen=cell(1), antigen_nM=num(2, 0.0), antibody=cell(3),
                                 antibody_nM=num(4, 0.0), label=cell(5), injection=cell(6), first_delay_s=num(7, 60.0),
                                 include=cell(8) or "*.tif;*.tiff"))
        return out

    def save_list(self) -> None:
        path = ask_save(self, "Save folder list", "JSON (*.json)", "kinetics_conditions.json")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"conditions": [c.to_dict() for c in self.conditions()], "phage_fraction": self.fraction.value()},
                          fh, indent=1)
            self.say(f"Saved {path}")

    def load_list(self) -> None:
        from phage_annotator.analysis.binding_kinetics import Condition

        paths = ask_open(self, "Load folder list", "JSON (*.json)")
        if not paths:
            return
        with open(paths[0], encoding="utf-8") as fh:
            js = json.load(fh)
        for d in js["conditions"] if isinstance(js, dict) else js:
            self.add_condition(Condition.from_dict(d))
        if isinstance(js, dict) and "phage_fraction" in js:
            self.fraction.setValue(float(js["phage_fraction"]))

    # ---------------------------------------------------------------- counting
    def _make_counter(self):
        path = self.model_path.edit.text().strip()  # type: ignore[attr-defined]
        if not path or not os.path.exists(path):
            raise FileNotFoundError("choose a model file")
        dev = self.device.currentText()
        radius = self.radius.value()
        if self.counter_kind.currentIndex() == 0:
            from phage_annotator.unet.predict import UNetPredictor

            pred = UNetPredictor.from_file(path, device=dev, stride=self.stride.value(), roi_radius=radius)

            def count(stack):
                res = pred.count_movie(stack)
                count.last_points = res.points_xy
                return res.count, len(res.points_xy), res.roi[2]

            return count
        from phage_annotator.spotnet.predictor import DinoMLPSuggestionModel
        from phage_annotator.unet.data import roi_geometry

        model = DinoMLPSuggestionModel.from_file(path, device=dev)

        def count(stack):
            cx, cy, r = roi_geometry(stack.shape[-2:], radius)
            sug = model.predict_from_stack(stack, image_id=0, image_name="", label="phage", roi_shape="circle",
                                           roi_rect=(cx - r, cy - r, 2 * r, 2 * r), threshold_min_score=model.threshold)
            count.last_points = np.array([[s.x, s.y] for s in sug]).reshape(-1, 2)
            return float(len(sug)), len(sug), r

        return count

    def run(self) -> None:
        from phage_annotator.analysis import binding_kinetics as BK

        conds = self.conditions()
        if not conds:
            self.say("Add at least one folder.", "warning")
            return
        try:
            counter = self._make_counter()
        except Exception as exc:
            self.say(f"Model: {exc}", "warning")
            return
        files = [(ci, f) for ci, c in enumerate(conds) for f in BK.list_movies(c)]
        if not files:
            self.say("No movies match the folders and include patterns.", "warning")
            return
        pixel = self.pixel.value()

        def job(progress, is_cancelled):
            from phage_annotator.spotnet.data import load_stack
            import time

            results, points = [], {}
            for k, (ci, f) in enumerate(files):
                if is_cancelled():
                    break
                r = BK.MovieResult(condition=ci, path=f)
                stamp, src = BK.acquisition_time(f)
                r.acquired, r.time_source = (stamp.isoformat(sep=" ") if stamp else ""), src
                t0 = time.perf_counter()
                try:
                    count, npts, rpx = counter(load_stack(f))
                    BK.set_density(r, count, rpx, pixel)
                    r.n_points = int(npts)
                    points[f] = getattr(counter, "last_points", np.zeros((0, 2)))
                except Exception as exc:
                    r.error = f"{type(exc).__name__}: {exc}"
                r.seconds = time.perf_counter() - t0
                results.append(r)
                progress(int(100 * (k + 1) / len(files)), f"{k + 1}/{len(files)} {os.path.basename(f)}: "
                         + (f"{r.count:.1f} phages" if not r.error else r.error))
            return conds, results, points

        def done(res):
            conds_, results, points = res
            self._results = results
            self._points.update(points)
            self._analyse(conds_)

        self.run_worker(job, done, progress=self.progress, label=f"Counting {len(files)} movies")

    def refit(self) -> None:
        if not self._results:
            self.say("Count first.", "warning")
            return
        conds = self.conditions()
        by_path = {r.path: r for r in self._results}
        from phage_annotator.analysis import binding_kinetics as BK

        results = []
        for ci, c in enumerate(conds):
            for f in BK.list_movies(c):
                if f in by_path:
                    r = by_path[f]
                    r.condition = ci
                    results.append(r)
        self._results = results
        self._analyse(conds)

    def _analyse(self, conds) -> None:
        from phage_annotator.analysis import binding_kinetics as BK

        rep = BK.analyse(conds, self._results, self.fraction.value())
        self._report = rep
        rows = []
        for name, fit in rep.systems.items():
            if fit.get("ok"):
                rows.append([name, f"{fit['kon']:.3g} ± {fit['kon_sd']:.2g}", f"{fit['koff']:.3g} ± {fit['koff_sd']:.2g}",
                             BK._fmt_molar(fit["KD"]), f"{fit['chi2_red']:.3g}", fit["n"]])
            else:
                rows.append([name, "", "", "", "", fit.get("n", 0)])
        self.fits.set_rows(rows)
        mrows, keys = [], []
        for r in sorted(self._results, key=lambda r: (r.condition, r.t_s if np.isfinite(r.t_s) else 0)):
            mrows.append([conds[r.condition].name, os.path.basename(r.path), round(r.t_s / 3600, 3) if np.isfinite(r.t_s) else "",
                          round(r.count, 1) if np.isfinite(r.count) else "", r.density if np.isfinite(r.density) else "",
                          r.time_source, r.error])
            keys.append(r.path)
        self.movies.set_rows(mrows, keys)
        n_sys = max(1, len(rep.systems))
        self.plot.setMinimumHeight(300 * n_sys + 40)
        BK.plot_report(rep, self.plot.figure)
        self.plot.draw()
        n_err = sum(1 for r in self._results if r.error)
        msg = f"{len(self._results)} movies counted" + (f", {n_err} failed" if n_err else "")
        unpaired = [conds[i].name for i, j in rep.pairing.items() if j is None]
        if unpaired:
            msg += f"; no control for: {', '.join(unpaired)} (raw density used)"
        self.say(msg)

    # ---------------------------------------------------------------- outputs
    def show_selected(self) -> None:
        keys = self.movies.selected_keys()
        if not keys:
            self.say("Select a movie in the results table.", "warning")
            return
        path = keys[0]
        from napari_phage_annotator._reader import read_tiff

        data, meta, _ = read_tiff(path)[0]
        layer = self.viewer.add_image(data, **meta)
        pts = self._points.get(path)
        if pts is None:  # e.g. results reloaded from disk: predict this movie now
            try:
                counter = self._make_counter()
                from phage_annotator.spotnet.data import load_stack

                counter(load_stack(path))
                pts = self._points[path] = getattr(counter, "last_points", np.zeros((0, 2)))
            except Exception as exc:
                self.say(f"No stored predictions and the model could not run: {exc}", "warning")
        if pts is not None and len(pts):
            yx = np.asarray(pts, float)[:, ::-1]  # 2-D: the counter sees the whole stack, so show them on every frame
            self.viewer.add_points(yx, name=f"{Path(path).stem} predictions", size=9, face_color="transparent",
                                   border_color="#00b894", out_of_slice_display=True) if _has_border() else \
                self.viewer.add_points(yx, name=f"{Path(path).stem} predictions", size=9, face_color="transparent",
                                       edge_color="#00b894", out_of_slice_display=True)
        r = next((r for r in self._results if r.path == path), None)
        if r is not None:
            from phage_annotator.unet.data import roi_geometry

            cx, cy, rad = roi_geometry(data.shape[-2:], r.roi_r_px)
            self.viewer.add_shapes([[cy - rad, cx - rad], [cy + rad, cx + rad]], shape_type="ellipse", name="analysis ROI",
                                   face_color="transparent", edge_color="#f47230", edge_width=2)
            self.say(f"{Path(path).name}: {r.count:.1f} phages in the ROI, {len(pts) if pts is not None else 0} positions shown.")

    def load_results(self) -> None:
        """Reopen a results folder written by Export / the CLI and re-analyse it without recounting."""
        from phage_annotator.analysis import binding_kinetics as BK

        paths = ask_open(self, "Load movie_counts.csv", "CSV (*.csv)")
        if not paths:
            return
        conds, results, fraction = BK.read_tables(paths[0])
        self.table.setRowCount(0)
        for c in conds:
            self.add_condition(c)
        self.fraction.setValue(fraction)
        self._results = results
        self._points = {}
        self._analyse(self.conditions())

    def plot_window(self) -> None:
        """Pop the current kinetics plot out into its own matplotlib window."""
        if self._report is None:
            self.say("Count or load results first.", "warning")
            return
        import matplotlib.pyplot as plt

        from phage_annotator.analysis import binding_kinetics as BK

        fig = BK.plot_report(self._report)
        fig.canvas.manager.set_window_title("Binding kinetics")
        fig.show()

    def export(self) -> None:
        if self._report is None:
            self.say("Count first.", "warning")
            return
        folder = QFileDialog.getExistingDirectory(self, "Export kinetics results to folder")
        if not folder:
            return
        from phage_annotator.analysis import binding_kinetics as BK

        paths = BK.write_tables(self._report, folder)
        from matplotlib.figure import Figure

        png = os.path.join(folder, "kinetics.png")
        fig = Figure(figsize=(12.5, 3.6 * max(1, len(self._report.systems)) + 0.4))
        BK.plot_report(self._report, fig).savefig(png, dpi=200)
        pdir = os.path.join(folder, "predictions")
        os.makedirs(pdir, exist_ok=True)
        for f, pts in self._points.items():
            np.savetxt(os.path.join(pdir, Path(f).stem + ".csv"), np.asarray(pts).reshape(-1, 2), delimiter=",",
                       header="x px,y px", comments="", fmt="%.2f")
        self.say(f"Wrote {len(paths) + 1} files and {len(self._points)} prediction CSVs to {folder}")


def _has_border() -> bool:
    try:
        import napari

        major, minor = (int(v) for v in napari.__version__.split(".")[:2])
        return (major, minor) >= (0, 5)
    except Exception:
        return True
