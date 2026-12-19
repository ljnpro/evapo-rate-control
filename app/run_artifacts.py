"""Reporting for completed runs. No controller calls or GUI operations here."""

from pathlib import Path
import os
import tempfile

from archive_plot_data import read_plot
from archive_plot_image import render_plot_png


def completed_run(state):
    """Only an acknowledged Stop & Save with no outstanding data may publish a report."""
    run = state.get("run") or {}
    if (
        state.get("recording")
        or state.get("control_running")
        or not state.get("safety", {}).get("stop_confirmed")
        or state.get("storage_warning")
        or state.get("storage_buffered_samples")
        or state.get("storage_lost_samples")
        or state.get("error")
        or run.get("status") != "stopped"
        or not run.get("samples")
    ):
        return None
    return run.get("id")


def save_run_trend(directory: Path) -> Path:
    """Commit a complete PNG, never overwrite an operator file, even across retries."""
    out = directory / "trend.png"
    if out.exists():
        raise FileExistsError(
            "trend.png already exists. Use Save plot to choose a new name."
        )
    payload = read_plot(directory / "samples.csv", "Run " + directory.name)
    image = render_plot_png(payload)
    with tempfile.NamedTemporaryFile(
        dir=directory, suffix=".tmp", delete=False
    ) as temp:
        scratch = Path(temp.name)
        try:
            temp.write(image)
            temp.flush()
            os.fsync(temp.fileno())
        except Exception:
            temp.close()
            scratch.unlink(missing_ok=True)
            raise
    try:
        if os.name == "nt":
            # Windows rename is non-replacing. os.replace would clobber an existing image.
            scratch.rename(out)
        else:
            os.link(scratch, out)
    finally:
        scratch.unlink(missing_ok=True)
    return out
