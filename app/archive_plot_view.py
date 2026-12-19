"""Read-only viewer for saved chamber trends. It never issues controller commands."""

from __future__ import annotations

import bisect
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re

from PySide6.QtCore import QObject, QRectF, Qt, Signal, Slot
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from archive_plot_data import read_plot
from run_artifacts import save_run_trend
from archive_plot_image import (
    CANVAS_SIZE,
    PLOT_X_BOUNDS,
    STATE_Y_BOUNDS,
    plot_y_bounds,
    render_plot_png,
    time_domain,
)


class PlotSurface(QWidget):
    """Present exactly the exported chart, plus a screen-only cursor."""

    readout = Signal(str)

    def __init__(self, parent):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("Recorded temperature and humidity trend")
        self.image = QImage()
        self.points = []
        self.times = []
        self.x_domain = (0.0, 1.0)
        self.cursor = None
        self.states = None

    def set_plot(self, png, payload):
        points = payload["points"]
        self.states = payload.get("states")
        self.gaps = payload.get("gaps", [])
        self.gap_starts = [start for start, end in self.gaps]
        self.image = QImage.fromData(png, "PNG")
        self.points = points
        self.times = [p[0] for p in points]
        self.x_domain = time_domain(points)
        self.cursor = None
        self.update()

    def viewport(self):
        scale = min(self.width() / CANVAS_SIZE[0], self.height() / CANVAS_SIZE[1])
        width, height = CANVAS_SIZE[0] * scale, CANVAS_SIZE[1] * scale
        return QRectF(
            (self.width() - width) / 2, (self.height() - height) / 2, width, height
        )

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.white)
        if self.image.isNull():
            return
        box = self.viewport()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawImage(box, self.image)
        if self.cursor is not None:
            scale = box.width() / CANVAS_SIZE[0]
            lo, hi = self.x_domain
            fraction = (self.cursor - lo) / (hi - lo)
            x = round(
                box.left()
                + scale
                * (PLOT_X_BOUNDS[0] + fraction * (PLOT_X_BOUNDS[1] - PLOT_X_BOUNDS[0]))
            )
            painter.setPen(QPen(QColor("#657778"), 1, Qt.PenStyle.DashLine))
            for top, bottom in plot_y_bounds(self.states) + (
                STATE_Y_BOUNDS if self.states is not None else ()
            ):
                painter.drawLine(
                    x,
                    round(box.top() + top * scale),
                    x,
                    round(box.top() + bottom * scale),
                )

    def mouseMoveEvent(self, event):
        if not self.times:
            return
        box = self.viewport()
        if not box.width():
            return
        scale = CANVAS_SIZE[0] / box.width()
        x = (event.position().x() - box.left()) * scale
        y = (event.position().y() - box.top()) * scale
        over_states = self.states is not None and any(
            a <= y <= b for a, b in STATE_Y_BOUNDS
        )
        over_curve = any(a <= y <= b for a, b in plot_y_bounds(self.states))
        if not (
            PLOT_X_BOUNDS[0] <= x <= PLOT_X_BOUNDS[1] and (over_states or over_curve)
        ):
            self.leaveEvent(event)
            return
        lo, hi = self.x_domain
        t = lo + (hi - lo) * (x - PLOT_X_BOUNDS[0]) / (
            PLOT_X_BOUNDS[1] - PLOT_X_BOUNDS[0]
        )
        gap = bisect.bisect_left(self.gap_starts, t) - 1
        if gap >= 0 and t < self.gaps[gap][1]:
            self.cursor = t
            self.readout.emit("No recorded sample in this interval")
            self.update()
            return
        if over_states:
            observed = self.states.nearest_time(t)
            self.cursor = observed
            if observed is None:
                self.readout.emit("No recorded sample in this interval")
            else:
                self.readout.emit(
                    f"Elapsed {observed:g} s    |    " + self._flags(observed)
                )
            self.update()
            return
        i = min(len(self.times) - 1, bisect.bisect_left(self.times, t))
        if i and t - self.times[i - 1] < self.times[i] - t:
            i -= 1
        # A gap sentinel may share a timestamp with its returning observation.
        i = bisect.bisect_right(self.times, self.times[i]) - 1
        elapsed, temp, rh = self.points[i]
        self.cursor = elapsed
        temperature = "—" if temp is None else f"{temp:.2f} °C"
        humidity = "—" if rh is None else f"{rh:.2f}% RH"
        sample_text = f"Elapsed {elapsed:g} s    ·    {temperature}    ·    {humidity}"
        if self.states is not None:
            sample_text += "    |    " + self._flags(elapsed)
        self.readout.emit(sample_text)
        self.update()

    def _flags(self, elapsed):
        names = ("Cool", "Heat", "Dry", "Mist")
        return "   ".join(
            f"{name}: {value}" for name, value in zip(names, self.states.at(elapsed))
        )

    def leaveEvent(self, _event):
        if self.cursor is not None:
            self.cursor = None
            self.readout.emit("")
            self.update()


