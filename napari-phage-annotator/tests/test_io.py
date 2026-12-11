"""Readers, writers and keypoint <-> layer conversion."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import tifffile

from phage_annotator.core.annotation import Keypoint, keypoints_from_csv, keypoints_from_json


def test_tiff_reader_standardises_axes(tmp_path):
    from napari_phage_annotator._reader import get_tiff_reader

    tyx = tmp_path / "movie.tif"
    tifffile.imwrite(tyx, np.zeros((3, 16, 20), np.uint16))  # axis0 <= 5 -> time
    zyx = tmp_path / "stack.tif"
    tifffile.imwrite(zyx, np.zeros((9, 16, 20), np.uint16))  # axis0 > 5 -> depth
    ome = tmp_path / "ome.ome.tif"
    tifffile.imwrite(ome, np.zeros((4, 6, 16, 20), np.uint16), metadata={"axes": "TZYX"}, ome=True)

    (d1, m1, _), = get_tiff_reader(str(tyx))(str(tyx))
    (d2, m2, _), = get_tiff_reader(str(zyx))(str(zyx))
    (d3, m3, _), = get_tiff_reader(str(ome))(str(ome))
    assert d1.shape == (3, 16, 20) and m1["axis_labels"] == ("t", "y", "x")
    assert d2.shape == (9, 16, 20) and m2["axis_labels"] == ("z", "y", "x")
    assert d3.shape == (4, 6, 16, 20) and m3["axis_labels"] == ("t", "z", "y", "x")
    assert get_tiff_reader("foo.png") is None


def test_keypoint_layer_roundtrip_both_scopes(viewer, timelapse):
    from napari_phage_annotator import _layers

    kps = [
        Keypoint(0, "x", t=3, z=0, y=10.5, x=20.25, label="phage", meta={"review_state": "approved", "custom": 7}),
        Keypoint(0, "x", t=-1, z=-1, y=40.0, x=50.0, label="artifact", source="legacy_csv"),
    ]
    kps[0].confidence = 0.8
    kps[0].notes = "nice"
    n_cur, n_all = _layers.keypoints_to_layers(viewer, timelapse, kps)
    assert (n_cur, n_all) == (1, 1)
    cur = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    allf = _layers.get_annotation_layer(viewer, timelapse, "all", create=False)
    assert cur.ndim == 3 and allf.ndim == 2
    back = {k.label: k for k in _layers.image_keypoints(viewer, timelapse)}
    assert back["phage"].t == 3 and back["phage"].x == 20.25
    assert back["phage"].confidence == 0.8 and back["phage"].notes == "nice"
    assert back["phage"].meta["review_state"] == "approved" and back["phage"].meta["custom"] == 7
    assert back["artifact"].t == -1 and back["artifact"].z == -1 and back["artifact"].source == "legacy_csv"


def test_writer_and_annotation_reader_roundtrip(tmp_path, viewer, timelapse):
    from napari_phage_annotator import _layers
    from napari_phage_annotator._reader import get_annotation_reader
    from napari_phage_annotator._writer import write_points_csv, write_points_json

    _layers.keypoints_to_layers(viewer, timelapse, [Keypoint(0, "x", t=2, z=0, y=5, x=6, label="phage")])
    layer = _layers.get_annotation_layer(viewer, timelapse, "current", create=False)
    data, attrs, _ = layer.as_layer_data_tuple()
    csv_path, json_path = tmp_path / "a.csv", tmp_path / "a.json"
    write_points_csv(str(csv_path), data, attrs)
    write_points_json(str(json_path), data, attrs)
    rows = keypoints_from_csv(csv_path)
    assert len(rows) == 1 and rows[0].t == 2 and rows[0].x == 6
    assert keypoints_from_json(json_path)[0].y == 5

    layers = get_annotation_reader(str(csv_path))(str(csv_path))
    assert layers and layers[0][2] == "points" and layers[0][1]["metadata"]["phage_role"] == "annotations"


def test_interactive_add_stamps_metadata(viewer, timelapse):
    from napari_phage_annotator import _layers
    from napari_phage_annotator._session import get_session

    session = get_session(viewer)
    session.current_user = "alice"
    session.current_label = "artifact"
    layer = _layers.get_annotation_layer(viewer, timelapse, "current")
    layer.add([[0, 30, 40]])
    f = layer.features.iloc[0]
    assert f["annotation_id"] and f["annotator"] == "alice" and f["label"] == "artifact"
    assert any(e["event_type"] == "annotation_added" for e in session.audit_log)


def test_npe2_manifest_open_and_samples(tmp_path, viewer):
    """The manifest wires readers/samples so napari's own open() uses them."""
    import npe2

    from napari_phage_annotator._sample_data import make_phage_timelapse

    manifest = npe2.PluginManifest.from_file(Path(__file__).parents[1] / "src" / "napari_phage_annotator" / "napari.yaml")
    pm = npe2.PluginManager.instance()
    if manifest.name not in pm._manifests:
        pm.register(manifest)
    tif = tmp_path / "movie.tif"
    tifffile.imwrite(tif, make_phage_timelapse()[0][0][:4])
    layers = viewer.open(str(tif), plugin="napari-phage-annotator")
    assert layers[0].axis_labels == ("t", "y", "x") and layers[0].metadata["phage_path"].endswith("movie.tif")
    viewer.open_sample("napari-phage-annotator", "smlm_blinking")
    assert "smlm_blinking" in viewer.layers
    assert [w.display_name for w in manifest.contributions.widgets] == [
        "Simple mode", "Advanced workbench (all panels)",
    ]
