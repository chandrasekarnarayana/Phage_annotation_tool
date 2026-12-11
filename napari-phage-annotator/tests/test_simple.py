"""The short workflow uses real napari layers and the real U-Net worker."""

from types import SimpleNamespace

import numpy as np
import pytest

from napari_phage_annotator import SimpleAnnotatorWidget, _layers
from phage_annotator.core.annotation import keypoints_from_csv


def result(points=((10, 12), (25, 30))):
    return SimpleNamespace(points_xy=np.array(points, dtype=float).reshape(-1, 2),
                           count=2.4, roi=(32, 32, 30))


def test_predict_correct_undo_save_reload(viewer, tmp_path, monkeypatch):
    import napari_phage_annotator.widgets.simple as mod

    img = viewer.add_image(np.zeros((64, 64)), name="movie")
    w = SimpleAnnotatorWidget(viewer)
    w.default_roi()
    w.confirm_roi()
    w.edit("add")
    layer = _layers.get_annotation_layer(viewer, img)
    layer.add([40, 42])
    assert len(layer.data) == 1
    w.undo()
    assert len(layer.data) == 0
    w.redo()
    assert len(layer.data) == 1

    w._show_prediction(img, result(), "current", 0, 0)
    assert len(_layers.image_keypoints(viewer, img)) == 1  # predictions are separate
    w.use_predictions()
    assert len(layer.data) == 3
    assert list(layer.features["source"]) == ["manual", "unet", "unet"]
    assert layer.mode == "select"
    w.undo()
    assert len(layer.data) == 1
    w.redo()
    assert len(layer.data) == 3
    assert not w.use_btn.isEnabled()
    w._show_prediction(img, result(), "current", 0, 0)
    w.use_predictions()
    assert len(_layers.image_keypoints(viewer, img)) == 3  # repeated 2-D prediction must not duplicate points

    # Delete one predicted point, then undo and redo that correction.
    viewer.layers.selection.active = layer
    layer.selected_data = {1}
    w.delete_selected()
    assert len(layer.data) == 2
    w.undo()
    assert len(layer.data) == 3
    w.redo()
    assert len(layer.data) == 2

    # Moving a point on the napari canvas also has an undo state.
    layer._move({0}, np.array([45, 47]))
    moved = layer.data.copy()
    w.undo()
    assert not np.array_equal(layer.data, moved)
    w.redo()
    np.testing.assert_array_equal(layer.data, moved)

    w.edit("add")
    layer.add([50, 51])
    assert layer.features.iloc[-1]["source"] == "manual"
    assert len(set(layer.features["annotation_id"])) == 3
    w.undo()

    path = tmp_path / "annotations.csv"
    monkeypatch.setattr(mod, "ask_save", lambda *a, **k: str(path))
    w.save_annotations()
    points = keypoints_from_csv(path)
    assert len(points) == 2 and {p.source for p in points} == {"manual", "unet"}
    assert all(p.annotation_id for p in points)
    np.testing.assert_allclose([[p.y, p.x] for p in points], layer.data)

    img2 = viewer.add_image(np.zeros((64, 64)), name="second")
    monkeypatch.setattr(mod, "ask_open", lambda *a, **k: [str(path)])
    w.load_annotations()
    assert len(_layers.image_keypoints(viewer, img2)) == 2
    w.load_annotations()
    assert len(_layers.image_keypoints(viewer, img2)) == 2
    assert all(p.image_name == "second" for p in _layers.image_keypoints(viewer, img2))


def test_movie_scope_and_repeat_prediction_preserve_manual_points(viewer):
    img = viewer.add_image(np.zeros((4, 64, 64)), name="time", axis_labels=("t", "y", "x"))
    w = SimpleAnnotatorWidget(viewer)
    w.default_roi()
    w.confirm_roi()
    assert w._scope() == "all"
    w.edit("add")
    layer = _layers.get_annotation_layer(viewer, img, "all")
    layer.add([12, 10])  # one manual point overlaps a prediction
    w._show_prediction(img, result(), "all", 0, 0)
    w.use_predictions()
    assert len(layer.data) == 2
    assert all(p.t == -1 and p.z == -1 for p in _layers.image_keypoints(viewer, img))
    w._show_prediction(img, result(), "all", 0, 0)
    w.use_predictions()
    assert len(layer.data) == 2

    depth = viewer.add_image(np.zeros((5, 64, 64)), name="depth", axis_labels=("z", "y", "x"),
                             metadata={"phage_has_z": True})
    assert w.image() is depth and w._scope() == "current"
    w.default_roi()
    w.confirm_roi()
    viewer.dims.set_point(0, 3)
    w._show_prediction(depth, result(), "current", 0, 3)
    w.use_predictions()
    assert {p.z for p in _layers.image_keypoints(viewer, depth)} == {3}
    assert len(_layers.image_keypoints(viewer, img)) == 2
    assert w._roi_layer(depth).ndim == 2
    assert w._confirmed_roi(depth) is not None