class PlotWindow(QDialog):
    def __init__(self):
        super().__init__()
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setWindowTitle("Evapo-Rate · Trend")
        self.setAccessibleName("Evapo-Rate · Trend")
        self.setMinimumSize(640, 425)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1000, screen.width()), min(730, screen.height()))
        self.setStyleSheet("""
            QDialog { background:#ffffff; color:#18272b; }
            QLabel { color:#48585b; }
            QPushButton { background:#ffffff; color:#243537; border:1px solid #c3cdcc; border-radius:5px; padding:7px 15px; }
            QPushButton:focus { border:2px solid #326d67; }
            QPushButton:hover { background:#f1f6f4; }
            QPushButton#save { background:#006b64; color:white; border:1px solid #006b64; }
            QPushButton#save:hover { background:#005450; }
            QPushButton#save:disabled { background:#c5d9d6; border-color:#c5d9d6; }
            QPushButton:disabled { color:#9aa6a5; border-color:#e1e6e5; }
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 8)
        layout.setSpacing(3)
        bar = QHBoxLayout()
        self.back = QPushButton("Back to dashboard")
        self.back.setAutoDefault(False)
        self.back.clicked.connect(self.close)
        self.copy = QPushButton("Copy plot")
        self.copy.setAutoDefault(False)
        self.copy.setShortcut("Ctrl+C")
        self.copy.setToolTip("Copy the full PNG image to the clipboard (Ctrl+C)")
        self.copy.clicked.connect(self.copy_plot)
        self.save = QPushButton("Save plot…")
        self.save.setObjectName("save")
        self.save.setShortcut("Ctrl+S")
        self.save.setToolTip("Save a 2400 × 1500 PNG (Ctrl+S)")
        self.save.setAccessibleName("Save trend plot as PNG")
        self.save.setAutoDefault(False)
        bar.addWidget(self.back)
        bar.addStretch()
        bar.addWidget(self.copy)
        bar.addWidget(self.save)
        layout.addLayout(bar)
        self.surface = PlotSurface(self)
        layout.addWidget(self.surface, 1)
        self.feedback = QLabel()
        self.feedback.setMinimumHeight(28)
        self.feedback.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum
        )
        self.feedback.setWordWrap(True)
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.feedback)
        self.status = ""
        self.surface.readout.connect(
            lambda text: self.feedback.setText(text or self.status)
        )
        self.png = None
        self.title = ""

    @Slot()
    def copy_plot(self):
        if self.png:
            QApplication.clipboard().setImage(self.surface.image)
            self.feedback.setText("Plot copied. Paste it into your document or slides.")

    def pending(self, title):
        self.title = title
        self.png = None
        self.save.setEnabled(False)
        self.copy.setEnabled(False)
        self.surface.hide()
        self.status = "Loading " + title + "…"
        self.feedback.setText(self.status)
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def loaded(self, payload, image):
        self.png = image
        self.title = payload["title"]
        self.surface.set_plot(image, payload)
        self.surface.show()
        self.save.setEnabled(True)
        self.copy.setEnabled(True)
        elapsed = payload["points"][-1][0] - payload["points"][0][0]
        duration = f"{elapsed:.1f} s" if elapsed < 60 else f"{elapsed / 60:.1f} min"
        self.status = f"{payload['rows']:,} samples    ·    {duration}    ·    Move over the plot for readings"
        self.feedback.setText(self.status)

    def failed(self, message):
        self.status = message
        self.feedback.setText(message)


class ArchivePlots(QObject):
    """Async presentation work is isolated from sampling, Stop and control queues."""

    _ready = Signal(int, object, object, str)
    reportReady = Signal(str, bool)

    def __init__(self, dashboard, write_file, parent=None):
        super().__init__(parent)
        self.dashboard = dashboard
        self.write_file = write_file
        self.view = PlotWindow()
        self.view.save.clicked.connect(self.savePlot)
        self.dialogs = []
        self.generation = 0
        self.pending = None
        self.closed = False
        self.return_to_main = None
        self.view.finished.connect(self._return_to_dashboard)
        self.last_dir = Path.home() / "Documents"
        self.save_dir = self.last_dir
        self.reports = ThreadPoolExecutor(max_workers=1, thread_name_prefix="run-png")
        self.worker = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="r51-archive"
        )
        self._ready.connect(self._receive, Qt.ConnectionType.QueuedConnection)

    @Slot(str)
    def saveCompletedRun(self, run_id):
        # Reporting has its own queue, outside control, data capture and interactive loading.
        if self.closed:
            return

        def publish():
            try:
                self.dashboard.ensure_run_saved(run_id)
                folder = self.dashboard.run_path(run_id)
                save_run_trend(folder)
                self.reportReady.emit(f"Run saved. Find trend.png in {run_id}.", False)
            except Exception as exc:
                self.reportReady.emit(
                    f"Recording kept. Could not create the automatic plot: {exc}", True
                )

        self.reports.submit(publish)

    def _return_to_dashboard(self, _code):
        if self.return_to_main and not self.closed:
            self.return_to_main()

    def _load(self, title, operation):
        if self.closed:
            return
        self.generation += 1
        generation = self.generation
        if self.pending is not None:
            self.pending.cancel()
        self.view.pending(title)

        def prepare():
            try:
                payload = operation()
                image = render_plot_png(payload)
                self._ready.emit(generation, payload, image, "")
            except Exception as error:
                self._ready.emit(generation, None, None, str(error))

        self.pending = self.worker.submit(prepare)

    @Slot(int, object, object, str)
    def _receive(self, generation, payload, image, error):
        if self.closed or generation != self.generation:
            return
        self.pending = None
        if error:
            self.view.failed(error)
        else:
            self.view.loaded(payload, image)

    @Slot(str)
    def plotRun(self, run_id):
        title = "Run " + run_id

        def read_saved():
            # Only capture the length while the recorder owns its write lock.
            # The lengthy parse occurs independently of the acquisition thread.
            with self.dashboard.log_lock:
                path = self.dashboard.run_path(run_id) / "samples.csv"
                limit = path.stat().st_size
            return read_plot(path, title, byte_limit=limit)

        self._load(title, read_saved)

    def _dialog(self, dialog, accept):
        dialog.setWindowModality(Qt.WindowModality.NonModal)
        self.dialogs.append(dialog)
        dialog.accepted.connect(accept)

        def finished(_code):
            self.dialogs.remove(dialog)
            dialog.deleteLater()

        dialog.finished.connect(finished)
        dialog.show()

    def openPath(self, path):
        self._load(path.name, lambda: read_plot(path, path.name))

    @Slot()
    def openCsv(self):
        dialog = QFileDialog(None, "Open CSV trend", str(self.last_dir))
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptOpen)
        dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
        dialog.setNameFilter("CSV files (*.csv *.CSV);;All files (*)")

        def selected():
            files = dialog.selectedFiles()
            if files:
                path = Path(files[0])
                self.last_dir = path.parent
                self.openPath(path)

        self._dialog(dialog, selected)

    @Slot()
    def savePlot(self):
        image = self.view.png
        if not image:
            return
        basename = (
            re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(self.view.title).stem).strip(
                " ."
            )
            or "Chamber"
        )
        dialog = QFileDialog(self.view, "Save trend plot", str(self.save_dir))
        dialog.setOption(QFileDialog.Option.DontUseNativeDialog, True)
        dialog.setOption(QFileDialog.Option.DontConfirmOverwrite, True)
        dialog.setAcceptMode(QFileDialog.AcceptMode.AcceptSave)
        dialog.setFileMode(QFileDialog.FileMode.AnyFile)
        dialog.setNameFilter("PNG images (*.png)")
        dialog.setDefaultSuffix("png")
        dialog.selectFile(basename + " - trend.png")

        def write(path):
            try:
                if path.suffix.lower() != ".png":
                    raise ValueError("Choose a filename ending in .png.")
                self.write_file(path, image)
                self.save_dir = path.parent
                if self.view.png is not image:
                    return
                self.view.status = "Saved " + str(path)
            except (OSError, ValueError) as error:
                self.view.status = "Could not save plot: " + str(error)
            self.view.feedback.setText(self.view.status)

        def selected():
            files = dialog.selectedFiles()
            if not files:
                return
            path = Path(files[0])
            if not path.exists() or path.suffix.lower() != ".png":
                write(path)
                return
            confirm = QMessageBox(
                QMessageBox.Icon.Question,
                "Replace plot?",
                "Replace the existing plot?\n" + str(path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                self.view,
            )
            confirm.setDefaultButton(QMessageBox.StandardButton.No)
            self._dialog(confirm, lambda: None)
            confirm.finished.connect(
                lambda result: (
                    write(path) if result == QMessageBox.StandardButton.Yes else None
                )
            )

        self._dialog(dialog, selected)

    def dispose(self):
        self.closed = True
        for item in self.dialogs[:]:
            item.close()
        self.view.close()
        self.worker.shutdown(wait=True, cancel_futures=True)
        self.reports.shutdown(wait=True)
