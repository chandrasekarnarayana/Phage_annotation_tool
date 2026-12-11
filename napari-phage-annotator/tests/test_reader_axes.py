"""3-D TIFFs: time-lapse vs Z-stack detection and the manual axis setting."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import tifffile

from napari_phage_annotator._reader import read_tiff


def _stack(n=20):
    return (np.random.default_rng(0).random((n, 32, 32)) * 1000).astype(np.uint16)


def test_imagej_frames_and_slices(tmp_path: Path):
    tifffile.imwrite(tmp_path / "movie.tif", _stack(), imagej=True, metadata={"axes": "TYX"})
    tifffile.imwrite(tmp_path / "zstack.tif", _stack(), imagej=True, metadata={"axes": "ZYX"})
    assert read_tiff(str(tmp_path / "movie.tif"))[0][1]["axis_labels"] == ("t", "y", "x")
    assert read_tiff(str(tmp_path / "zstack.tif"))[0][1]["axis_labels"] == ("z", "y", "x")


def test_camera_stream_description_is_time(tmp_path: Path):
    """A 20-frame camera stream (exposure in the description) is a movie, not 20 Z planes."""
    desc = "Acquired from Photometrics\r\nExposure: 200 msec\r\nBinning: 1 X 1"
    tifffile.imwrite(tmp_path / "stream.tif", _stack(), description=desc)
    data, meta, _ = read_tiff(str(tmp_path / "stream.tif"))[0]
    assert data.shape == (20, 32, 32) and meta["axis_labels"] == ("t", "y", "x")


def test_compressed_shaped_tiff_honors_explicit_time_axes(tmp_path):
    tifffile.imwrite(tmp_path/"cropped_movie.tif", _stack(), photometric="minisblack",
                     compression="zlib", metadata={"axes":"TYX"})
    _, meta, _ = read_tiff(str(tmp_path/"cropped_movie.tif"))[0]
    assert meta["axis_labels"] == ("t","y","x")


def test_manual_axis_setting(viewer, tmp_path: Path):
    from napari_phage_annotator import _layers
    from napari_phage_annotator.widgets.project import ProjectWidget

    tifffile.imwrite(tmp_path / "plain.tif", _stack())  # no metadata: core size heuristic -> depth
    data, meta, _ = read_tiff(str(tmp_path / "plain.tif"))[0]
    img = viewer.add_image(data, **meta)
    assert _layers.leading_axes(img) == (None, 0)
    w = ProjectWidget(viewer)
    viewer.layers.selection.active = img
    w.apply_axis_mode("time")
    assert _layers.leading_axes(img) == (0, None) and img.metadata["phage_has_time"]
    assert _layers.stack_along(img, "t", viewer).shape[0] == 20
    w.apply_axis_mode("depth")
    assert _layers.leading_axes(img) == (None, 0)
