"""End-to-end checks of every panel on synthetic data."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from phage_annotator.core.annotation import Keypoint


def _press(viewer, key):
    viewer.window._qt_viewer.canvas._key_map_handler.press_key(key)
    viewer.window._qt_viewer.canvas._key_map_handler.release_key(key)


# ------------------------------------------------------------------- assist
def test_assist_suggest_accept_reject_undo(viewer, timelapse):
    from napari_phage_annotator import AssistWidget, _layers
    from napari_phage_annotator._session import get_session

    w = AssistWidget(viewer)
    w.suggest_current()
    sug = _layers.get_suggestion_layer(viewer, timelapse, create=False)
    n0 = len(sug.data)
    assert n0 > 20 and len(w._queue) == n0

    w.accept_focused()
    ann = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    assert len(ann.data) == 1 and ann.features.iloc[0]["source"] == "assist"
    assert len(sug.data) == n0 - 1
    w.reject_focused()
    assert len(sug.data) == n0 - 2
    s = get_session(viewer)
    assert [d for _, d in s.decisions] == [True, False]

    s.undo()  # undo reject
    assert len(sug.data) == n0 - 1
    s.undo()  # undo accept
    assert len(sug.data) == n0 and len(ann.data) == 0
    s.redo()
    assert len(ann.data) == 1


def test_review_keys_take_precedence_on_suggestion_layer(viewer, timelapse):
    from napari_phage_annotator import AssistWidget, _layers

    w = AssistWidget(viewer)
    w.suggest_current()
    sug = _layers.get_suggestion_layer(viewer, timelapse, create=False)
    viewer.layers.selection.active = sug
    n0 = len(sug.data)
    first = w._focus
    _press(viewer, "n")
    assert w._focus == first + 1
    _press(viewer, "p")
    assert w._focus == first
    _press(viewer, "a")  # napari's Points 'select all' must not win
    assert len(sug.data) == n0 - 1
    _press(viewer, "r")
    assert len(sug.data) == n0 - 2


def test_batch_actions_ranker_and_offset(viewer, timelapse):
    from napari_phage_annotator import AssistWidget, _layers
    from napari_phage_annotator._session import get_session

    w = AssistWidget(viewer)
    w.suggest_current()
    sug = _layers.get_suggestion_layer(viewer, timelapse, create=False)
    # Decisions: accept the top half, reject the bottom 8.
    rows = sorted(range(len(sug.data)), key=lambda i: -float(sug.features.iloc[i]["score"]))
    w.accept_rows(rows[:8])
    remaining = sorted(range(len(sug.data)), key=lambda i: float(sug.features.iloc[i]["score"]))
    w.reject_rows(remaining[:8])
    w.train_ranker()
    s = get_session(viewer)
    assert s.ranker_trained and s.ranker.trained_samples == 16
    assert not sug.features["p_accept"].isna().any()
    w.show_calibration()

    before = np.asarray(sug.data).copy()
    w.bc_n.setValue(3)
    w.bc_dx.setValue(1.5)
    w.batch_correct()
    moved = np.any(np.asarray(sug.data) != before, axis=1).sum()
    assert moved == 3

    n = len(sug.data)
    green = w._green_rows()
    w.accept_rows(green)
    assert len(sug.data) == n - len(green)
    w.reject_rows(w._visible_rows())
    w.clear()
    assert len(sug.data) == 0


def test_accept_in_roi_and_strategies(viewer, timelapse):
    from napari_phage_annotator import AssistWidget, _layers

    roi = _layers.get_roi_layer(viewer, timelapse)
    roi.add(_layers.rect_to_shape((0, 0, 128, 128)), shape_type="rectangle")
    w = AssistWidget(viewer)
    for strategy in ("raw", "corrected", "mean_projection", "max_projection", "evidence_consensus", "evidence_contradiction"):
        w.strategy.setCurrentText(strategy)
        w.replace.setChecked(True)
        w.suggest_current()
    w.strategy.setCurrentText("raw")
    w.suggest_current()
    sug = _layers.get_suggestion_layer(viewer, timelapse, create=False)
    rows = w._roi_rows()
    assert rows and all(sug.data[i][-1] <= 128 and sug.data[i][-2] <= 128 for i in rows)
    w.use_roi.setChecked(True)
    w.suggest_current()
    assert all(p[-1] <= 129 and p[-2] <= 129 for p in sug.data)


def test_suggest_all_and_propagate(viewer, timelapse, wait):
    from napari_phage_annotator import AssistWidget, _layers

    w = AssistWidget(viewer)
    w.suggest_all()
    wait(w)
    sug = _layers.get_suggestion_layer(viewer, timelapse, create=False)
    frames = set(np.round(np.asarray(sug.data)[:, 0]).astype(int))
    assert len(frames) == timelapse.data.shape[0]
    w.clear()
    viewer.dims.set_point(0, 9)
    w.prop_scope.setCurrentIndex(0)
    w.propagate()
    wait(w)
    frames = set(np.round(np.asarray(sug.data)[:, 0]).astype(int))
    assert frames == {10, 11}


# ----------------------------------------------------------------- annotate
def test_annotate_metadata_snap_delete(viewer, timelapse):
    from napari_phage_annotator import AnnotateWidget, _layers

    w = AnnotateWidget(viewer)
    w.scope_combo.setCurrentIndex(0)
    w._start_annotating()
    layer = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    assert layer.mode == "add"
    # Place a point 2 px off a bright spot, then snap.
    frame = _layers.current_plane(viewer, timelapse)
    y, x = np.unravel_index(int(np.argmax(frame)), frame.shape)
    t, _z = _layers.current_tz(viewer, timelapse)
    layer.add([[t, y + 2, x - 2]])
    assert w.table.rowCount() == 1
    layer.selected_data = {0}
    w.snap_selected()
    p = np.asarray(layer.data)[0]
    assert abs(p[-2] - y) <= 1.5 and abs(p[-1] - x) <= 1.5

    w.ed_review.setCurrentText("approved")
    w.ed_notes.setText("checked")
    w._apply_metadata()
    assert layer.features.iloc[0]["review_state"] == "approved"
    assert layer.features.iloc[0]["notes"] == "checked"
    w._delete_selected()
    assert len(layer.data) == 0
    w.undo()
    assert len(layer.data) == 1

    w.jump_t.setValue(7)
    w._jump_axis("t")
    assert _layers.current_tz(viewer, timelapse)[0] == 7


# ------------------------------------------------------------------- review
def test_review_mark_assign_filter_analytics(viewer, timelapse):
    from napari_phage_annotator import ReviewWidget, _layers

    _layers.keypoints_to_layers(viewer, timelapse, [Keypoint(0, "x", t=0, z=0, y=10 + i, x=10, label="phage") for i in range(4)])
    layer = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    w = ReviewWidget(viewer)
    layer.selected_data = {0, 1}
    w.mark("approved")
    assert list(layer.features["review_state"][:2]) == ["approved", "approved"]
    w.filter.setCurrentText("Needs Review")
    assert w.table.rowCount() == 2
    w.session.current_user = "bob"
    layer.selected_data = {3}
    w._update("assignee", "bob", "annotations_assigned")
    w.filter.setCurrentText("My Queue")
    assert w.table.rowCount() == 1
    w.update_analytics()
    assert "Reviewer Analytics" in w.analytics.toPlainText()


# ----------------------------------------------------------------------- QC
def test_qc_validate_jump_export(viewer, timelapse, tmp_path, monkeypatch):
    from napari_phage_annotator import QCWidget, _layers
    import napari_phage_annotator.widgets.qc as qcmod

    kps = [Keypoint(0, "x", t=0, z=0, y=50, x=50, label="phage"),
           Keypoint(0, "x", t=0, z=0, y=50.5, x=50.5, label="phage"),  # duplicate
           Keypoint(0, "x", t=0, z=0, y=80, x=80, label="mystery")]   # not in taxonomy
    _layers.keypoints_to_layers(viewer, timelapse, kps)
    w = QCWidget(viewer)
    w.validate()
    types = {i.issue_type for i in w.session.qc_issues}
    assert "duplicate" in types and "missing_label" in types
    assert w.session.qc_blocked_ids
    w.next_issue()
    for kind in ("csv", "json", "html"):
        out = tmp_path / f"qc.{kind}"
        monkeypatch.setattr(qcmod, "ask_save", lambda *a, _o=out, **k: str(_o))
        w.export(kind)
        assert out.exists() and out.stat().st_size > 0


# ---------------------------------------------------------------------- ROI
def test_roi_tools(viewer, timelapse, tmp_path, monkeypatch, wait):
    from napari_phage_annotator import RoiWidget, _layers
    import napari_phage_annotator.widgets.roi as roimod

    second = viewer.add_image(np.asarray(timelapse.data), name="second", axis_labels=("t", "y", "x"))
    viewer.layers.selection.active = timelapse
    w = RoiWidget(viewer)
    w.auto_shape.setCurrentText("box")
    w.auto_w.setValue(64)
    w.auto_h.setValue(64)
    w.auto_roi()
    geom = _layers.roi_geometry(viewer, timelapse)
    assert geom is not None and geom["rect"][2] > 10
    w.measure()
    assert w.results.rowCount() == 1
    w.bleach_fit()
    wait(w)
    assert "Bleaching fit" in w.status.text() or "fit" in w.status.text().lower()
    w.line_profiles()
    w.copy_to_all()
    assert _layers.get_roi_layer(viewer, second, create=False) is not None
    viewer.layers.selection.active = timelapse
    w.per_file_table()
    assert w.per_file.rowCount() == 2

    out = tmp_path / "rois.json"
    monkeypatch.setattr(roimod, "ask_save", lambda *a, **k: str(out))
    w.save_rois()
    monkeypatch.setattr(roimod, "ask_open", lambda *a, **k: [str(out)])
    w.clear_roi()
    w.load_rois()
    assert len(_layers.get_roi_layer(viewer, timelapse, create=False).data) == 1


# ---------------------------------------------------------------- threshold
def test_threshold_and_particles(viewer, timelapse, wait):
    from napari_phage_annotator import ThresholdWidget, _layers

    w = ThresholdWidget(viewer)
    w.method.setCurrentText("Otsu")
    w.preview()
    assert f"{timelapse.name} mask" in viewer.layers
    w.p_all.setChecked(False)
    w.analyze()
    assert w.table.rowCount() > 10
    w.to_annotations()
    ann = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    assert len(ann.data) == w.table.rowCount()
    w.apply_all()
    wait(w)
    assert viewer.layers[f"{timelapse.name} mask"].data.shape == timelapse.data.shape


# --------------------------------------------------------------------- view
def test_view_projections_and_orthoview(viewer, timelapse):
    from napari_phage_annotator import ViewWidget

    w = ViewWidget(viewer)
    w.mean_std_panels()
    assert f"{timelapse.name} mean(t)" in viewer.layers and viewer.grid.enabled
    zstack = viewer.add_image(np.random.rand(8, 32, 40).astype(np.float32), name="zs", axis_labels=("z", "y", "x"))
    viewer.layers.selection.active = zstack
    w.orthoview()
    assert viewer.layers["zs XZ"].data.shape == (32, 8, 40)
    w.remove_reslices()
    assert "zs XZ" not in viewer.layers


# --------------------------------------------------------------------- SMLM
def test_smlm_internal(viewer, smlm_movie, wait, tmp_path, monkeypatch):
    from napari_phage_annotator import SmlmWidget, _layers
    import napari_phage_annotator.widgets.smlm as smlmmod

    w = SmlmWidget(viewer)
    w.use_roi.setChecked(False)
    w.min_ph.setValue(10)
    w.run()
    wait(w)
    assert w._last is not None and len(w._last["locs"]) > 20
    assert f"{smlm_movie.name} localizations" in viewer.layers
    sr = viewer.layers[f"{smlm_movie.name} SR (ThunderSTORM)"]
    assert sr.data.shape == (128 * w.upsample.value(), 128 * w.upsample.value())
    out = tmp_path / "locs.csv"
    monkeypatch.setattr(smlmmod, "ask_save", lambda *a, **k: str(out))
    w.export_csv()
    header = out.read_text().splitlines()[0]
    assert "x [nm]" in header and "frame" in header
    w.to_annotations()
    assert len(_layers.get_annotation_layer(viewer, smlm_movie, "current", create=False).data) == len(w._last["locs"])
    w.rerun()
    wait(w)


# ------------------------------------------------------------------ project
def test_project_roundtrip_and_qt_app_compat(viewer, timelapse, tmp_path, monkeypatch):
    from napari_phage_annotator import ProjectWidget, _layers
    from napari_phage_annotator._reader import read_project
    import napari_phage_annotator.widgets.project as projmod
    from phage_annotator.io.projects.base import load_project

    _layers.keypoints_to_layers(viewer, timelapse, [Keypoint(0, "x", t=4, z=0, y=12, x=34, label="phage"),
                                                     Keypoint(0, "x", t=-1, z=-1, y=1, x=2, label="artifact")])
    _layers.get_roi_layer(viewer, timelapse).add(_layers.rect_to_shape((10, 20, 30, 40)), shape_type="rectangle")
    proj = tmp_path / "p.phageproj"
    monkeypatch.setattr(projmod, "ask_save", lambda *a, **k: str(proj))
    w = ProjectWidget(viewer)
    w.save_project()
    assert proj.exists()

    images, settings, ann_map, roi_map, *_ = load_project(proj)  # the Qt app's loader
    assert len(images) == 1 and settings["saved_by"] == "napari-phage-annotator"
    assert roi_map[0][0]["type"] == "box"

    layers = read_project(str(proj))
    kinds = [k for _d, _m, k in layers]
    assert kinds.count("image") == 1 and kinds.count("points") == 2 and kinds.count("shapes") == 1
    pts = [d for d, m, k in layers if k == "points" and m["metadata"]["phage_scope"] == "current"][0]
    assert pts.shape == (1, 3) and tuple(pts[0]) == (4.0, 12.0, 34.0)


def test_export_standard_formats(viewer, timelapse, tmp_path, monkeypatch):
    from napari_phage_annotator import ProjectWidget, _layers
    import napari_phage_annotator.widgets.project as projmod

    _layers.keypoints_to_layers(viewer, timelapse, [Keypoint(0, "x", t=1, z=0, y=3, x=4, label="phage")])
    w = ProjectWidget(viewer)
    for fmt, name in (("canonical CSV", "c.csv"), ("canonical JSON", "c.json"), ("COCO keypoints", "coco.json")):
        out = tmp_path / name
        monkeypatch.setattr(projmod, "ask_save", lambda *a, _o=out, **k: str(_o))
        w.std_fmt.setCurrentText(fmt)
        w.export_standard()
        assert out.exists() and out.stat().st_size > 0
    coco = json.loads((tmp_path / "coco.json").read_text())
    assert coco["annotations"][0]["keypoints"][:2] == [4.0, 3.0]


def test_workbench_builds(viewer, timelapse):
    from napari_phage_annotator import WorkbenchWidget
    from napari_phage_annotator.widgets.workbench import PANELS

    wb = WorkbenchWidget(viewer)
    assert [wb.tabs.tabText(i) for i in range(wb.tabs.count())] == [
        title for title, _ in PANELS
    ]


# ------------------------------------------------------------ ML backends
def test_deepstorm_with_tiny_torchscript_model(viewer, smlm_movie, tmp_path, wait):
    torch = pytest.importorskip("torch")
    from napari_phage_annotator import DeepStormWidget

    class Up(torch.nn.Module):
        def forward(self, x):
            return torch.nn.functional.interpolate(x, scale_factor=4.0, mode="nearest")

    path = tmp_path / "up.pt"
    torch.jit.script(Up()).save(str(path))
    w = DeepStormWidget(viewer)
    w.model.edit.setText(str(path))
    w.device.setCurrentText("cpu")
    w.upsample.setValue(4)
    w.patch.setValue(32)
    w.overlap.setValue(8)
    w.use_roi.setChecked(False)
    w.stop.setValue(6)
    w.run()
    wait(w)
    assert w._last is not None and w._last["sr"].shape == (128 * 4, 128 * 4)


def test_onnx_density_with_tiny_model(viewer, timelapse, tmp_path, wait):
    import importlib.util

    torch = pytest.importorskip("torch")
    if importlib.util.find_spec("onnxruntime") is None:  # do not import it in-process (see _onnx_subprocess)
        pytest.skip("onnxruntime not installed")
    from napari_phage_annotator import DensityWidget, _onnx_subprocess

    path = tmp_path / "density.onnx"
    model = torch.nn.Conv2d(1, 1, 3, padding=1)
    torch.nn.init.constant_(model.weight, 1 / 9)
    torch.nn.init.zeros_(model.bias)
    try:
        torch.onnx.export(model, torch.zeros(1, 1, 64, 64), str(path), input_names=["x"], output_names=["y"],
                          dynamic_axes={"x": {0: "n", 2: "h", 3: "w"}, "y": {0: "n", 2: "h", 3: "w"}})
    except Exception as exc:  # onnx exporter dependencies missing
        pytest.skip(f"cannot export ONNX: {exc}")
    w = DensityWidget(viewer)
    w.model.edit.setText(str(path))
    w.layout_combo.setCurrentText("NCHW")
    w.provider.setCurrentText("CPUExecutionProvider")
    w.roi_only.setChecked(False)
    w.tile.setValue(64)
    w.overlap.setValue(16)
    w.run()
    wait(w)
    assert f"{timelapse.name} density" in viewer.layers and w.table.rowCount() == 1
    assert w._maps.shape == (1,) + timelapse.data.shape[-2:]
    if _onnx_subprocess.needs_subprocess():
        assert "onnxruntime" not in __import__("sys").modules


def test_layers_opened_by_napari_are_adopted(viewer, timelapse, tmp_path, monkeypatch):
    """A project opened via napari's File > Open still stamps new points with id/user/label."""
    from napari.layers import Layer

    from napari_phage_annotator import AnnotateWidget, ProjectWidget, _layers
    from napari_phage_annotator._reader import read_project
    import napari_phage_annotator.widgets.project as projmod

    _layers.keypoints_to_layers(viewer, timelapse, [Keypoint(0, "x", t=1, z=0, y=5, x=5, label="phage")])
    proj = tmp_path / "q.phageproj"
    monkeypatch.setattr(projmod, "ask_save", lambda *a, **k: str(proj))
    ProjectWidget(viewer).save_project()
    for layer in list(viewer.layers):
        viewer.layers.remove(layer)
    for data, meta, kind in read_project(str(proj)):  # what napari does on File > Open
        viewer.add_layer(Layer.create(data, meta, kind))
    w = AnnotateWidget(viewer)
    w.session.current_user = "carol"
    ann = [l for l in viewer.layers if (l.metadata or {}).get("phage_role") == "annotations"][0]
    ann.add([[2, 20, 20]])
    row_ = ann.features.iloc[-1]
    assert row_["annotation_id"] and row_["annotator"] == "carol"
    assert w.table.rowCount() == 2


