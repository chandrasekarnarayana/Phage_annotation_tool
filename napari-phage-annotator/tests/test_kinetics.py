"""Kinetics panel: folders with antigen/antibody details -> U-Net counts -> fits and graphs."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
import tifffile


def _tiny_unet(path: Path) -> Path:
    torch = pytest.importorskip("torch")
    from phage_annotator.unet.model import UNetConfig, UNetCounter, build_unet

    cfg = UNetConfig(mode="2.5d", features=4)
    net = build_unet(cfg)
    with torch.no_grad():  # density = mean image intensity -> brighter movies count more
        for p in net.parameters():
            p.zero_()
        net.head.bias.fill_(0.5)
    return UNetCounter(config=cfg, state_dict=net.state_dict()).save(path)


def _movies(folder: Path, n: int, level: float, day: str = "2022-06-22") -> None:
    folder.mkdir(parents=True)
    rng = np.random.default_rng(int(level * 10))
    for i in range(n):
        data = (rng.random((20, 96, 96)) * 100 + 300).astype(np.uint16)
        tifffile.imwrite(folder / f"Phage-Nef19_Rho_100nm_200ms_{day}_{10 + i:02d}h00.tif", data)


def test_guess_condition_from_folder_names():
    from napari_phage_annotator.widgets.kinetics import guess_condition

    g = guess_condition("D:/Jim/2022-06-22/Nef0.1nM/Nef19_Rho_21.5pM")
    assert g["antigen"] == "Nef" and g["antigen_nM"] == pytest.approx(0.1)
    assert g["antibody"] == "Nef19" and g["antibody_nM"] == pytest.approx(0.0215) and g["label"] == "Rho"
    g = guess_condition("D:/Jim/2022-06-28/CD16_0.0nM/C28_D488_210pM")
    assert g["antigen"] == "CD16" and g["antigen_nM"] == 0.0 and g["antibody_nM"] == pytest.approx(0.21)
    assert g["label"] == "D488"


def test_kinetics_panel_counts_folders_and_fits(viewer, tmp_path, wait):
    from phage_annotator.analysis.binding_kinetics import Condition
    from napari_phage_annotator.widgets.kinetics import KineticsWidget

    model = _tiny_unet(tmp_path / "unet.pt")
    _movies(tmp_path / "pos", 4, 1.0)
    _movies(tmp_path / "neg", 3, 0.5, day="2022-06-23")
    w = KineticsWidget(viewer)
    w.counter_kind.setCurrentIndex(0)
    w.model_path.edit.setText(str(model))
    w.device.setCurrentText("cpu")
    w.radius.setValue(40)
    w.add_condition(Condition(folder=str(tmp_path / "pos"), antigen="Nef", antigen_nM=0.1, antibody="Nef19",
                              antibody_nM=0.0215, label="Rho"))
    w.add_condition(Condition(folder=str(tmp_path / "neg"), antigen="Nef", antigen_nM=0.0, antibody="Nef19",
                              antibody_nM=0.0215, label="Rho"))
    conds = w.conditions()
    assert [c.is_control for c in conds] == [False, True]
    assert w.table.item(0, 9).text() == "4"
    w.run()
    wait(w)
    assert len(w._results) == 7 and not any(r.error for r in w._results)
    assert all(r.count > 0 and r.time_source == "filename" for r in w._results)
    assert w.movies.rowCount() == 7 and w.fits.rowCount() == 1
    assert w._report.pairing == {0: 1}
    assert len(w.plot.figure.axes) == 2
    # edit a concentration and refit without recounting
    w.table.item(0, 4).setText("0.215")
    w.refit()
    assert w._report.specific[0]["c_M"] == pytest.approx(0.2 * 0.215e-9)
    w.movies.selectRow(0)
    n = len(viewer.layers)
    w.show_selected()
    assert len(viewer.layers) >= n + 2  # movie + ROI (+ predicted points when any)
    # predictions are recomputed on demand when they were not kept (e.g. results reloaded from disk)
    w._points.clear()
    w.show_selected()
    assert w.movies.selected_keys()[0] in w._points
