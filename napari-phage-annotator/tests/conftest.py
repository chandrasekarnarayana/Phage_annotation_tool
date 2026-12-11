"""Shared fixtures: a hidden napari viewer, sample images, and a worker-wait helper."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import numpy as np
import pytest

HERE = Path(__file__).resolve().parent
os.environ.setdefault("PHAGE_SPOTNET_MODEL", "none")  # tests opt in to the learned detector explicitly
for p in (HERE.parent / "src", HERE.parents[1] / "src"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


@pytest.fixture
def viewer(qapp):
    import napari

    v = napari.Viewer(show=False)
    yield v
    v.close()


@pytest.fixture
def timelapse(viewer):
    from napari_phage_annotator._sample_data import make_phage_timelapse

    data, meta, _ = make_phage_timelapse()[0]
    return viewer.add_image(data, **meta)


@pytest.fixture
def smlm_movie(viewer):
    from napari_phage_annotator._sample_data import make_smlm_blinking

    data, meta, _ = make_smlm_blinking()[0]
    return viewer.add_image(data[:30], **meta)


def wait_for(widget, timeout: float = 120.0) -> None:
    """Process Qt events until the widget's background workers finish."""
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance()
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if not widget._workers:
            app.processEvents()
            return
        time.sleep(0.02)
    raise TimeoutError("worker did not finish")


@pytest.fixture
def wait():
    return wait_for
