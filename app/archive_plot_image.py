"""Draw the read-only in-app trend and its matching, printable PNG."""

from __future__ import annotations

import math

from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
)

# The page is designed at 960 x 600 and rendered at 2.5x. Both charts share
# these x bounds; the archive window uses the published pixel positions for its cursor.
SCALE = 2.5
CANVAS_SIZE = (2400, 1500)
PLOT_X_BOUNDS = (215, 2290)
PLOT_Y_BOUNDS = ((295, 665), (860, 1230))
STATEFUL_PLOT_Y_BOUNDS = ((250, 530), (660, 940))
# Hover bounds are in physical pixels, like the two plot rectangles.
STATE_Y_BOUNDS = ((1070, 1120), (1125, 1175), (1180, 1230), (1235, 1285))
STATE_ON = "#26343a"
STATE_OFF = "#809092"


def plot_y_bounds(states=None):
    return PLOT_Y_BOUNDS if states is None else STATEFUL_PLOT_Y_BOUNDS


LEFT, RIGHT = (v / SCALE for v in PLOT_X_BOUNDS)
INK = "#26343a"
MUTED = "#48565c"
RULE = "#8d989a"
GRID = "#dce2e2"
TEAL = "#006b69"


def _number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def time_domain(points):
    """Elapsed-second domain shared by the drawing and interactive cursor."""
    times = [
        row[0]
        for row in points
        if row is not None and len(row) >= 3 and _number(row[0])
    ]
    if not times:
        raise ValueError("No rows with a usable time were found.")
    first, last = min(times), max(times)
    if first == last:
        first, last = (max(0.0, first - 0.5) if first >= 0 else first - 0.5), last + 0.5
    return first, last


def _step(rough):
    decade = 10.0 ** math.floor(math.log10(rough))
    return next(
        factor * decade for factor in (1, 2, 2.5, 5, 10) if factor >= rough / decade
    )


def _ticks(low, high, step):
    start = math.ceil(low / step - 1e-9)
    end = math.floor(high / step + 1e-9)
    return [i * step for i in range(start, end + 1)]


def _axis(values, humidity):
    low, high = min(values), max(values)
    span = max(high - low, 1.0 if humidity else 0.4)
    center = low + (high - low) / 2
    step = _step(span / 4)
    bottom = math.floor((center - 0.54 * span) / step) * step
    top = math.ceil((center + 0.54 * span) / step) * step
    if humidity and low >= 0 and high <= 100:
        bottom, top = max(0.0, bottom), min(100.0, top)
    return bottom, top, _ticks(bottom, top, step)


def _label(value):
    return f"{value:.6g}" if abs(value) > 1e-10 else "0"


def _font(size, bold=False):
    font = QFont(QGuiApplication.font())
    font.setPixelSize(size)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return font


def _text(
    painter,
    bounds,
    text,
    *,
    size=13,
    color=INK,
    flags=Qt.AlignmentFlag.AlignLeft,
    bold=False,
):
    painter.setFont(_font(size, bold))
    painter.setPen(QColor(color))
    painter.drawText(QRectF(*bounds), flags | Qt.AlignmentFlag.AlignVCenter, text)


def _line(painter, a, b, color, width=1):
    painter.setPen(QPen(QColor(color), width))
    painter.drawLine(QPointF(*a), QPointF(*b))


def _series(painter, points, column, at_x, at_y, color):
    """Break the line at missing values. A one-sample segment remains visible."""
    path = QPainterPath()
    isolated = []
    count = 0
    last = None
    last_time = None
    for row in points:
        usable = (
            row is not None
            and len(row) > column
            and _number(row[0])
            and _number(row[column])
        )
        if not usable or (last_time is not None and row[0] < last_time):
            if count == 1:
                isolated.append(last)
            count, last_time = 0, None
            if not usable:
                continue
        last = QPointF(at_x(row[0]), at_y(row[column]))
        if count == 0:
            path.moveTo(last)
        else:
            path.lineTo(last)
        count += 1
        last_time = row[0]
    if count == 1:
        isolated.append(last)
    pen = QPen(
        QColor(color),
        2.2,
        Qt.PenStyle.SolidLine,
        Qt.PenCapStyle.RoundCap,
        Qt.PenJoinStyle.RoundJoin,
    )
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPath(path)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(color))
    for point in isolated:
        painter.drawEllipse(point, 2.8, 2.8)


