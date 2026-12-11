"""Small Qt building blocks shared by the plugin widgets."""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

import numpy as np
from qtpy.QtCore import QObject, Qt, Signal
from qtpy.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import _layers
from ._session import PhageSession, get_session


def notify(message: str, level: str = "info") -> None:
    """Show a napari notification (falls back to print when headless)."""
    try:
        from napari.utils import notifications

        {"info": notifications.show_info, "warning": notifications.show_warning,
         "error": notifications.show_error}.get(level, notifications.show_info)(message)
    except Exception:  # pragma: no cover
        print(f"[{level}] {message}")


class _ProgressRelay(QObject):
    """Carries progress from worker threads to the GUI thread (queued signal)."""

    progressed = Signal(int, str)


class PhageWidget(QWidget):
    """Base dock widget: scrollable body, session access, image-layer picker."""

    title = "Phage Annotator"

    def __init__(self, napari_viewer: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.viewer = napari_viewer
        self.session: PhageSession = get_session(napari_viewer)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        self._scroll = scroll
        body = QWidget()
        self.body = QVBoxLayout(body)
        self.body.setAlignment(Qt.AlignTop)
        scroll.setWidget(body)
        outer.addWidget(scroll)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("color: #9aa;")
        outer.addWidget(self.status)
        self._workers: List[Any] = []
        self._sized = False
        _layers.adopt_viewer(napari_viewer)

    def showEvent(self, event: Any) -> None:  # noqa: N802 (Qt override)
        """Widen to fit the form on first show (capped) so controls are not clipped."""
        super().showEvent(event)
        if not self._sized:
            self._sized = True
            body = self._scroll.widget()
            if body is not None:
                bar = self._scroll.verticalScrollBar().sizeHint().width()
                self.setMinimumWidth(min(560, body.minimumSizeHint().width() + bar + 16))

    # ---------------------------------------------------------------- helpers
    def image(self, required: bool = True) -> Optional[Any]:
        """The image layer this widget acts on."""
        layer = _layers.active_image_layer(self.viewer)
        if layer is None and required:
            self.say("Open an image first (File > Open, or drag a TIFF onto the viewer).", "warning")
        return layer

    def say(self, message: str, level: str = "info", popup: bool = False) -> None:
        """Show a status line in the widget (and a napari notification if asked)."""
        self.status.setText(message)
        if popup or level in ("warning", "error"):
            notify(message, level)

    def group(self, title: str) -> QFormLayout:
        """Add a titled form group to the body and return its layout."""
        box = QGroupBox(title.replace("&", "&&"))
        form = QFormLayout(box)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.body.addWidget(box)
        return form

    def run_worker(
        self,
        fn: Callable[..., Any],
        on_done: Callable[[Any], None],
        *,
        progress: Optional[QProgressBar] = None,
        label: str = "Working…",
    ) -> Any:
        """Run ``fn(progress_cb, is_cancelled)`` in a napari thread worker."""
        from napari.qt.threading import create_worker

        state = {"cancel": False}
        relay = _ProgressRelay()

        def _job() -> Any:
            def _progress(pct: int, msg: str = "") -> None:
                relay.progressed.emit(int(pct), str(msg))

            return fn(_progress, lambda: state["cancel"])

        # Errors are displayed by _on_error below; do not re-raise them on the GUI thread.
        worker = create_worker(_job, _ignore_errors=True)
        worker.cancel_flag = state  # type: ignore[attr-defined]
        worker.relay = relay  # type: ignore[attr-defined]  # keep alive

        def _on_progress(pct: int, msg: str) -> None:
            if progress is not None:
                progress.setValue(max(0, min(100, int(pct))))
            if msg:
                self.status.setText(msg)

        def _on_error(exc: Exception) -> None:
            self.say(f"{label} failed: {exc}", "error")

        def _finish(result: Any) -> None:
            if progress is not None:
                progress.setValue(100)
            on_done(result)

        relay.progressed.connect(_on_progress)
        if progress is not None:
            progress.setValue(0)
        worker.returned.connect(_finish)
        worker.errored.connect(_on_error)
        worker.finished.connect(lambda: self._workers.remove(worker) if worker in self._workers else None)
        self._workers.append(worker)
        self.status.setText(label)
        worker.start()
        return worker

    def cancel_workers(self) -> None:
        """Ask running jobs to stop at their next checkpoint."""
        for worker in list(self._workers):
            getattr(worker, "cancel_flag", {})["cancel"] = True


# ------------------------------------------------------------------ factories


def button(text: str, slot: Callable[[], Any], tip: str = "") -> QPushButton:
    """Push button wired to ``slot``."""
    btn = QPushButton(text)
    btn.clicked.connect(lambda *_: slot())
    if tip:
        btn.setToolTip(tip)
    return btn


def row(*widgets: QWidget) -> QWidget:
    """Lay widgets out horizontally."""
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    for widget in widgets:
        lay.addWidget(widget)
    return w


def spin(value: int, lo: int, hi: int, step: int = 1, tip: str = "") -> QSpinBox:
    """Integer spin box."""
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setValue(value)
    if tip:
        s.setToolTip(tip)
    return s


def dspin(value: float, lo: float, hi: float, step: float = 0.1, decimals: int = 3, tip: str = "") -> QDoubleSpinBox:
    """Float spin box."""
    s = QDoubleSpinBox()
    s.setDecimals(decimals)
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setValue(value)
    if tip:
        s.setToolTip(tip)
    return s


def combo(items: Sequence[str], current: Optional[str] = None, editable: bool = False) -> QComboBox:
    """Combo box with items."""
    c = QComboBox()
    c.setEditable(editable)
    c.addItems(list(items))
    if current is not None:
        idx = c.findText(current)
        if idx >= 0:
            c.setCurrentIndex(idx)
        elif editable:
            c.setEditText(current)
    return c


def check(text: str, value: bool = False, tip: str = "") -> QCheckBox:
    """Check box."""
    c = QCheckBox(text)
    c.setChecked(value)
    if tip:
        c.setToolTip(tip)
    return c


def path_edit(placeholder: str, filt: str = "All files (*)", save: bool = False, directory: bool = False) -> QWidget:
    """Line edit with a Browse… button; the edit is available as ``.edit``."""
    edit = QLineEdit()
    edit.setPlaceholderText(placeholder)

    def _browse() -> None:
        if directory:
            path = QFileDialog.getExistingDirectory(edit, placeholder)
        elif save:
            path, _ = QFileDialog.getSaveFileName(edit, placeholder, edit.text(), filt)
        else:
            path, _ = QFileDialog.getOpenFileName(edit, placeholder, edit.text(), filt)
        if path:
            edit.setText(path)

    w = row(edit, button("Browse…", _browse))
    w.edit = edit  # type: ignore[attr-defined]
    return w


def progress_bar() -> QProgressBar:
    """0–100 progress bar."""
    bar = QProgressBar()
    bar.setRange(0, 100)
    bar.setValue(0)
    bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    return bar


def ask_save(parent: QWidget, title: str, filt: str, default: str = "") -> str:
    """Save-file dialog; returns '' when cancelled."""
    path, _ = QFileDialog.getSaveFileName(parent, title, default, filt)
    return path or ""


def ask_open(parent: QWidget, title: str, filt: str, multi: bool = False) -> List[str]:
    """Open-file dialog; returns [] when cancelled."""
    if multi:
        paths, _ = QFileDialog.getOpenFileNames(parent, title, "", filt)
        return list(paths or [])
    path, _ = QFileDialog.getOpenFileName(parent, title, "", filt)
    return [path] if path else []


class Table(QTableWidget):
    """Read-only sortable results table."""

    def __init__(self, columns: Sequence[str], parent: Optional[QWidget] = None) -> None:
        super().__init__(0, len(columns), parent)
        self.columns = list(columns)
        self.setHorizontalHeaderLabels(self.columns)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.horizontalHeader().setStretchLastSection(True)
        self.verticalHeader().setVisible(False)
        self.setMinimumHeight(160)

    def set_rows(self, rows: Iterable[Sequence[Any]], keys: Optional[Sequence[Any]] = None) -> None:
        """Replace contents; ``keys[i]`` is stored on row i (UserRole) for lookups."""
        self.setSortingEnabled(False)
        rows = list(rows)
        self.setRowCount(len(rows))
        for r, values in enumerate(rows):
            for c, value in enumerate(values):
                item = QTableWidgetItem()
                if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
                    v = float(value)
                    item.setData(Qt.DisplayRole, round(v, 4) if not float(v).is_integer() else int(v))
                else:
                    item.setText("" if value is None else str(value))
                if c == 0 and keys is not None:
                    item.setData(Qt.UserRole, keys[r])
                self.setItem(r, c, item)
        self.setSortingEnabled(True)
        self.resizeColumnsToContents()

    def key_at(self, row_idx: int) -> Any:
        """Key stored for a (possibly re-sorted) row."""
        item = self.item(row_idx, 0)
        return None if item is None else item.data(Qt.UserRole)

    def selected_keys(self) -> List[Any]:
        """Keys of selected rows."""
        rows = sorted({i.row() for i in self.selectedIndexes()})
        return [self.key_at(r) for r in rows]

    def to_csv(self, path: str) -> None:
        """Write the current table contents to CSV."""
        import csv

        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(self.columns)
            for r in range(self.rowCount()):
                writer.writerow([(self.item(r, c).text() if self.item(r, c) else "") for c in range(self.columnCount())])


class PlotCanvas(QWidget):
    """Embedded matplotlib figure (Qt backend) for profiles, fits and calibration."""

    def __init__(self, parent: Optional[QWidget] = None, height: float = 2.6) -> None:
        super().__init__(parent)
        from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
        from matplotlib.figure import Figure

        self.figure = Figure(figsize=(4, height), tight_layout=True)
        self.canvas = FigureCanvasQTAgg(self.figure)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.canvas)
        self.setMinimumHeight(int(height * 70))

    def axes(self) -> Any:
        """Clear and return a single axes."""
        self.figure.clear()
        return self.figure.add_subplot(111)

    def draw(self) -> None:
        """Redraw the canvas."""
        self.canvas.draw_idle()


def center_on(viewer: Any, image_layer: Any, t: Optional[int], z: Optional[int], y: float, x: float, zoom: Optional[float] = None) -> None:
    """Move the dims slider to (t, z) and centre the camera on (y, x)."""
    if image_layer is None:
        return
    n_lead = max(0, image_layer.ndim - 2)
    data_pos = list(_layers.current_index(viewer, image_layer)) + [y, x]
    t_axis, z_axis = _layers.leading_axes(image_layer)
    if t is not None and t >= 0 and t_axis is not None:
        data_pos[t_axis] = t
    if z is not None and z >= 0 and z_axis is not None:
        data_pos[z_axis] = z
    world = np.asarray(image_layer.data_to_world(np.asarray(data_pos, dtype=float)))
    offset = viewer.dims.ndim - len(world)
    for ax in range(n_lead):
        viewer.dims.set_point(offset + ax, float(world[ax]))
    viewer.camera.center = tuple(world[-2:])
    if zoom is not None:
        viewer.camera.zoom = zoom
