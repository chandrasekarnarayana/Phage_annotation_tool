"""napari plugin port of Phage Annotator.

The plugin reuses the headless ``phage_annotator`` core (suggestion model,
ranker, QC validators, ThunderSTORM/Deep-STORM/ONNX pipelines, threshold and
particle analysis, project and annotation I/O) and replaces the standalone
Qt/Matplotlib shell with napari layers and dock widgets.
"""

__version__ = "0.2.0"


from .widgets import (
    AnnotateWidget,
    AssistWidget,
    DeepStormWidget,
    DensityWidget,
    ProjectWidget,
    QCWidget,
    ReviewWidget,
    RoiWidget,
    SheetRoiWidget,
    SmlmWidget,
    SimpleAnnotatorWidget,
    ThresholdWidget,
    ViewWidget,
    WorkbenchWidget,
)

__all__ = [
    "AnnotateWidget",
    "AssistWidget",
    "DeepStormWidget",
    "DensityWidget",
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
