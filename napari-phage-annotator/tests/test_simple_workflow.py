"""Folder/ROI persistence and graph invariants independent of a live viewer."""

import copy
import json
from types import SimpleNamespace

import numpy as np
import pytest
import tifffile

from napari_phage_annotator._simple_workflow import (
    FolderSession, binding_report, export_results, predict_roi, roi_mask, signature,
)


def roi(shape=(64, 64)):
    return {"image_shape": list(shape), "shape_type": "rectangle",
            "vertices": [[10, 10], [10, 30], [30, 30], [30, 10]]}


class Predictor:
    model = SimpleNamespace(peak_threshold=0.1)

    def __init__(self):
        self.calls = 0

    def count_movie(self, stack, **kwargs):
        self.calls += 1
        density = np.zeros(stack.shape[-2:], np.float32)
        density[20, 20], density[40, 40] = 2, 100  # strong distractor outside imposed ROI
        return SimpleNamespace(density=density, info={}, count=102, points_xy=np.array([[40, 40]]))


def test_imposed_roi_controls_count_positions_and_exact_area():
    from napari_phage_annotator._simple_workflow import roi_key
    shifted = copy.deepcopy(roi())
    shifted["vertices"] = shifted["vertices"][2:]+shifted["vertices"][:2]
    assert roi_key(shifted) == roi_key(roi())
    shifted["vertices"].reverse()
    assert roi_key(shifted) == roi_key(roi())
    result = predict_roi(Predictor(), np.ones((3, 64, 64)), roi())
    assert result.count == 2
    np.testing.assert_array_equal(result.points_xy, [[20, 20]])
    assert result.info["area_px"] == roi_mask(roi(), (64, 64)).sum()
    bad = roi()
    bad["vertices"][0] = [-10, -10]
    with pytest.raises(ValueError, match="inside"):
        roi_mask(bad, (64, 64))
    with pytest.raises(ValueError, match="image is"):
        roi_mask(roi(), (32, 32))


def test_folder_resume_review_save_and_export(tmp_path):
    files = []
    for i in range(3):
        p = tmp_path/f"movie_2022-06-22_10h0{i}.tif"
        tifffile.imwrite(p, np.ones((64, 64), np.uint16))
        files.append(str(p))
    session = FolderSession(tmp_path, files)
    session.roi = roi()
    predictor = Predictor()
    session.process(predictor, "weights-a", lambda *_: None, lambda: predictor.calls >= 1)
    assert predictor.calls == 1
    # Cancellation does not publish an in-flight result as complete.
    assert sum(r["count"] != "" for r in session.rows()) == 0
    session.process(predictor, "weights-a", lambda *_: None, lambda: False)
    assert sum(r["count"] != "" for r in session.rows()) == 3
    again = FolderSession(tmp_path)
    assert len(again.files) == 3
    before = predictor.calls
    again.process(predictor, "weights-a", lambda *_: None, lambda: False)
    assert predictor.calls == before
    again.process(predictor, "weights-b", lambda *_: None, lambda: False)
    assert predictor.calls == before + 3
    again.review(files[0], [])  # explicitly reviewed empty image must be saved as zero
    assert again.rows()[0]["count"] == 0
    assert again.rows()[0]["method"] == "reviewed annotations"
    out = tmp_path/"export"
    export_results([again], out)
    assert (out/"folder_graph.png").stat().st_size > 1000
    assert (out/"folder_graph.svg").exists()
    project = json.loads((out/"project.json").read_text())
    copied = out/project["sessions"][0]
    restored = FolderSession(tmp_path, session_file=copied)
    assert restored.rows()[0]["count"] == 0
    changed = copy.deepcopy(restored.roi)
    changed["vertices"][1][1] = 35
    restored.roi = changed
    assert all(r["count"] == "" for r in restored.rows())