def test_prediction_worker_uses_real_model(viewer, tmp_path, monkeypatch, wait):
    torch = pytest.importorskip("torch")
    from phage_annotator.unet.model import UNetConfig, UNetCounter, build_unet
    import napari_phage_annotator.widgets.simple as mod

    cfg = UNetConfig(mode="2.5d", features=4)
    net = build_unet(cfg)
    with torch.no_grad():
        for p in net.parameters():
            p.zero_()
        net.head.bias.fill_(0.5)
    path = UNetCounter(config=cfg, state_dict=net.state_dict()).save(tmp_path / "tiny.pt")
    monkeypatch.setattr(mod, "default_unet_path", lambda: path)
    img = viewer.add_image(np.random.default_rng(42).random((3, 64, 64)), name="real")
    w = SimpleAnnotatorWidget(viewer)
    assert w.model_choice.currentData() == "dino_mlp"
    w.model_choice.setCurrentIndex(1)
    w.default_roi()
    w.confirm_roi()
    w.predict()
    assert not w.predict_btn.isEnabled()
    wait(w)
    assert w.predict_btn.isEnabled()
    pred = w._prediction_layer(img)
    assert pred is not None and pred.metadata["count"] > 0
    assert pred.ndim == 2 and not pred.editable
    assert not _layers.image_keypoints(viewer, img)


def test_worker_failure_recovers_and_keeps_annotations(viewer, monkeypatch, wait):
    import napari_phage_annotator.widgets.simple as mod

    img = viewer.add_image(np.ones((64, 64)), name="image")
    w = SimpleAnnotatorWidget(viewer)
    w.model_choice.setCurrentIndex(1)
    w.default_roi()
    w.confirm_roi()
    w.edit("add")
    layer = _layers.get_annotation_layer(viewer, img)
    layer.add([12, 10])
    monkeypatch.setattr(mod, "default_unet_path", lambda: "missing.pt")
    w.predict()
    wait(w)
    assert w.predict_btn.isEnabled() and not w._busy
    assert "failed" in w.status.text()
    assert len(layer.data) == 1


def test_folder_workflow_restores_predictions_keeps_corrections_and_exports(viewer, tmp_path, monkeypatch, wait):
    import tifffile
    import napari_phage_annotator.widgets.simple as mod
    from napari_phage_annotator._simple_workflow import export_results
    from test_kinetics import _tiny_unet

    model = _tiny_unet(tmp_path/"small.pt")
    monkeypatch.setattr(mod, "default_unet_path", lambda: model)
    for i in range(3):
        tifffile.imwrite(tmp_path/f"movie_2022-06-22_10h0{i}.tif",
                         np.random.default_rng(i).random((3, 64, 64)).astype(np.float32),
                         imagej=True, metadata={"axes": "TYX"})
    w = SimpleAnnotatorWidget(viewer)
    w.load_source(tmp_path)
    w.model_choice.setCurrentIndex(1)
    assert len(w._folder.files) == 3
    assert len(_layers.image_layers(viewer)) == 1  # lazy folder browsing
    assert not w.predict_btn.isEnabled()
    w.default_roi()
    w.confirm_roi()
    w.edit("add")
    img = w.image()
    ann = _layers.get_annotation_layer(viewer, img, "all")
    ann.add([20, 20])
    w.review_annotations()
    assert w._folder.rows()[0]["count"] == 1
    w.process_folder()
    wait(w)
    rows = w._folder.rows()
    assert len(rows) == 3 and all(r["count"] != "" for r in rows)
    assert rows[0]["method"] == "reviewed annotations" and rows[0]["count"] == 1
    assert (tmp_path/"phage_results"/"folder_graph.png").exists()
    w.file_list.setCurrentIndex(1)
    assert len(_layers.image_layers(viewer)) == 1
    assert w._prediction_layer(w.image()) is not None
    assert w._confirmed_roi(w.image()) is not None
    w.file_list.setCurrentIndex(0)
    assert len(_layers.image_keypoints(viewer, w.image())) == 1
    w.save_session()
    export_results(list(w._folders.values()), tmp_path/"export")
    assert (tmp_path/"export"/"project.json").exists()
    assert (tmp_path/"export"/"folder_graph.svg").exists()
    # A changed ROI invalidates previously computed results, without deleting annotations.
    roi_layer = w._roi_layer(w.image())
    roi_layer.data = [np.array([[10,10],[10,40],[40,40],[40,10]])]
    assert not w.predict_btn.isEnabled()
    w.confirm_roi()
    assert all(r["count"] == "" for r in w._folder.rows())
    assert len(_layers.image_keypoints(viewer, w.image())) == 1


def test_legacy_prediction_csv_can_be_reviewed_and_graphed_without_model(viewer, tmp_path, monkeypatch):
    import tifffile
    import napari_phage_annotator.widgets.simple as mod

    tifffile.imwrite(tmp_path/"image.tif", np.ones((64, 64), np.uint16))
    predictions = tmp_path/"predictions"
    predictions.mkdir()
    (predictions/"image.csv").write_text("x px,y px\n20,20\n50,50\n")
    w = SimpleAnnotatorWidget(viewer)
    w.load_source(tmp_path)
    assert w._prediction_layer(w.image()).metadata["legacy"]
    assert "unknown" in w.prediction_count.text()
    layer = w._roi_layer(w.image())
    layer.add(np.array([[10,10],[10,30],[30,30],[30,10]]), shape_type="rectangle")
    w.confirm_roi()
    w.use_predictions()
    assert len(_layers.image_keypoints(viewer, w.image())) == 1
    w.review_annotations()
    monkeypatch.setattr(mod, "default_unet_path", lambda: None)
    w.process_folder()
    assert w._folder.rows()[0]["method"] == "reviewed annotations"
    assert w._folder.rows()[0]["count"] == 1
    assert (tmp_path/"phage_results"/"folder_graph.png").exists()