# --------------------------------------------------------------------------- learned detector
def _spot_movie(seed: int = 0, n: int = 25, size: int = 160, frames: int = 8):
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[:size, :size]
    pts = []
    while len(pts) < n:
        p = rng.uniform(12, size - 12, 2)
        if all(np.hypot(*(p - q)) >= 9 for q in pts):
            pts.append(p)
    pts = np.array(pts)
    img = np.zeros((size, size), np.float32)
    for x, y in pts:
        img += 60 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.4**2))
    for x, y in rng.uniform(5, size - 5, (10, 2)):
        img += 25 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 3.5**2))
    stack = np.stack([rng.poisson(img + 100).astype(np.uint16) for _ in range(frames)])
    return stack, pts


def _tiny_spotnet(tmp_path):
    """Handcrafted-feature SpotNet (no DINO download) trained on synthetic movies."""
    from phage_annotator.spotnet.features import FeatureConfig
    from phage_annotator.spotnet.model import train_spotnet
    from phage_annotator.spotnet.train import best_threshold, features_for_image

    cfg = FeatureConfig(use_dino=False)
    feats = []
    for seed in (1, 2, 3):
        st, pts = _spot_movie(seed)
        st = st.astype(np.float32)
        feats.append(features_for_image(st.mean(0), st, pts, (0, 0, 160, 160), cfg, "cpu"))
    h = np.concatenate([f.hand for f in feats])
    y = np.concatenate([f.label for f in feats])
    net = train_spotnet(h, np.zeros((len(h), 0), np.float32), y, cfg, epochs=30, device="cpu")
    scores = [net.predict_proba(f.hand[f.detected], np.zeros((int(f.detected.sum()), 0), np.float32)) for f in feats]
    net.threshold = best_threshold(feats, scores, [f.xy[f.detected] for f in feats])
    return net.save(tmp_path / "spotnet.pt")