def test_wrong_sized_images_report_errors_and_do_not_reuse_stale_files(tmp_path):
    good, bad = tmp_path/"good.tif", tmp_path/"bad.tif"
    tifffile.imwrite(good, np.ones((64, 64), np.uint16))
    tifffile.imwrite(bad, np.ones((32, 32), np.uint16))
    session = FolderSession(tmp_path, [good, bad])
    session.roi = roi()
    session.process(Predictor(), "weights", lambda *_: None, lambda: False)
    rows = session.rows()
    assert rows[0]["count"] == 2
    assert rows[1]["count"] == "" and "image is" in rows[1]["error"]
    tifffile.imwrite(good, np.ones((65, 65), np.uint16))
    assert not session.valid_prediction(good)


def test_binding_graph_requires_concentrations_and_matched_controls(tmp_path):
    with pytest.raises(ValueError, match="matched"):
        binding_report([])
    sessions = []
    for ci, (conc, antigen) in enumerate(((21.5, 0.1), (215, 0.1), (21.5, 0), (215, 0))):
        folder = tmp_path/str(ci)
        folder.mkdir()
        files = []
        for i in range(3):
            p = folder/f"movie_2022-06-22_10h0{i}.tif"
            tifffile.imwrite(p, np.ones((64, 64), np.uint16))
            files.append(str(p))
        s = FolderSession(folder, files)
        s.roi = roi()
        s.condition = {"antigen": "Nef", "antigen_nM": antigen, "antibody": "Nef19",
                       "antibody_nM": conc/1000, "label": "Rho", "first_delay_s": 60}
        s.process(Predictor(), "weights", lambda *_: None, lambda: False)
        sessions.append(s)
    rep = binding_report(sessions)
    assert rep.pairing == {0: 2, 1: 3}
    assert rep.specific[0]["c_M"] == pytest.approx(4.3e-12)
    np.testing.assert_allclose(rep.series(0)["rho"], 2/(441*0.069**2))
    assert rep.systems["Nef–Nef19"]["n"] == 6
    from matplotlib.figure import Figure
    from phage_annotator.analysis.binding_kinetics import plot_report
    linear = plot_report(rep, Figure(), log_x=False, log_y=False)
    assert all(ax.get_xscale() == ax.get_yscale() == "linear" for ax in linear.axes)
    # Control subtraction here is exactly zero; linear plots must retain it.
    assert any(np.any(np.asarray(line.get_ydata()) == 0) for line in linear.axes[1].lines)
    export_results(sessions, tmp_path/"combined")
    assert (tmp_path/"combined"/"binding_graph.png").exists()
    assert (tmp_path/"combined"/"binding"/"kinetic_fits.csv").exists()
    sessions[-1].records.clear()
    with pytest.raises(ValueError, match="two timed images"):
        binding_report(sessions)


def test_dino_uses_raw_intensities_and_exact_roi_and_retains_model_history(tmp_path):
    from napari_phage_annotator._models import DinoROIPredictor
    predictor = DinoROIPredictor.__new__(DinoROIPredictor)
    def score(mean, stack, region):
        assert mean.max() == 100  # percentile normalization is only for U-Net
        return np.array([[20,20],[25,25],[40,40]]), np.array([.95,.2,.99]), None
    predictor.picker = SimpleNamespace(threshold=.9, score_image=score)
    result = predict_roi(predictor, np.full((2,64,64),100), roi())
    assert result.count == 1 and result.info["model_kind"] == "dino_mlp"
    np.testing.assert_array_equal(result.points_xy, [[20,20]])
    image = tmp_path/"movie.tif"
    tifffile.imwrite(image, np.full((64,64),100,np.uint16))
    s = FolderSession(tmp_path,[image]); s.roi = roi()
    s.process(predictor,"dino-weights",lambda *_:None,lambda:False)
    s.process(Predictor(),"unet-weights",lambda *_:None,lambda:False)
    assert s.rows()[0]["count"] == 2
    s.select_model("dino_mlp")
    assert s.rows()[0]["count"] == 1 and s.valid_prediction(image,"dino-weights")
    assert s.rows()[0]["validity"] == "not independently validated"
    s.log_x = s.log_y = True; s.save()
    loaded = FolderSession(tmp_path)
    assert loaded.model_kind == "dino_mlp" and loaded.log_x and loaded.log_y
    export_results([loaded],tmp_path/"shared",log_x=True,log_y=True)
    assert json.loads((tmp_path/"shared/project.json").read_text())["log_x"]
