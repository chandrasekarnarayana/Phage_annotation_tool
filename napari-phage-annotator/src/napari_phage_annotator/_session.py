"""Per-viewer session state shared by all Phage Annotator widgets.

The standalone Qt app keeps one ``SessionController``. In napari the layers
themselves hold the data (points, shapes, images), so this object only keeps
what layers cannot: the audit log, the reviewer identity, suggestion decision
history (used to train the ranker), undo/redo snapshots, the last QC run, ROI
templates, the last SMLM run and an optional timed annotation session.
"""

from __future__ import annotations

import copy
import getpass
import time
import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from phage_annotator.analysis.suggestion_ranker import LightweightSuggestionRanker
from phage_annotator.annotation.label_taxonomy import LabelTaxonomy, create_default_taxonomy
from phage_annotator.core.annotation import PointSuggestion

_SESSIONS: "weakref.WeakKeyDictionary[Any, PhageSession]" = weakref.WeakKeyDictionary()


@dataclass
class TimedSession:
    """Annotation-throughput session (with or without assist)."""

    assisted: bool
    started_at: float = field(default_factory=time.time)
    added: int = 0
    accepted: int = 0
    rejected: int = 0

    def summary(self) -> Dict[str, Any]:
        """Return elapsed time and throughput figures."""
        elapsed = max(1e-6, time.time() - self.started_at)
        committed = self.added + self.accepted
        return {
            "mode": "with assist" if self.assisted else "without assist",
            "elapsed_s": elapsed,
            "added": self.added,
            "accepted": self.accepted,
            "rejected": self.rejected,
            "points_per_min": committed / (elapsed / 60.0),
        }


@dataclass
class Snapshot:
    """Undoable snapshot of one or more Points layers."""

    description: str
    layers: Dict[str, Dict[str, Any]]


class PhageSession:
    """Shared state for one napari viewer."""

    MAX_UNDO = 100

    def __init__(self, viewer: Any) -> None:
        self._viewer_ref = weakref.ref(viewer)
        try:
            user = getpass.getuser()
        except Exception:  # pragma: no cover - platform specific
            user = "annotator"
        self.current_user: str = user or "annotator"
        self.taxonomy: LabelTaxonomy = create_default_taxonomy()
        self.current_label: str = "phage"
        self.audit_log: List[Dict[str, Any]] = []
        # suggestion_id -> PointSuggestion (keeps score components for ranker features)
        self.suggestion_objects: Dict[str, PointSuggestion] = {}
        # Decisions used to train the ranker: (suggestion, accepted?)
        self.decisions: List[tuple[PointSuggestion, bool]] = []
        self.ranker = LightweightSuggestionRanker()
        self.ranker_trained = False
        self.green_threshold = 0.7
        self.score_threshold = 0.0
        self.strategy = "current_view"
        self.spotnet: Any = None  # DinoMLPSuggestionModel once loaded
        self.spotnet_path: Optional[str] = None
        self.qc_issues: List[Any] = []
        self.qc_cursor = -1
        self.qc_blocked_ids: set[str] = set()
        self.roi_templates: Dict[str, List[Dict[str, Any]]] = {}
        self.last_smlm: Optional[Dict[str, Any]] = None
        self.timed: Optional[TimedSession] = None
        self._undo: List[Snapshot] = []
        self._redo: List[Snapshot] = []
        self._listeners: Dict[str, List[Callable[..., None]]] = {}

    # ------------------------------------------------------------------ events
    @property
    def viewer(self) -> Any:
        """The napari viewer this session belongs to (may be ``None`` after close)."""
        return self._viewer_ref()

    def subscribe(self, topic: str, callback: Callable[..., None]) -> None:
        """Register a callback for a session topic (e.g. ``"suggestions"``)."""
        self._listeners.setdefault(topic, []).append(callback)

    def emit(self, topic: str, **payload: Any) -> None:
        """Notify subscribers; a failing listener never breaks the caller."""
        for cb in list(self._listeners.get(topic, [])):
            try:
                cb(**payload)
            except RuntimeError:
                # Widget was deleted (C++ object gone); drop it.
                self._listeners[topic].remove(cb)

    # ------------------------------------------------------------------- audit
    def audit(self, event_type: str, **details: Any) -> None:
        """Append an audit event in the same shape the Qt app records."""
        self.audit_log.append(
            {
                "timestamp": time.time(),
                "user": self.current_user,
                "event_type": event_type,
                "details": details,
            }
        )
        if self.timed is not None:
            if event_type == "annotation_added":
                self.timed.added += int(details.get("count", 1))
            elif event_type == "suggestion_command":
                if details.get("command") == "accept_suggestion":
                    self.timed.accepted += 1
                elif details.get("command") == "reject_suggestion":
                    self.timed.rejected += 1
        self.emit("audit")

    # -------------------------------------------------------------- undo/redo
    @staticmethod
    def _capture_layer(layer: Any) -> Dict[str, Any]:
        return {
            "data": copy.deepcopy(layer.data),
            "features": layer.features.copy(deep=True),
        }

    def push_undo(self, description: str, layers: List[Any]) -> None:
        """Snapshot the given Points layers before a mutating command."""
        self.push_undo_state(description, {
            layer.name: self._capture_layer(layer) for layer in layers if layer is not None
        })

    def push_undo_state(self, description: str, states: Dict[str, Dict[str, Any]]) -> None:
        """Record a previous state, including edits reported after a canvas drag."""
        snap = Snapshot(description=description, layers=copy.deepcopy(states))
        self._undo.append(snap)
        if len(self._undo) > self.MAX_UNDO:
            self._undo.pop(0)
        self._redo.clear()
        self.emit("undo")

    def clear_history(self) -> None:
        """Start a new edit context when a lazily loaded source replaces its layers."""
        self._undo.clear()
        self._redo.clear()
        self.emit("undo")

    def _restore(self, snap: Snapshot) -> Snapshot:
        from ._layers import refresh_annotation_colors, refresh_suggestion_display, set_points

        viewer = self.viewer
        current: Dict[str, Dict[str, Any]] = {}
        for name, state in snap.layers.items():
            if viewer is None or name not in viewer.layers:
                continue
            layer = viewer.layers[name]
            current[name] = self._capture_layer(layer)
            set_points(layer, state["data"], state["features"])
            role = (layer.metadata or {}).get("phage_role")
            if role == "annotations":
                refresh_annotation_colors(layer, self.taxonomy)
            elif role == "suggestions":
                refresh_suggestion_display(layer, self)
        return Snapshot(description=snap.description, layers=current)

    def undo(self) -> Optional[str]:
        """Undo the last plugin command; returns its description."""
        if not self._undo:
            return None
        snap = self._undo.pop()
        self._redo.append(self._restore(snap))
        self.emit("undo")
        self.emit("annotations")
        self.emit("suggestions")
        return snap.description

    def redo(self) -> Optional[str]:
        """Redo the last undone plugin command; returns its description."""
        if not self._redo:
            return None
        snap = self._redo.pop()
        self._undo.append(self._restore(snap))
        self.emit("undo")
        self.emit("annotations")
        self.emit("suggestions")
        return snap.description

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)


def get_session(viewer: Any) -> PhageSession:
    """Return (creating on first use) the session for ``viewer``."""
    session = _SESSIONS.get(viewer)
    if session is None:
        session = PhageSession(viewer)
        _SESSIONS[viewer] = session
    return session
