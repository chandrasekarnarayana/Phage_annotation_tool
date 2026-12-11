"""All-in-one tabbed dock that hosts every Phage Annotator panel."""

from __future__ import annotations

from typing import Any

from qtpy.QtWidgets import QTabWidget, QVBoxLayout, QWidget

from .annotate import AnnotateWidget
from .assist import AssistWidget
from .deepstorm import DeepStormWidget
from .density import DensityWidget
from .kinetics import KineticsWidget
from .project import ProjectWidget
from .qc import QCWidget
from .review import ReviewWidget
from .roi import RoiWidget
from .sheet_roi import SheetRoiWidget
from .smlm import SmlmWidget
from .threshold import ThresholdWidget
from .view import ViewWidget

PANELS = [
    ("Project", ProjectWidget),
    ("Annotate", AnnotateWidget),
    ("Assist", AssistWidget),
    ("Review", ReviewWidget),
    ("QC", QCWidget),
    ("ROI", RoiWidget),
    ("Threshold", ThresholdWidget),
    ("View", ViewWidget),
    ("SMLM", SmlmWidget),
    ("Deep-STORM", DeepStormWidget),
    ("Density", DensityWidget),
    ("Kinetics", KineticsWidget),
    ("Sheet ROI", SheetRoiWidget),
]


class WorkbenchWidget(QWidget):
    """Every panel in one dock, mirroring the Qt app's sidebar."""

    def __init__(self, napari_viewer: Any) -> None:
        super().__init__()
        self.viewer = napari_viewer
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        lay.addWidget(self.tabs)
        self.panels = {}
        for title, cls in PANELS:
            panel = cls(napari_viewer)
            self.panels[title] = panel
            self.tabs.addTab(panel, title)
        # Plugin-level undo/redo (napari's own Ctrl+Z only covers Labels layers).
        annotate = self.panels["Annotate"]
        for key, fn in (("Control-z", annotate.undo), ("Control-Shift-z", annotate.redo)):
            try:
                napari_viewer.bind_key(key, lambda *_a, f=fn: f(), overwrite=True)
            except Exception:
                pass