def _target_line(painter, changes, stop, at_x, at_y):
    """Piecewise-constant setpoints, including explicit off periods and gaps."""
    pen = QPen(QColor("#9B5821"), 1.5, Qt.PenStyle.DashLine)
    painter.setPen(pen)
    for i, (start, value) in enumerate(changes):
        if value is None:
            continue
        end, following = changes[i + 1] if i + 1 < len(changes) else (stop, None)
        painter.drawLine(
            QPointF(at_x(start), at_y(value)), QPointF(at_x(end), at_y(value))
        )
        if following is not None:
            painter.drawLine(
                QPointF(at_x(end), at_y(value)), QPointF(at_x(end), at_y(following))
            )


def _output_strips(painter, states, low_time, high_time, tick_times, at_x):
    from archive_plot_states import OFF, ON

    _text(painter, (LEFT, 389, 290, 28), "Subsystem output", size=17, bold=True)
    # Line weight keeps the two states distinguishable in grayscale.
    _line(painter, (594, 404), (613, 404), STATE_ON, 6)
    _text(painter, (619, 393, 29, 22), "On", size=12)
    _line(painter, (658, 404), (680, 404), STATE_OFF, 1.8)
    _text(painter, (686, 393, 33, 22), "Off", size=12)
    _text(
        painter, (729, 393, RIGHT - 729, 22), "Gap = no reading", size=12, color=MUTED
    )
    for timestamp in tick_times:
        x = at_x(timestamp)
        _line(painter, (x, 424), (x, 516), GRID, 0.7)

    # Query at native image resolution before drawing. A short ON pulse that
    # occupies less than one screen pixel is retained as an event dot.
    width = PLOT_X_BOUNDS[1] - PLOT_X_BOUNDS[0]
    tracks = states.pixel_bins(low_time, high_time, width)
    for name, bounds, values in zip(
        ("Cooling", "Heating", "Drying", "Humidifying"), STATE_Y_BOUNDS, tracks
    ):
        y = (bounds[0] + bounds[1]) / (2 * SCALE)
        _text(
            painter,
            (1, y - 10, LEFT - 10, 20),
            name,
            size=12,
            flags=Qt.AlignmentFlag.AlignRight,
        )
        start = 0
        for end in range(1, len(values) + 1):
            if end != len(values) and values[end] == values[start]:
                continue
            code = values[start]
            x0 = LEFT + start / SCALE
            x1 = LEFT + end / SCALE
            if code == OFF:
                painter.fillRect(QRectF(x0, y - 0.9, x1 - x0, 1.8), QColor(STATE_OFF))
            elif code == ON:
                if x1 - x0 < 3:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(STATE_ON))
                    painter.drawEllipse(QPointF((x0 + x1) / 2, y), 2.9, 2.9)
                else:
                    painter.fillRect(
                        QRectF(x0, y - 3.2, x1 - x0, 6.4), QColor(STATE_ON)
                    )
            start = end
    _line(painter, (LEFT, 516), (RIGHT, 516), RULE)
    return 516