def test_learned_detector_suggest_accept_finetune(viewer, tmp_path, wait):
    pytest.importorskip("torch")
    from napari_phage_annotator import _layers
    from napari_phage_annotator.widgets.assist import AssistWidget
    from phage_annotator.spotnet.features import detection_scores

    path = _tiny_spotnet(tmp_path)
    stack, pts = _spot_movie(7)
    img = viewer.add_image(stack, name="movie", axis_labels=("t", "y", "x"))
    w = AssistWidget(viewer)
    assert w.detector.currentIndex() == 1  # rule-based until a model is loaded
    w.model_path.edit.setText(str(path))
    assert w.load_spotnet()
    assert w.detector.currentIndex() == 0 and "threshold" in w.model_info.text()

    w.suggest_current()  # learned model scores the whole movie in a worker
    wait(w)
    layer = _layers.get_suggestion_layer(viewer, img)
    shown = np.asarray(layer.shown, bool)
    xy = np.asarray(layer.data)[shown][:, [-1, -2]]
    s = detection_scores(xy, pts)
    assert s["precision"] > 0.8 and s["recall"] > 0.8, s
    assert set(layer.features["source_model"]) == {"dinov3_mlp"}
    assert set(layer.features["source_modality"]) == {"mean_stack"}

    n = w.accept_rows(w._visible_rows(), "accept_visible")
    assert n == int(shown.sum())
    all_layer = _layers.get_annotation_layer(viewer, img, "all", create=False)
    assert all_layer is not None and len(all_layer.data) == n  # movie-level -> all-frames points
    w.session.undo()
    assert len(_layers.get_annotation_layer(viewer, img, "all", create=False).data) == 0
    w.session.redo()

    w.finetune_spotnet()
    wait(w)
    assert w.session.spotnet.net.info.get("finetuned") == 1
    out = tmp_path / "tuned.pt"
    import napari_phage_annotator.widgets.assist as assistmod

    orig = assistmod.ask_save
    assistmod.ask_save = lambda *a, **k: str(out)
    try:
        w.save_spotnet()
    finally:
        assistmod.ask_save = orig
    assert out.exists()

    # batch counting over a folder (uses the in-memory, fine-tuned model)
    import tifffile

    folder = tmp_path / "movies" / "condA"
    folder.mkdir(parents=True)
    for seed in (21, 22):
        tifffile.imwrite(folder / f"m_2022-06-22_19h4{seed - 20}.tif", _spot_movie(seed)[0])
    counts = tmp_path / "counts.csv"
    w.batch_count(folder=str(tmp_path / "movies"), out=str(counts))
    wait(w)
    import pandas as pd

    df = pd.read_csv(counts)
    assert len(df) == 2 and (df["count"] > 15).all() and (df["count"] < 40).all()
    assert df["folder"].iloc[0] == "condA" and df["acquired"].iloc[0] == "2022-06-22 19:41"
    from napari_phage_annotator._reader import read_annotation_file

    layers = read_annotation_file(df["points_file"].iloc[0])
    assert len(layers[0][0]) == df["count"].iloc[0]


