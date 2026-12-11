"""View panel: projection panels (mean/STD/…), linked grid, orthogonal reslices, playback."""

from __future__ import annotations

from typing import Any

import numpy as np

from .. import _layers
from .._qt_common import PhageWidget, button, check, combo, progress_bar, row, spin

PROJECTIONS = ["mean", "std", "max", "min", "sum", "median"]


class ViewWidget(PhageWidget):
    """The app's View > Image Panels, Link Zoom/Pan, Orthoview and playback controls."""

    title = "View & Projections"

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__(napari_viewer)
        f = self.group("Projection panels")
        self.kind = combo(PROJECTIONS)
        self.axis = combo(["t", "z"])
        f.addRow("Projection", row(self.kind, self.axis))
        self.progress = progress_bar()
        f.addRow(row(button("Add projection", self.add_projection),
                     button("Mean + STD panels", self.mean_std_panels)))
        f.addRow(self.progress)

        f = self.group("Layout")
        self.grid = check("Side-by-side panels (linked zoom/pan)", self.viewer.grid.enabled)
        self.grid.toggled.connect(self._on_grid)
        f.addRow(self.grid)
        f.addRow(row(button("Reset view", self.viewer.reset_view), button("Toggle 2D/3D", self._toggle_3d)))
        f.addRow(row(button("Orthoview (XZ + YZ)", self.orthoview), button("Remove reslices", self.remove_reslices)))

        f = self.group("Playback")
        self.fps = spin(10, 1, 120)
        f.addRow("FPS", self.fps)
        f.addRow(row(button("Play time (Ctrl+Space)", self.play), button("Stop", self.stop)))
        self._playing = False
        try:
            self.viewer.bind_key("Control-Space", lambda *_: self.toggle_play(), overwrite=True)
        except Exception:
            pass

    # ------------------------------------------------------------ projections
    def _project(self, img: Any, kind: str, which: str) -> np.ndarray:
        stack = _layers.stack_along(img, which, self.viewer)
        fn = {"mean": np.mean, "std": np.std, "max": np.max, "min": np.min, "sum": np.sum, "median": np.median}[kind]
        return fn(stack.astype(np.float32), axis=0)

    def add_projection(self) -> None:
        """Add a projection of the current image along T or Z as a new layer."""
        img = self.image()
        if img is None:
            return
        which = self.axis.currentText()
        if _layers.axis_size(img, which) < 2:
            self.say(f"Image has no {which.upper()} axis to project.", "warning")
            return
        kind = self.kind.currentText()
        proj = self._project(img, kind, which)
        self._add(img, proj, f"{img.name} {kind}({which})")

    def _add(self, img: Any, data: np.ndarray, name: str) -> None:
        if name in self.viewer.layers:
            self.viewer.layers[name].data = data
            return
        self.viewer.add_image(data, name=name, colormap=img.colormap.name,
                              metadata={_layers.ROLE: "projection", _layers.IMAGE_KEY: img.name},
                              scale=img.scale[-2:], translate=img.translate[-2:])
        self.viewer.layers.selection.active = img

    def mean_std_panels(self) -> None:
        """Frame | Mean | STD side by side, like the app's default image panels."""
        img = self.image()
        if img is None:
            return
        which = "t" if _layers.axis_size(img, "t") > 1 else "z"
        if _layers.axis_size(img, which) < 2:
            self.say("Image has a single plane; nothing to project.", "warning")
            return
        self._add(img, self._project(img, "mean", which), f"{img.name} mean({which})")
        self._add(img, self._project(img, "std", which), f"{img.name} std({which})")
        self.grid.setChecked(True)

    # ----------------------------------------------------------------- layout
    def _on_grid(self, on: bool) -> None:
        self.viewer.grid.enabled = bool(on)

    def _toggle_3d(self) -> None:
        self.viewer.dims.ndisplay = 3 if self.viewer.dims.ndisplay == 2 else 2

    def orthoview(self) -> None:
        """XZ and YZ reslices of the z-stack (slider on Y / X selects the plane)."""
        img = self.image()
        if img is None:
            return
        if _layers.axis_size(img, "z") < 2:
            self.say("Orthoview needs a Z axis.", "warning")
            return
        stack = _layers.stack_along(img, "z", self.viewer)  # (Z, Y, X)
        for name, data in ((f"{img.name} XZ", np.transpose(stack, (1, 0, 2))),
                           (f"{img.name} YZ", np.transpose(stack, (2, 0, 1)))):
            if name in self.viewer.layers:
                self.viewer.layers.remove(name)
            self.viewer.add_image(data, name=name, colormap=img.colormap.name,
                                  contrast_limits=img.contrast_limits,
                                  metadata={_layers.ROLE: "reslice", _layers.IMAGE_KEY: img.name})
        self.grid.setChecked(True)
        self.viewer.layers.selection.active = img
        self.say("Added XZ (indexed by Y) and YZ (indexed by X) reslices in grid view.")

    def remove_reslices(self) -> None:
        """Remove orthoview reslice layers."""
        for layer in list(self.viewer.layers):
            if (layer.metadata or {}).get(_layers.ROLE) == "reslice":
                self.viewer.layers.remove(layer)

    # --------------------------------------------------------------- playback
    def _qt_dims(self) -> Any:
        window = getattr(self.viewer, "window", None)
        qt_viewer = getattr(window, "_qt_viewer", None) if window is not None else None
        return getattr(qt_viewer, "dims", None)

    def play(self) -> None:
        """Animate the time axis at the chosen FPS."""
        img = self.image()
        dims = self._qt_dims()
        if img is None or dims is None:
            return
        t_axis, _z = _layers.leading_axes(img)
        if t_axis is None:
            self.say("Image has no time axis.", "warning")
            return
        axis = self.viewer.dims.ndim - img.ndim + t_axis
        dims.play(axis=axis, fps=float(self.fps.value()))
        self._playing = True

    def stop(self) -> None:
        """Stop playback."""
        dims = self._qt_dims()
        if dims is not None:
            dims.stop()
        self._playing = False

    def toggle_play(self) -> None:
        """Ctrl+Space: play/pause."""
        self.stop() if self._playing else self.play()
