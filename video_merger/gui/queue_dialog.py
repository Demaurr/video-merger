"""The render queue window: line jobs up, run them one or several at a time.

A thin Qt front end over :class:`video_merger.batch.BatchQueue`; every rule
about ordering, retrying and cancelling lives in the library, so a script and
this window behave the same.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from video_merger.batch import BatchJob, BatchQueue, JobEvent, JobState
from video_merger.gui.widgets import hint
from video_merger.models import MergeError

STATE_TEXT = {
    JobState.PENDING: "Waiting",
    JobState.RUNNING: "Rendering",
    JobState.DONE: "Done",
    JobState.FAILED: "Failed",
    JobState.CANCELLED: "Stopped",
}
STRUCTURAL = {"added", "removed", "moved", "requeued"}


class _Bridge(QObject):
    """Carries queue events from worker threads onto the UI thread."""

    event = Signal(object)


class QueueDialog(QDialog):
    jobs_changed = Signal(int)  # waiting + running, for the main window's button

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Render queue")
        self.resize(760, 460)
        self.setModal(False)
        self._bridge = _Bridge()
        self._bridge.event.connect(self._on_event, Qt.QueuedConnection)
        self._rows: dict[str, QTreeWidgetItem] = {}
        self._bars: dict[str, QProgressBar] = {}
        self.queue = self._new_queue(1, 0)
        self._build()
        self._update_buttons()

    # ------------------------------------------------------------------ build
    def _new_queue(self, workers: int, retries: int) -> BatchQueue:
        return BatchQueue(
            workers,
            max_attempts=retries + 1,
            paused=True,
            on_event=self._bridge.event.emit,
        )

    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.addWidget(hint(
            "Add renders from the main window with “Add to queue”, then press Start. "
            "Jobs run in order; drag-free reordering uses the arrows."))
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["#", "Video", "Status", "Progress", "Notes"])
        self.tree.setRootIsDecorated(False)
        self.tree.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tree.setUniformRowHeights(True)
        self.tree.setColumnWidth(0, 34)
        self.tree.setColumnWidth(1, 230)
        self.tree.setColumnWidth(2, 90)
        self.tree.setColumnWidth(3, 130)
        self.tree.itemSelectionChanged.connect(self._update_buttons)
        self.tree.itemDoubleClicked.connect(self._open_item)
        layout.addWidget(self.tree, 1)

        controls = QHBoxLayout()
        self.start_button = QPushButton("Start")
        self.start_button.setObjectName("primary")
        self.start_button.clicked.connect(self._toggle_running)
        self.up_button = QPushButton("▲ Up")
        self.up_button.clicked.connect(lambda: self._with_selected(self.queue.move_up))
        self.down_button = QPushButton("▼ Down")
        self.down_button.clicked.connect(lambda: self._with_selected(self.queue.move_down))
        self.remove_button = QPushButton("Remove")
        self.remove_button.clicked.connect(lambda: self._with_selected(self.queue.remove))
        self.stop_button = QPushButton("Stop job")
        self.stop_button.clicked.connect(lambda: self._with_selected(self.queue.cancel))
        self.retry_button = QPushButton("Try again")
        self.retry_button.clicked.connect(lambda: self._with_selected(self.queue.retry))
        for button in (self.start_button, self.up_button, self.down_button, self.remove_button,
                       self.stop_button, self.retry_button):
            controls.addWidget(button)
        controls.addStretch(1)
        self.retry_all_button = QPushButton("Retry all failed")
        self.retry_all_button.clicked.connect(self._retry_failed)
        self.clear_button = QPushButton("Clear finished")
        self.clear_button.clicked.connect(self._clear_finished)
        controls.addWidget(self.retry_all_button)
        controls.addWidget(self.clear_button)
        layout.addLayout(controls)

        options = QHBoxLayout()
        options.addWidget(QLabel("Render"))
        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 8)
        self.workers_spin.setToolTip(
            "How many videos to render at the same time. More is faster only if your computer "
            "has spare power (a good CPU, or a graphics card); 2 is a sensible start.")
        self.workers_spin.valueChanged.connect(self._settings_changed)
        options.addWidget(self.workers_spin)
        options.addWidget(QLabel("at a time · try a failed job again"))
        self.retries_spin = QSpinBox()
        self.retries_spin.setRange(0, 5)
        self.retries_spin.setToolTip("Automatic extra attempts when a render fails.")
        self.retries_spin.valueChanged.connect(self._settings_changed)
        options.addWidget(self.retries_spin)
        options.addWidget(QLabel("more time(s)"))
        options.addStretch(1)
        self.summary = QLabel("")
        self.summary.setObjectName("muted")
        options.addWidget(self.summary)
        layout.addLayout(options)

    # --------------------------------------------------------------- queueing
    def add_job(self, job: BatchJob) -> None:
        """Queue ``job``; raises :class:`MergeError` if it cannot be added."""
        self.queue.add(job)

    def pending_count(self) -> int:
        counts = self.queue.summary()
        return counts["pending"] + counts["running"]

    def is_busy(self) -> bool:
        return self.queue.summary()["running"] > 0

    def shutdown(self) -> None:
        self.queue.shutdown(cancel=True, timeout=8)

    # ---------------------------------------------------------------- actions
    def _selected_id(self) -> str | None:
        items = self.tree.selectedItems()
        return items[0].data(0, Qt.UserRole) if items else None

    def _with_selected(self, action) -> None:
        job_id = self._selected_id()
        if job_id is None:
            return
        try:
            action(job_id)
        except MergeError as exc:
            QMessageBox.information(self, "Render queue", str(exc))
        self._reselect(job_id)

    def _reselect(self, job_id: str) -> None:
        row = self._rows.get(job_id)
        if row is not None:
            self.tree.setCurrentItem(row)

    def _toggle_running(self) -> None:
        if self.queue.paused:
            self.queue.resume()
        else:
            self.queue.pause()
        self._update_buttons()

    def _retry_failed(self) -> None:
        try:
            self.queue.retry_failed()
        except MergeError as exc:
            QMessageBox.information(self, "Render queue", str(exc))

    def _clear_finished(self) -> None:
        self.queue.clear_finished()

    def _settings_changed(self, _value: int) -> None:
        """Worker count is fixed per queue, so changing it swaps in a new one."""
        workers, retries = self.workers_spin.value(), self.retries_spin.value()
        if workers != self.queue.max_workers:
            if self.is_busy():
                QMessageBox.information(
                    self, "Render queue", "Wait for the running renders to finish to change this.")
                self.workers_spin.blockSignals(True)
                self.workers_spin.setValue(self.queue.max_workers)
                self.workers_spin.blockSignals(False)
                return
            jobs, paused = self.queue.jobs(), self.queue.paused
            self.queue.shutdown(cancel=False)
            self.queue = self._new_queue(workers, retries)
            for job in jobs:
                self.queue.add(job)
            if not paused:
                self.queue.resume()
        self.queue.max_attempts = retries + 1
        self._update_buttons()

    def _open_item(self, item: QTreeWidgetItem, _column: int) -> None:
        job = self.queue.get(item.data(0, Qt.UserRole))
        if job.state is JobState.DONE:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(job.actual_output)))
        elif job.state in (JobState.FAILED, JobState.CANCELLED) and job.error:
            QMessageBox.warning(self, job.name, job.error)

    # ----------------------------------------------------------------- events
    def _on_event(self, event: JobEvent) -> None:
        if event.kind in STRUCTURAL or event.kind in {"idle", "paused", "resumed"}:
            self._rebuild()
        elif event.job is not None:
            self._refresh_row(event.job)
        self._update_buttons()

    def _rebuild(self) -> None:
        selected = self._selected_id()
        self.tree.clear()
        self._rows.clear()
        self._bars.clear()
        for number, job in enumerate(self.queue.jobs(), 1):
            item = QTreeWidgetItem(["", "", "", "", ""])
            item.setData(0, Qt.UserRole, job.id)
            self.tree.addTopLevelItem(item)
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setTextVisible(False)
            bar.setFixedHeight(10)
            self.tree.setItemWidget(item, 3, bar)
            self._rows[job.id], self._bars[job.id] = item, bar
            item.setText(0, str(number))
            self._refresh_row(job)
        if selected is not None:
            self._reselect(selected)

    def _refresh_row(self, job: BatchJob) -> None:
        item, bar = self._rows.get(job.id), self._bars.get(job.id)
        if item is None or bar is None:
            return
        item.setText(1, job.name)
        item.setToolTip(1, " + ".join(path.name for path in job.inputs) + f"\n→ {job.actual_output}")
        status = STATE_TEXT[job.state]
        if job.state is JobState.RUNNING:
            status = f"{status} {job.progress * 100:.0f}%"
        item.setText(2, status)
        bar.setValue(int(job.progress * 1000))
        notes = ""
        if job.state is JobState.RUNNING and job.attempts > 1:
            notes = f"attempt {job.attempts}"
        elif job.state is JobState.PENDING and job.error:
            notes = f"retrying after: {job.error}"
        elif job.state in (JobState.FAILED, JobState.CANCELLED) and job.error:
            notes = job.error
        elif job.state is JobState.DONE and job.elapsed is not None:
            notes = f"{job.elapsed:.0f}s · double-click to play"
        item.setText(4, notes.splitlines()[0] if notes else "")
        item.setToolTip(4, notes)

    def _update_buttons(self) -> None:
        counts = self.queue.summary()
        job_id = self._selected_id()
        state = None
        if job_id is not None:
            try:
                state = self.queue.get(job_id).state
            except MergeError:
                state = None
        running = counts["running"] > 0
        self.start_button.setText("Pause" if not self.queue.paused else "Start")
        self.start_button.setEnabled(counts["pending"] > 0 or running)
        for button in (self.up_button, self.down_button):
            button.setEnabled(state is JobState.PENDING)
        self.remove_button.setEnabled(state in (JobState.PENDING, JobState.DONE, JobState.FAILED,
                                                JobState.CANCELLED))
        self.stop_button.setEnabled(state in (JobState.PENDING, JobState.RUNNING))
        self.retry_button.setEnabled(state in (JobState.FAILED, JobState.CANCELLED))
        self.retry_all_button.setEnabled(counts["failed"] > 0)
        self.clear_button.setEnabled(counts["done"] + counts["failed"] + counts["cancelled"] > 0)
        self.summary.setText(
            f"{counts['pending']} waiting · {counts['running']} rendering · "
            f"{counts['done']} done · {counts['failed']} failed")
        self.jobs_changed.emit(counts["pending"] + counts["running"])

    def closeEvent(self, event) -> None:  # closing the window keeps the queue alive
        event.accept()