def test_sidecar_xy_px_csv_import(viewer, tmp_path, monkeypatch):
    """Lab sidecar CSVs (x px, y px on a centred crop) load with the crop offset applied."""
    import tifffile

    import napari_phage_annotator.widgets.project as projmod
    from napari_phage_annotator import _layers
    from napari_phage_annotator._reader import get_annotation_reader

    stack, pts = _spot_movie(11, size=200)
    tif = tmp_path / "m.tif"
    tifffile.imwrite(tif, stack)
    off = 40
    inner = pts[(pts[:, 0] > off) & (pts[:, 1] > off) & (pts[:, 0] < 200 - off) & (pts[:, 1] < 200 - off)]
    csv = tmp_path / "m.csv"
    csv.write_text(",x px,y px\n" + "\n".join(f"{i},{x - off:.0f},{y - off:.0f}" for i, (x, y) in enumerate(inner)) + "\n")

    img = viewer.add_image(stack, name="m", axis_labels=("t", "y", "x"), metadata={"phage_path": str(tif)})
    w = projmod.ProjectWidget(viewer)
    monkeypatch.setattr(projmod, "ask_open", lambda *a, **k: [str(csv)])
    w.load_current()
    layer = _layers.get_annotation_layer(viewer, img, "all", create=False)
    got = np.asarray(layer.data)[:, [-1, -2]]
    assert len(got) == len(inner)
    assert np.abs(np.sort(got, axis=0) - np.sort(np.round(inner), axis=0)).max() <= 1.5
    assert "crop offset" in w.status.text()

    # File > Open path: the npe2 reader finds m.tif next to the CSV
    data = get_annotation_reader(str(csv))(str(csv))
    coords = np.asarray(data[0][0])[:, [-1, -2]]
    assert np.abs(np.sort(coords, axis=0) - np.sort(np.round(inner), axis=0)).max() <= 1.5