def render_plot_png(payload):
    """Return PNG bytes for {title, points:[[elapsed_seconds, temp, rh], ...]}.

    None in either measurement marks a gap in that line. A running Qt GUI
    application provides font metrics; the QImage may be painted offscreen.
    """
    if QGuiApplication.instance() is None:
        raise RuntimeError("The trend renderer needs a running Qt application.")
    points = payload["points"]
    low_time, high_time = time_domain(points)
    if not any(
        row is not None
        and len(row) >= 3
        and _number(row[0])
        and (_number(row[1]) or _number(row[2]))
        for row in points
    ):
        raise ValueError("No temperature or humidity readings are available to plot.")
    states = payload.get("states")
    title = str(payload.get("title") or "Recorded run")
    image = QImage(*CANVAS_SIZE, QImage.Format.Format_RGB32)
    image.fill(QColor("white"))
    image.setDotsPerMeterX(11811)
    image.setDotsPerMeterY(11811)
    image.setText("Title", title)
    painter = QPainter(image)
    try:
        painter.scale(SCALE, SCALE)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        header_y = 5 if states is not None else 17
        _text(
            painter,
            (40, header_y, 882, 36),
            "Air temperature and humidity",
            size=25,
            bold=True,
        )
        source = QFontMetricsF(_font(14)).elidedText(
            title, Qt.TextElideMode.ElideMiddle, 650
        )
        count = payload.get("rows")
        stats = f"{count:,} samples" if count else ""
        if payload.get("simulation"):
            stats = "Simulation   /   " + stats
        _text(
            painter,
            (655, header_y + 2, 260, 30),
            stats,
            size=14,
            color=TEAL,
            flags=Qt.AlignmentFlag.AlignRight,
            bold=True,
        )
        _text(painter, (41, header_y + 36, 880, 21), source, size=14, color=MUTED)
        span = high_time - low_time
        unit, divisor = (
            ("h", 3600.0)
            if span >= 7200
            else (("min", 60.0) if span >= 180 else ("s", 1.0))
        )
        xticks = _ticks(
            low_time / divisor, high_time / divisor, _step(span / divisor / 6)
        )

        def at_x(timestamp):
            return LEFT + (timestamp - low_time) / span * (RIGHT - LEFT)

        for index, (column, panel_name, color) in enumerate(
            ((1, "Temperature (°C)", INK), (2, "Relative humidity (%)", TEAL))
        ):
            top, base = (v / SCALE for v in plot_y_bounds(states)[index])
            _text(
                painter,
                (LEFT, top - 37, RIGHT - LEFT, 28),
                panel_name,
                size=17,
                bold=True,
                color=color,
            )
            values = [
                row[column]
                for row in points
                if row is not None
                and len(row) >= 3
                and _number(row[0])
                and _number(row[column])
            ]
            for tick in xticks:
                x = at_x(tick * divisor)
                _line(painter, (x, top), (x, base), GRID, 0.7)
            changes = payload.get("targets", ((), ()))[index]
            targets = [v for _, v in changes if v is not None]
            if values:
                bottom, ceil, yticks = _axis(values + targets, column == 2)
                if targets:
                    _text(
                        painter,
                        (695, top - 37, 221, 28),
                        "Dashed line: target",
                        size=13,
                        color="#91521C",
                        flags=Qt.AlignmentFlag.AlignRight,
                    )

                def at_y(value):
                    return base - (value - bottom) / (ceil - bottom) * (base - top)

                for tick in yticks:
                    y = at_y(tick)
                    _line(painter, (LEFT, y), (RIGHT, y), GRID, 0.8)
                    _text(
                        painter,
                        (4, y - 11, LEFT - 15, 22),
                        _label(tick),
                        color=MUTED,
                        flags=Qt.AlignmentFlag.AlignRight,
                    )
            else:
                _text(
                    painter,
                    (LEFT, top, RIGHT - LEFT, base - top),
                    "No valid readings",
                    color=MUTED,
                    flags=Qt.AlignmentFlag.AlignCenter,
                )
            _line(painter, (LEFT, top), (LEFT, base), RULE)
            _line(painter, (LEFT, base), (RIGHT, base), RULE)
            if values:
                painter.save()
                painter.setClipRect(
                    QRectF(LEFT - 3, top - 3, RIGHT - LEFT + 6, base - top + 6)
                )
                if targets:
                    _target_line(painter, changes, high_time, at_x, at_y)
                _series(painter, points, column, at_x, at_y, color)
                painter.restore()
        if states is not None:
            base = _output_strips(
                painter,
                states,
                low_time,
                high_time,
                [tick * divisor for tick in xticks],
                at_x,
            )
        for tick in xticks:
            x = at_x(tick * divisor)
            _text(
                painter,
                (x - 36, base + 7, 72, 20),
                _label(tick),
                color=MUTED,
                flags=Qt.AlignmentFlag.AlignCenter,
            )
        _text(
            painter,
            (LEFT, base + 35, RIGHT - LEFT, 26),
            f"Elapsed time ({unit})",
            size=15,
            flags=Qt.AlignmentFlag.AlignCenter,
        )
    finally:
        painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not image.save(buffer, "PNG"):
        raise OSError("The trend image could not be encoded as PNG.")
    return bytes(buffer.data())
