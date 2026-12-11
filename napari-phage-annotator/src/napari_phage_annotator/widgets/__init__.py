"""Dock widgets, one per area of the original application."""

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
from .simple import SimpleAnnotatorWidget
from .threshold import ThresholdWidget
from .view import ViewWidget
from .workbench import WorkbenchWidget

__all__ = [
    "AnnotateWidget",
    "AssistWidget",
    "DeepStormWidget",
    "DensityWidget",
    "KineticsWidget",
    "ProjectWidget",
    "QCWidget",
    "ReviewWidget",
    "RoiWidget",
    "SheetRoiWidget",
    "SmlmWidget",
    "SimpleAnnotatorWidget",
    "ThresholdWidget",
    "ViewWidget",
    "WorkbenchWidget",
]
