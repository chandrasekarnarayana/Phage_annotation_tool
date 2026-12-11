"""Sheet ROI panel: load predictions, show a movie with ROI and spots, save a hand count (no pipeline run)."""

from __future__ import annotations

import csv

import numpy as np
import pandas as pd
import tifffile


def _project(tmp_path):
    raw = tmp_path / "raw" / "day1"
    raw.mkdir(parents=True)
    movie = np.full((3, 64, 64), 110, np.uint16)
    tifffile.imwrite(raw / "m0.tif", movie)
    (tmp_path / "sheet").mkdir()
    sheet = pd.DataFrame({"Date": ["2020-11-03"], "Location": ["day1/m0.tif"], "Nef (nM)": [0.4], "Nef19 (nM)": [0.02],
                          "Time (Sec)": [0.0], "roi_x": [10], "roi_y": [20], "roi_w": [30], "roi_h": [30],
                          "roi_shape": ["square"]})
    sheet.to_csv(tmp_path / "sheet" / "s.csv", index=False)
    res = tmp_path / "results"
    (res / "work" / "measure").mkdir(parents=True)
    (res / "prediction_figures").mkdir()
    pred = sheet.assign(**{"Total Count": [5.0], "Density": [1.2], "Density_err": [0.3], "resolved": [True],
                           "n_spots": [2], "qc_flags": [""], "prediction_figure": ["prediction_figures/row000.png"]})
    pred.to_csv(res / "phage_roi_predictions.csv", index=False)
    # spots: two inside the ROI (x 15/25, y 25/40), one outside
    np.savez(res / "work" / "measure" / "0000.npz", spots_xy=np.array([[15, 25], [25, 40], [60, 5]], np.float32))
    return tmp_path


def test_sheet_roi_load_show_handcount(viewer, tmp_path):
    from napari_phage_annotator import SheetRoiWidget

    proj = _project(tmp_path)
    w = SheetRoiWidget(viewer)
    w.project.edit.setText(str(proj))
    w.fill_from_project()
    assert w.sheet.edit.text().endswith("s.csv") and w.root.edit.text().endswith("raw")
    assert w.table.rowCount() == 1
    w.table.selectRow(0)
    w.show_in_viewer()
    names = [l.name for l in viewer.layers]
    assert any(n.startswith("row000 spots in ROI (2)") for n in names)
    assert "row000 ROI" in names
    w.start_hand_count()
    viewer.layers["row000 hand count"].data = np.array([[25.0, 15.0], [40.0, 25.0], [5.0, 60.0]])
    w.save_hand_count()
    with open(proj / "results" / "hand_counts.csv", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["row"] == "0" and rows[0]["hand_count_in_roi"] == "2" and rows[0]["clicks_total"] == "3"


def test_sheet_roi_commands(viewer, tmp_path):
    from napari_phage_annotator import SheetRoiWidget

    w = SheetRoiWidget(viewer)
    w.sheet.edit.setText("s.csv"); w.root.edit.setText("raw"); w.out.edit.setText(str(tmp_path))
    w.figs.setChecked(False)
    cmds = w._commands("run")
    assert [c[0] for c in cmds] == ["measure", "analyse", "extras"]
    assert "--no-figures" in cmds[1] and cmds[0][cmds[0].index("--work") + 1].endswith("work")
