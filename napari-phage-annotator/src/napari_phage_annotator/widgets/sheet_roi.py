"""Sheet ROI panel: phage counts per movie and binding kinetics from a sheet of ROIs (no coding needed).

Input is a CSV with one row per movie: ``Location`` (path relative to the raw-movie folder), ``Date``,
``Modality``, ``Nef (nM)``, ``Nef19 (nM)``, ``Time (Sec)``, ``roi_x``, ``roi_y``, ``roi_w``, ``roi_h``,
``roi_shape`` (square or circle; x, y is the top-left corner), ``mean_intensity`` and ``Usage``.

The panel runs ``python -m phage_annotator.roi_pipeline`` in a separate process (the GUI stays responsive and
the run can be stopped; finished movies are cached, so a stopped run resumes where it left off):

1. measure  - offset, photobleaching correction, 2-D ALS background, PSF-matched spots + photometry
2. analyse  - flat field, single-phage brightness, counts ± error, per-image prediction figures, Eq. 4.39 fits
3. extras   - same-field-over-time test, spot persistence, super-resolution feasibility

Results (CSV, Excel, graphs, HTML report) go to the output folder; each row can be opened in the viewer with
its ROI and detected spots, and hand counts can be saved next to the predictions for correction.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qtpy.QtCore import QProcess, QProcessEnvironment, Qt, QUrl
from qtpy.QtGui import QDesktopServices, QPixmap
from qtpy.QtWidgets import QLabel, QLineEdit, QPlainTextEdit

from .._qt_common import PhageWidget, Table, button, check, combo, path_edit, progress_bar, row, spin

PIXEL_UM = 0.069
TABLE_COLS = ["row", "Nef nM", "Nef19 nM", "t (h)", "regime", "spots in ROI", "phage eq. (intensity)",
              "density µm⁻²", "± err", "check", "QC", "date", "movie"]
GRAPHS = [
    ("Binding curves S1 (paper subset)", "kinetics_S1.png"),
    ("Binding curves S2 (all concentrations)", "kinetics_S2.png"),
    ("Binding curves S3 (84 nm cross-check)", "kinetics_S3.png"),
    ("s_max profile (identifiability)", "kinetics_smax_profile.png"),
    ("Calibration (flat field, single phage)", "calibration.png"),
    ("Validation (spots vs intensity, manual)", "validation.png"),
    ("Extra checks (FOV, persistence, resolution)", "extras.png"),
]


def _open_path(path: str) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def _pkg_root() -> str:
    """Folder that contains the ``phage_annotator`` package (put on PYTHONPATH of the child process)."""
    import phage_annotator

    return str(Path(phage_annotator.__file__).resolve().parents[1])


class SheetRoiWidget(PhageWidget):
    """Sheet of ROIs -> counts ± error per movie -> binding kinetics; results browsable in napari."""

    title = "Sheet ROI counts & kinetics"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        self._proc: Optional[QProcess] = None
        self._queue: List[List[str]] = []
        self._n_rows = 0
        self._n_done = 0
        self._stage = ""
        self._pred = None  # pandas DataFrame of predictions
        self._current_row: Optional[int] = None

        # ------------------------------------------------------------ 1 inputs
        f = self.group("1  Data")
        self.project = path_edit("Project folder (contains sheet/, raw/, results/)", directory=True)
        self.project.edit.editingFinished.connect(self.fill_from_project)
        f.addRow("Project", row(self.project, button("Fill", self.fill_from_project,
                                                     "Fill the fields below from a shared project folder")))
        self.sheet = path_edit("Sheet CSV (one row per movie, ROI in pixels)", "CSV (*.csv)")
        self.root = path_edit("Raw movie folder (sheet 'Location' is relative to it)", directory=True)
        self.out = path_edit("Output folder for CSV, Excel and graphs", directory=True)
        self.work = path_edit("Cache folder (stage-1 measurements; default <output>/work)", directory=True)
        f.addRow("Sheet", self.sheet)
        f.addRow("Raw movies", self.root)
        f.addRow("Output", self.out)
        f.addRow("Cache", self.work)

        # ------------------------------------------------------------ 2 run
        f = self.group("2  Predict")
        self.workers = spin(1, 1, 8, tip="Parallel movies in stage 1. Each needs ~1.5 GB RAM; keep 1 on a 16 GB PC.")
        self.boot = spin(300, 0, 2000, 50, tip="Bootstrap resamples for the confidence intervals of kon, koff, KD")
        self.figs = check("per-image prediction figures", True, "One PNG per movie: field, ROI, background, spots, count")
        self.extras = check("extra checks (FOV over time, persistence, resolution)", True)
        self.rows = QLineEdit()
        self.rows.setPlaceholderText("optional: rows to measure, e.g. 0,1,2 (blank = all)")
        self.rows.edit = self.rows  # same access as the path fields
        f.addRow("Workers", self.workers)
        f.addRow("Bootstrap", self.boot)
        f.addRow("", self.figs)
        f.addRow("", self.extras)
        f.addRow("Rows", self.rows)
        self.run_all = button("Run all stages", lambda: self.start("run"), "measure → analyse → extras")
        f.addRow(row(self.run_all,
                     button("Measure", lambda: self.start("measure"), "Stage 1 only (cached per movie)"),
                     button("Analyse", lambda: self.start("analyse"), "Stage 2 only: counts, figures, fits"),
                     button("Stop", self.stop)))
        self.progress = progress_bar()
        f.addRow("Progress", self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        self.log.setMinimumHeight(120)
        f.addRow(self.log)

        # ------------------------------------------------------------ 3 results
        f = self.group("3  Predictions per movie")
        self.filter = combo(["all movies", "resolved (hand-countable)", "dense (phage equivalents)", "with QC flags"])
        self.filter.currentIndexChanged.connect(lambda *_: self.show_table())
        f.addRow(row(button("Load results", self.load_results), self.filter))
        self.table = Table(TABLE_COLS)
        self.table.setMinimumHeight(220)
        self.table.itemSelectionChanged.connect(self._on_select)
        self.table.cellDoubleClicked.connect(lambda *_: self.show_in_viewer())
        f.addRow(self.table)
        f.addRow(row(button("Show movie + ROI + spots", self.show_in_viewer, "Opens the raw movie in the viewer"),
                     button("Open prediction figure", self.open_figure)))
        self.preview = QLabel("Select a row to see its prediction figure.")
        self.preview.setAlignment(Qt.AlignCenter)
        self.preview.setMinimumHeight(180)
        self.preview.setWordWrap(True)
        f.addRow(self.preview)
        f.addRow(row(button("Start hand count", self.start_hand_count,
                            "Adds a Points layer; click each phage inside the ROI"),
                     button("Save hand count", self.save_hand_count, "Appends to <output>/hand_counts.csv")))

        # ------------------------------------------------------------ 4 graphs
        f = self.group("4  Graphs and files")
        self.graph = combo([g[0] for g in GRAPHS])
        self.graph.currentIndexChanged.connect(lambda *_: self.show_graph())
        f.addRow(row(self.graph, button("Open", lambda: self._open_out(GRAPHS[self.graph.currentIndex()][1]))))
        self.graph_view = QLabel("Graphs appear here after the analyse stage.")
        self.graph_view.setAlignment(Qt.AlignCenter)
        self.graph_view.setMinimumHeight(180)
        self.graph_view.setWordWrap(True)
        f.addRow(self.graph_view)
        f.addRow(row(button("Predictions CSV", lambda: self._open_out("phage_roi_predictions.csv")),
                     button("Excel workbook", lambda: self._open_out("phage_roi_results.xlsx")),
                     button("HTML report", lambda: self._open_out("index.html")),
                     button("Output folder", lambda: self._open_out(""))))

        guess = os.environ.get("PHAGE_ROI_PROJECT", "")
        if guess and Path(guess).is_dir():
            self.project.edit.setText(guess)
            self.fill_from_project()

    # ================================================================ paths
    def _p(self, w: Any) -> str:
        return w.edit.text().strip().strip('"')

    def out_dir(self) -> str:
        return self._p(self.out)

    def work_dir(self) -> str:
        return self._p(self.work) or (os.path.join(self.out_dir(), "work") if self.out_dir() else "")

    def fill_from_project(self) -> None:
        """Fill sheet/raw/output/cache from a project folder laid out as sheet/, raw/, results/."""
        p = Path(self._p(self.project))
        if not p.is_dir():
            return
        sheets = sorted((p / "sheet").glob("*.csv")) if (p / "sheet").is_dir() else sorted(p.glob("*.csv"))
        if sheets:
            self.sheet.edit.setText(str(sheets[0]))
        if (p / "raw").is_dir():
            self.root.edit.setText(str(p / "raw"))
        res = p / "results"
        self.out.edit.setText(str(res))
        if (res / "work").is_dir() or not self._p(self.work):
            self.work.edit.setText(str(res / "work"))
        self.say(f"Project {p.name}: sheet, raw movies and results folder filled in.")
        if (res / "phage_roi_predictions.csv").exists():
            self.load_results()

    def _open_out(self, name: str) -> None:
        path = os.path.join(self.out_dir(), name) if name else self.out_dir()
        if not self.out_dir() or not os.path.exists(path):
            self.say(f"Not found: {path or 'set the output folder first'}", "warning")
            return
        _open_path(path)

    # ================================================================ running
    def _commands(self, what: str) -> List[List[str]]:
        sheet, root, out, work = self._p(self.sheet), self._p(self.root), self.out_dir(), self.work_dir()
        rows = self._p(self.rows)
        meas = ["measure", sheet, "--root", root, "--work", work, "--workers", str(self.workers.value())]
        if rows:
            meas += ["--rows", rows]
        ana = ["analyse", sheet, "--work", work, "--out", out, "--boot", str(self.boot.value())]
        if not self.figs.isChecked():
            ana.append("--no-figures")
        ext = ["extras", sheet, "--root", root, "--work", work, "--out", out]
        if what == "measure":
            return [meas]
        if what == "analyse":
            return [ana]
        return [meas, ana] + ([ext] if self.extras.isChecked() else [])

    def start(self, what: str) -> None:
        if self._proc is not None:
            self.say("A run is already in progress (press Stop first).", "warning")
            return
        sheet, root, out = self._p(self.sheet), self._p(self.root), self.out_dir()
        missing = [n for n, v in (("sheet", sheet), ("output folder", out)) if not v]
        if what != "analyse" and not root:
            missing.append("raw movie folder")
        if missing:
            self.say("Set the " + ", ".join(missing) + " first.", "warning")
            return
        if not os.path.exists(sheet):
            self.say(f"Sheet not found: {sheet}", "warning")
            return
        os.makedirs(self.work_dir(), exist_ok=True)
        os.makedirs(out, exist_ok=True)
        try:
            import pandas as pd

            self._n_rows = len(pd.read_csv(sheet)) if not self._p(self.rows) else len(self._p(self.rows).split(","))
        except Exception:
            self._n_rows = 0
        self._n_done = 0
        self._queue = self._commands(what)
        self._n_stages = len(self._queue)
        self.log.clear()
        self.progress.setValue(0)
        self._next()

    def _next(self) -> None:
        if not self._queue:
            self._proc = None
            self.progress.setValue(100)
            self.say("Finished. Press 'Load results' or pick a graph.", popup=True)
            self.load_results()
            self.show_graph()
            return
        args = self._queue.pop(0)
        self._stage = args[0]
        self._stage_i = self._n_stages - len(self._queue)
        proc = QProcess(self)
        env = QProcessEnvironment.systemEnvironment()
        env.insert("PYTHONPATH", _pkg_root() + os.pathsep + env.value("PYTHONPATH", ""))
        env.insert("PYTHONIOENCODING", "utf-8")
        env.insert("MPLBACKEND", "Agg")
        proc.setProcessEnvironment(env)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(self._read)
        proc.finished.connect(self._done)
        self._proc = proc
        self._append(f"=== {self._stage}: python -m phage_annotator.roi_pipeline " + " ".join(f'"{a}"' if " " in a else a for a in args))
        self.say(f"Running stage {self._stage_i}/{self._n_stages}: {self._stage} …")
        proc.start(sys.executable, ["-u", "-m", "phage_annotator.roi_pipeline"] + args)

    def _append(self, text: str) -> None:
        self.log.appendPlainText(text.rstrip())
        self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())

    def _read(self) -> None:
        if self._proc is None:
            return
        text = bytes(self._proc.readAllStandardOutput()).decode("utf-8", "replace")
        for line in text.splitlines():
            self._append(line)
            if self._stage == "measure" and re.match(r"^\d+: ", line):
                self._n_done += 1
        base = 100.0 * (self._stage_i - 1) / max(self._n_stages, 1)
        span = 100.0 / max(self._n_stages, 1)
        frac = (self._n_done / self._n_rows) if (self._stage == "measure" and self._n_rows) else 0.3
        self.progress.setValue(int(base + span * min(frac, 0.99)))
        if self._stage == "measure" and self._n_rows:
            self.say(f"measure: {self._n_done}/{self._n_rows} movies")

    def _done(self, code: int, _status: Any = None) -> None:
        self._read()
        if code != 0:
            self._append(f"=== {self._stage} stopped (exit code {code})")
            self.say(f"Stage '{self._stage}' stopped (exit code {code}); see the log.", "warning")
            self._proc, self._queue = None, []
            return
        self._next()

    def stop(self) -> None:
        self._queue = []
        if self._proc is not None:
            self._proc.kill()
            self._append("=== stopped by user (finished movies stay cached)")

    # ================================================================ results table
    def load_results(self) -> None:
        import pandas as pd

        p = os.path.join(self.out_dir(), "phage_roi_predictions.csv")
        if not os.path.exists(p):
            self.say("No predictions yet: run the analysis first.", "warning")
            return
        d = pd.read_csv(p)
        d["row"] = np.arange(len(d))
        fig_col = "prediction_figure" if "prediction_figure" in d.columns else ("evidence_png" if "evidence_png" in d.columns else None)
        d["_fig"] = d[fig_col] if fig_col else ""
        self._pred = d
        self.show_table()
        self.show_graph()
        n_ok = int(d["Density"].notna().sum()) if "Density" in d else len(d)
        self.say(f"{len(d)} movies loaded ({n_ok} with a prediction).")

    def _filtered(self):
        d = self._pred
        if d is None:
            return None
        k = self.filter.currentIndex()
        res = d["resolved"].fillna(False).astype(bool) if "resolved" in d else np.zeros(len(d), bool)
        if k == 1:
            return d[res]
        if k == 2:
            return d[~res & d["Density"].notna()]
        if k == 3:
            return d[d["qc_flags"].fillna("").astype(str).str.len() > 0]
        return d

    def show_table(self) -> None:
        d = self._filtered()
        if d is None:
            return
        rows, keys = [], []
        for _, r in d.iterrows():
            res = bool(r.get("resolved")) if r.get("resolved") == r.get("resolved") else False
            qc = str(r.get("qc_flags") or "") if r.get("qc_flags") == r.get("qc_flags") else ""
            dens = r.get("Density")
            rows.append([
                int(r.row), r.get("Nef (nM)"), r.get("Nef19 (nM)"), round(float(r.get("Time (Sec)", np.nan)) / 3600.0, 2),
                "resolved" if res else ("dense" if dens == dens else "not measured"),
                int(r.get("n_spots")) if r.get("n_spots") == r.get("n_spots") else "",
                round(float(r.get("Total Count")), 1) if r.get("Total Count") == r.get("Total Count") else "",
                round(float(dens), 2) if dens == dens else "",
                round(float(r.get("Density_err")), 2) if r.get("Density_err") == r.get("Density_err") else "",
                "hand count" if res else ("re-check" if qc else ""), qc,
                str(r.get("Date", "")), os.path.basename(str(r.get("Location", ""))),
            ])
            keys.append(int(r.row))
        self.table.set_rows(rows, keys)
        self.table.sortItems(0, Qt.AscendingOrder)

    def _selected_row(self) -> Optional[int]:
        keys = self.table.selected_keys()
        return keys[0] if keys else self._current_row

    def _rec(self, key: int):
        d = self._pred
        return None if d is None else d[d.row == key].iloc[0]

    def _figure_path(self, key: int) -> str:
        r = self._rec(key)
        rel = str(r["_fig"]) if r is not None and r["_fig"] == r["_fig"] and r["_fig"] else f"prediction_figures/row{key:03d}.png"
        return os.path.join(self.out_dir(), rel)

    def _on_select(self) -> None:
        key = self._selected_row()
        if key is None:
            return
        self._current_row = key
        p = self._figure_path(key)
        if os.path.exists(p):
            pix = QPixmap(p)
            self._show_pixmap(self.preview, pix)
        else:
            self.preview.setText(f"No prediction figure for row {key} ({p}).")

    @staticmethod
    def _show_pixmap(label: QLabel, pix: QPixmap) -> None:
        """Scale to the label width and let the label grow to the whole image (no cropping)."""
        sc = pix.scaledToWidth(max(300, label.width() - 8), Qt.SmoothTransformation)
        label.setMinimumHeight(sc.height() + 4)
        label.setPixmap(sc)

    def open_figure(self) -> None:
        key = self._selected_row()
        if key is None:
            self.say("Select a row first.", "warning")
            return
        p = self._figure_path(key)
        if os.path.exists(p):
            _open_path(p)
        else:
            self.say(f"Not found: {p}", "warning")

    # ================================================================ viewer
    @staticmethod
    def _units(ndim: int = 2) -> Dict[str, Any]:
        """``units=`` for a new layer: micrometres on the image axes (napari >= 0.6; all layers must agree)."""
        import inspect

        import napari

        if "units" not in inspect.signature(napari.layers.Points.__init__).parameters:
            return {}
        return {"units": ("pixel",) * (ndim - 2) + ("um", "um")}

    def _roi_vertices(self, r) -> np.ndarray:
        x, y, w, h = (float(r[k]) for k in ("roi_x", "roi_y", "roi_w", "roi_h"))
        if str(r.get("roi_shape", "square")).lower().startswith("c"):
            t = np.linspace(0, 2 * np.pi, 73)[:-1]
            return np.c_[y + h / 2 + h / 2 * np.sin(t), x + w / 2 + w / 2 * np.cos(t)]
        return np.array([[y, x], [y, x + w], [y + h, x + w], [y + h, x]])

    def _roi_contains(self, r, yx: np.ndarray) -> np.ndarray:
        x, y, w, h = (float(r[k]) for k in ("roi_x", "roi_y", "roi_w", "roi_h"))
        if not len(yx):
            return np.zeros(0, bool)
        if str(r.get("roi_shape", "square")).lower().startswith("c"):
            return ((yx[:, 1] - x - w / 2) / (w / 2)) ** 2 + ((yx[:, 0] - y - h / 2) / (h / 2)) ** 2 <= 1
        return (yx[:, 1] >= x) & (yx[:, 1] < x + w) & (yx[:, 0] >= y) & (yx[:, 0] < y + h)

    def show_in_viewer(self) -> None:
        key = self._selected_row()
        if key is None:
            self.say("Select a row first.", "warning")
            return
        r = self._rec(key)
        path = os.path.join(self._p(self.root), str(r["Location"]))
        if not os.path.exists(path):
            self.say(f"Raw movie not found: {path}", "warning")
            return
        import tifffile

        movie = tifffile.imread(path)
        name = f"row{key:03d} " + os.path.basename(path)
        lo, hi = (float(v) for v in np.percentile(movie[0], [1, 99.8]))
        hi = max(hi, lo + 1.0)  # flat image: napari needs increasing limits
        img = self.viewer.add_image(movie, name=name, colormap="gray", contrast_limits=(float(lo), float(hi)),
                                    scale=(1, PIXEL_UM, PIXEL_UM) if movie.ndim == 3 else (PIXEL_UM, PIXEL_UM),
                                    **self._units(movie.ndim))
        sc = (PIXEL_UM, PIXEL_UM)
        is_circle = str(r.get("roi_shape", "square")).lower().startswith("c")
        bx = np.array([[float(r["roi_y"]), float(r["roi_x"])],
                       [float(r["roi_y"]) + float(r["roi_h"]), float(r["roi_x"]) + float(r["roi_w"])]])
        roi_layer = self.viewer.add_shapes([bx], shape_type="ellipse" if is_circle else "rectangle", edge_color="yellow",
                                           face_color="transparent", edge_width=1.5, name=f"row{key:03d} ROI", scale=sc, **self._units())
        npz = os.path.join(self.work_dir(), "measure", f"{key:04d}.npz")
        if os.path.exists(npz):
            z = np.load(npz, allow_pickle=False)
            xy = z["spots_xy"].astype(float)
            yx = xy[:, ::-1] if len(xy) else np.zeros((0, 2))
            inside = self._roi_contains(r, yx)
            pin = self.viewer.add_points(yx[inside], name=f"row{key:03d} spots in ROI ({int(inside.sum())})", size=10,
                                   symbol="ring", face_color="transparent", border_color="cyan", scale=sc, **self._units())
            pout = self.viewer.add_points(yx[~inside], name=f"row{key:03d} spots outside ROI", size=8, symbol="ring",
                                   face_color="transparent", border_color="magenta", opacity=0.5, visible=False, scale=sc, **self._units())
        x, y, w, h = (float(r[k]) for k in ("roi_x", "roi_y", "roi_w", "roi_h"))
        try:  # fit the whole field, then zoom in so the ROI (plus a margin) fills the view
            self.viewer.reset_view()
            full = min(movie.shape[-2:])
            self.viewer.camera.zoom = self.viewer.camera.zoom * full / (max(w, h) * 1.6 + 40)
            self.viewer.camera.center = ((y + h / 2) * PIXEL_UM, (x + w / 2) * PIXEL_UM)
        except Exception:
            pass
        self.viewer.scale_bar.visible = True
        self.say(f"Row {key}: raw movie (µm scale), yellow = ROI, cyan = detected spots in the ROI. "
                 f"Prediction: {r.get('Total Count'):.1f} phage eq., {r.get('Density'):.2f} ± {r.get('Density_err'):.2f} µm⁻².")

    # ================================================================ hand counting
    def start_hand_count(self) -> None:
        key = self._selected_row()
        if key is None:
            self.say("Select a row (and press 'Show movie') first.", "warning")
            return
        lay = self.viewer.add_points(np.zeros((0, 2)), name=f"row{key:03d} hand count", size=10, symbol="cross",
                                     face_color="orange", border_color="orange", ndim=2, scale=(PIXEL_UM, PIXEL_UM), **self._units())
        lay.mode = "add"
        self.say(f"Click every phage inside the yellow ROI of row {key}, then press 'Save hand count'.")

    def save_hand_count(self) -> None:
        key = self._selected_row()
        name = f"row{key:03d} hand count" if key is not None else ""
        if key is None or name not in self.viewer.layers:
            self.say("No hand-count layer for the selected row.", "warning")
            return
        r = self._rec(key)
        pts = np.asarray(self.viewer.layers[name].data, float)[:, -2:]
        inside = self._roi_contains(r, pts)
        out = os.path.join(self.out_dir(), "hand_counts.csv")
        new = not os.path.exists(out)
        with open(out, "a", encoding="utf-8") as fh:
            if new:
                fh.write("row,Location,hand_count_in_roi,clicks_total,pipeline_spots_in_roi,pipeline_phage_eq,"
                         "pipeline_density_um2,saved_at,points_yx_px\n")
            fh.write(",".join([str(key), f'"{r["Location"]}"', str(int(inside.sum())), str(len(pts)),
                               str(r.get("n_spots", "")), f'{float(r.get("Total Count", np.nan)):.2f}',
                               f'{float(r.get("Density", np.nan)):.3f}', _dt.datetime.now().isoformat(timespec="seconds"),
                               '"' + json.dumps(np.round(pts[inside], 1).tolist()) + '"']) + "\n")
        self.say(f"Row {key}: {int(inside.sum())} phages counted by hand in the ROI (saved to hand_counts.csv; "
                 f"pipeline: {r.get('n_spots')} spots, {float(r.get('Total Count')):.1f} phage eq.).", popup=True)

    # ================================================================ graphs
    def show_graph(self) -> None:
        p = os.path.join(self.out_dir(), GRAPHS[self.graph.currentIndex()][1]) if self.out_dir() else ""
        if p and os.path.exists(p):
            pix = QPixmap(p)
            self._show_pixmap(self.graph_view, pix)
        else:
            self.graph_view.setText("This graph is made by the analyse stage (not found yet).")
