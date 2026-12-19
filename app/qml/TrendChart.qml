import QtQuick
import QtQuick.Controls.Basic

// Borderless trend lane for one group: the pair average (the controlled
// value) with a soft fill, the group target as steps, and optionally the two
// raw channel curves.
// - Targets come from each row's own target key; a removed target leaves a gap.
// - `smoothing` affects only the displayed PV curves (series.dm/da/db). Raw
//   values (series.m/a/b), targets, revision markers and the tooltip are never
//   smoothed. A row's average exists only when both readings are valid.
// - `cursorTime` draws a shared crosshair (linked lanes); `hoverTime` reports
//   this lane's cursor so the readouts can show that moment.
// Plot data is rebuilt and repainted only when its inputs change.
Item {
    id: chart

    property string title
    property string unit
    property var samples: []
    property string keyA
    property string keyB
    // Per-row group target (number|null) and explicit enable flag.
    property string targetKey
    property string enabledKey
    // Legacy rows without targetKey: equal raw SPs stand in for the target.
    property string spKeyA
    property string spKeyB
    property string labelA
    property string labelB
    property color colorA
    property color colorB
    property color accent: theme.ink
    property int decimals: 1
    property real minSpan: 2
    property real fallbackMin: 0
    property real fallbackMax: 100
    property real fixedTickStep: 25
    property bool smoothing: true
    property bool showChannels: false
    property real cursorTime: NaN
    readonly property real hoverTime: readout.at >= 0 ? series.t[readout.at] : NaN
    readonly property Theme theme: Theme {}

    // t: ms; a/b/m: raw PV and mean; da/db/dm: displayed; tg: target (NaN = off).
    property var series: ({ t: [], a: [], b: [], m: [], da: [], db: [], dm: [], tg: [], rev: [], marks: [], hasTarget: false })
    property real xMin: 0
    property real xMax: 60000
    property real yMin: fallbackMin
    property real yMax: fallbackMax
    property var yTicks: []
    property var xTicks: []
    property bool outsideScale: false
    property real rawMinimum: NaN
    property real rawMaximum: NaN
    readonly property int count: series.t.length
    readonly property real gapMs: 15000
    // A 10-second display EMA softens short oscillations without replacing
    // measurements, altering the controller, or drawing an artificial plateau.
    readonly property real smoothTauMs: 10000

    implicitHeight: 260

    Accessible.role: Accessible.Chart
    Accessible.name: title + " chart, average" + (showChannels ? " and channels" : "") + ", " + count + " samples, "
                     + (smoothing ? "smoothed" : "raw")

    onSamplesChanged: rebuild()
    onFallbackMinChanged: rebuild()
    onFallbackMaxChanged: rebuild()
    onFixedTickStepChanged: rebuild()
    onWidthChanged: rebuild()
    onSmoothingChanged: {
        rebuild()
        modeFade.restart()
    }
    onShowChannelsChanged: {
        rebuild()
        modeFade.restart()
    }
    Component.onCompleted: rebuild()

    function num(v) { return typeof v === "number" && isFinite(v) ? v : NaN }

    function rowTarget(row) {
        if (row[enabledKey] === false)
            return NaN
        if (targetKey in row)
            return num(row[targetKey])
        var a = num(row[spKeyA]), b = num(row[spKeyB])
        return a === a && b === b && Math.abs(a - b) < 1e-9 ? a : NaN
    }

    function sameValue(x, y) { return (x !== x && y !== y) || Math.abs(x - y) < 1e-9 }

    // --- Display smoothing: pure functions over (t, values); NaN breaks. ---
    function median3(p, c, n) { return Math.max(Math.min(p, c), Math.min(Math.max(p, c), n)) }

    // Replace a single-sample excursion when both neighbours agree closely and
    // lie within the same unbroken segment. Endpoints are left untouched.
    function rejectSpikes(t, values, gap) {
        var out = values.slice()
        for (var i = 1; i + 1 < values.length; ++i) {
            var p = values[i - 1], c = values[i], n = values[i + 1]
            if (p !== p || c !== c || n !== n)
                continue
            if (t[i] - t[i - 1] > gap || t[i + 1] - t[i] > gap)
                continue
            var dp = c - p, dn = c - n
            if (dp * dn <= 0)
                continue
            if (2 * Math.abs(n - p) >= Math.min(Math.abs(dp), Math.abs(dn)))
                continue
            out[i] = median3(p, c, n)
        }
        return out
    }

    // Time-aware EMA, reset at NaN rows, gaps > gap and non-increasing time.
    // Output stays within the input range (no overshoot).
    function emaSmooth(t, values, gap, tauMs) {
        var out = new Array(values.length)
        var prev = NaN, prevT = 0
        for (var i = 0; i < values.length; ++i) {
            var v = values[i]
            if (v !== v) {
                out[i] = NaN
                prev = NaN
                continue
            }
            var dt = t[i] - prevT
            if (prev !== prev || dt > gap || dt <= 0)
                prev = v
            else
                prev = prev + (1 - Math.exp(-dt / tauMs)) * (v - prev)
            out[i] = prev
            prevT = t[i]
        }
        return out
    }

    function smoothValues(t, values) { return emaSmooth(t, rejectSpikes(t, values, gapMs), gapMs, smoothTauMs) }

    function niceStep(raw) {
        if (!(raw > 0))
            return 1
        var mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10))
        var f = raw / mag
        return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * mag
    }

    function rebuild() {
        var s = Array.isArray(samples) ? samples : []
        var n = s.length
        var t = new Array(n), a = new Array(n), b = new Array(n), m = new Array(n), tg = new Array(n), rev = new Array(n)
        var marks = []
        var hasTarget = false
        for (var i = 0; i < n; ++i) {
            var row = s[i] || {}
            var ts = Date.parse(row.timestamp)
            if (!isFinite(ts))
                ts = i > 0 ? t[i - 1] + 1000 : 0
            t[i] = ts
            var ok = row.valid !== false
            a[i] = ok ? num(row[keyA]) : NaN
            b[i] = ok ? num(row[keyB]) : NaN
            m[i] = a[i] === a[i] && b[i] === b[i] ? (a[i] + b[i]) / 2 : NaN
            // The target is configured intent, independent of sensor validity.
            tg[i] = rowTarget(row)
            rev[i] = num(row.target_revision)
            if (tg[i] === tg[i])
                hasTarget = true
            // Mark revisions that changed this group's target.
            if (i > 0 && rev[i] === rev[i] && rev[i - 1] === rev[i - 1] && rev[i] !== rev[i - 1]
                    && !sameValue(tg[i], tg[i - 1]))
                marks.push(ts)
        }
        var da = smoothing ? smoothValues(t, a) : a
        var db = smoothing ? smoothValues(t, b) : b
        var dm = smoothing ? smoothValues(t, m) : m

        // Fixed full-scale axes never auto-zoom. Inspect RAW values as well as
        // targets so smoothing cannot hide an out-of-scale measurement.
        var lo = Infinity, hi = -Infinity
        var lists = showChannels ? [m, tg, a, b] : [m, tg]
        for (var l = 0; l < lists.length; ++l) {
            var list = lists[l]
            for (var k = 0; k < n; ++k) {
                var v0 = list[k]
                if (v0 === v0) {
                    if (v0 < lo) lo = v0
                    if (v0 > hi) hi = v0
                }
            }
        }
        rawMinimum = isFinite(lo) ? lo : NaN
        rawMaximum = isFinite(hi) ? hi : NaN
        outsideScale = isFinite(lo) && (lo < fallbackMin || hi > fallbackMax)
        var y0 = fallbackMin, y1 = fallbackMax
        var step = fixedTickStep > 0 ? fixedTickStep : niceStep((y1 - y0) / 4)
        var yt = [{ value: y0, label: String(y0) }]
        for (var v = Math.ceil(y0 / step) * step; v < y1; v += step) {
            if (v > y0)
                yt.push({ value: v, label: String(v) })
        }
        yt.push({ value: y1, label: String(y1) })

        var x0 = n ? t[0] : Date.now()
        var x1 = n ? t[n - 1] : x0 + 60000
        if (x1 - x0 < 60000)
            x1 = x0 + 60000
        var steps = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 14400]
        var xs = steps[steps.length - 1] * 1000
        var maxTimeTicks = Math.max(2, Math.min(5, Math.floor((width - 44) / 100)))
        for (var j = 0; j < steps.length; ++j) {
            if ((x1 - x0) / (steps[j] * 1000) <= maxTimeTicks) {
                xs = steps[j] * 1000
                break
            }
        }
        var xt = []
        for (var tx = Math.ceil(x0 / xs) * xs; tx <= x1; tx += xs)
            xt.push({ value: tx, label: theme.clock(tx, xs < 60000) })

        xMin = x0
        xMax = x1
        yMin = y0
        yMax = y1
        yTicks = yt
        xTicks = xt
        series = { t: t, a: a, b: b, m: m, da: da, db: db, dm: dm, tg: tg, rev: rev, marks: marks, hasTarget: hasTarget }
        canvas.requestPaint()
    }

    function mapX(t, w) { return (t - xMin) / Math.max(1, xMax - xMin) * w }
    function mapY(v, h) { return h - (v - yMin) / Math.max(1e-9, yMax - yMin) * h }

    function nearestIndex(px, w) {
        return indexAtTime(xMin + px / Math.max(1, w) * (xMax - xMin))
    }
    function indexAtTime(target) {
        var t = series.t
        if (!t.length || target !== target)
            return -1
        var lo = 0, hi = t.length - 1
        while (hi - lo > 1) {
            var mid = (lo + hi) >> 1
            if (t[mid] < target) lo = mid; else hi = mid
        }
        return Math.abs(t[lo] - target) <= Math.abs(t[hi] - target) ? lo : hi
    }
    function rgba(c, a) { return "rgba(" + Math.round(c.r * 255) + "," + Math.round(c.g * 255) + "," + Math.round(c.b * 255) + "," + a + ")" }

    // Continuous runs of a series (split at NaN and at long time gaps).
    function runs(values) {
        var t = series.t, out = [], cur = null, prevT = 0
        for (var i = 0; i < values.length; ++i) {
            var v = values[i]
            if (v !== v) {
                cur = null
                continue
            }
            if (!cur || t[i] - prevT > gapMs) {
                cur = []
                out.push(cur)
            }
            cur.push(i)
            prevT = t[i]
        }
        return out
    }

    function drawLine(ctx, values, w, h, style, width) {
        var t = series.t, segs = runs(values)
        ctx.save()
        ctx.strokeStyle = style
        ctx.fillStyle = style
        ctx.lineWidth = width
        ctx.lineJoin = "round"
        ctx.lineCap = "round"
        for (var s = 0; s < segs.length; ++s) {
            var seg = segs[s]
            if (seg.length === 1) {
                ctx.fillRect(mapX(t[seg[0]], w) - 1, mapY(values[seg[0]], h) - 1, 2, 2)
                continue
            }
            ctx.beginPath()
            for (var k = 0; k < seg.length; ++k) {
                var x = mapX(t[seg[k]], w), y = mapY(values[seg[k]], h)
                if (k === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y)
            }
            ctx.stroke()
        }
        ctx.restore()
    }

    // Soft fill under the average, fading toward the baseline.
    function drawArea(ctx, values, w, h) {
        var t = series.t, segs = runs(values)
        var g = ctx.createLinearGradient(0, 0, 0, h)
        g.addColorStop(0, rgba(accent, 0.10))
        g.addColorStop(1, rgba(accent, 0))
        ctx.save()
        ctx.fillStyle = g
        for (var s = 0; s < segs.length; ++s) {
            var seg = segs[s]
            if (seg.length < 2)
                continue
            ctx.beginPath()
            ctx.moveTo(mapX(t[seg[0]], w), h)
            for (var k = 0; k < seg.length; ++k)
                ctx.lineTo(mapX(t[seg[k]], w), mapY(values[seg[k]], h))
            ctx.lineTo(mapX(t[seg[seg.length - 1]], w), h)
            ctx.closePath()
            ctx.fill()
        }
        ctx.restore()
    }

    // Step line: each value holds until the next row's timestamp, then moves
    // vertically. A removed target ends at its removal row; re-adding starts
    // a fresh segment.
    function drawSteps(ctx, values, w, h, style) {
        var t = series.t
        ctx.save()
        ctx.strokeStyle = style
        ctx.lineWidth = 1.25
        ctx.lineJoin = "miter"
        if (typeof ctx.setLineDash === "function")
            ctx.setLineDash([5, 4])
        ctx.beginPath()
        var open = false, prevY = 0, prevT = 0
        for (var i = 0; i < values.length; ++i) {
            var v = values[i]
            var x = mapX(t[i], w)
            if (v !== v) {
                if (open && t[i] - prevT <= gapMs)
                    ctx.lineTo(x, prevY)
                open = false
                continue
            }
            var y = mapY(v, h)
            if (!open || t[i] - prevT > gapMs) {
                ctx.moveTo(x, y)
            } else {
                ctx.lineTo(x, prevY)
                if (y !== prevY)
                    ctx.lineTo(x, y)
            }
            open = true
            prevY = y
            prevT = t[i]
        }
        ctx.stroke()
        ctx.restore()
    }

    function drawMarks(ctx, w, h) {
        var marks = series.marks
        if (!marks.length)
            return
        ctx.save()
        ctx.lineWidth = 1
        ctx.strokeStyle = "rgba(112,112,122,0.16)"
        ctx.fillStyle = rgba(theme.target, 0.9)
        for (var i = 0; i < marks.length; ++i) {
            var x = Math.round(mapX(marks[i], w)) + 0.5
            ctx.beginPath()
            ctx.moveTo(x, 6)
            ctx.lineTo(x, h)
            ctx.stroke()
            ctx.beginPath()
            ctx.arc(x, 3, 2.25, 0, 2 * Math.PI, false)
            ctx.fill()
        }
        ctx.restore()
    }

    component LegendKey: Row {
        id: key
        property color swatch
        property bool dashed: false
        property string label
        spacing: 6

        Row {
            anchors.verticalCenter: parent.verticalCenter
            spacing: 2
            Repeater {
                model: key.dashed ? 3 : 1
                Rectangle {
                    width: key.dashed ? 4 : 14
                    height: key.dashed ? 1.5 : 2
                    radius: 1
                    color: key.swatch
                }
            }
        }
        Label {
            text: key.label
            color: "#6E6E73"
            font.pixelSize: 11
            anchors.verticalCenter: parent.verticalCenter
        }
    }

    // Lane header: title and unit, legend on the right.
    Item {
        id: head
        width: parent.width
        height: 22

        Row {
            anchors.left: parent.left
            anchors.leftMargin: plot.x
            anchors.verticalCenter: parent.verticalCenter
            spacing: 6
            Label {
                id: titleLabel
                text: chart.title
                color: chart.theme.text
                font.pixelSize: 13
                font.weight: Font.DemiBold
            }
            Label {
                text: chart.unit
                color: chart.theme.textFaint
                font.pixelSize: 12
                anchors.baseline: titleLabel.baseline
            }
            Label {
                id: outsideIndicator
                visible: chart.outsideScale
                text: chart.rawMinimum < chart.yMin && chart.rawMaximum > chart.yMax ? "↕"
                      : chart.rawMaximum > chart.yMax ? "↑ " + chart.theme.fixed(chart.rawMaximum, chart.decimals)
                      : "↓ " + chart.theme.fixed(chart.rawMinimum, chart.decimals)
                color: chart.theme.warning
                font.pixelSize: 10
                anchors.baseline: titleLabel.baseline
                HoverHandler { id: outsideHover }
                ToolTip.visible: outsideHover.hovered
                ToolTip.text: "Outside scale · Recorded range " + chart.theme.fixed(chart.rawMinimum, chart.decimals)
                              + "–" + chart.theme.fixed(chart.rawMaximum, chart.decimals) + " " + chart.unit
                Accessible.name: ToolTip.text
            }
        }
        Row {
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            spacing: 14
            LegendKey { swatch: chart.accent; label: "Average" }
            LegendKey { visible: chart.showChannels; swatch: chart.colorA; label: chart.labelA }
            LegendKey { visible: chart.showChannels; swatch: chart.colorB; label: chart.labelB }
            LegendKey { swatch: chart.theme.target; dashed: true; label: "Target" }
        }
    }

    Item {
        anchors.top: head.bottom
        anchors.topMargin: 6
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom

        HoverHandler { id: hover }

        Item {
            id: plot
            anchors.fill: parent
            anchors.leftMargin: 40
            anchors.rightMargin: 4
            anchors.topMargin: 6
            anchors.bottomMargin: 22
        }

        Canvas {
            id: canvas
            anchors.fill: plot
            antialiasing: true
            onWidthChanged: requestPaint()
            onHeightChanged: requestPaint()
            onPaint: {
                var ctx = getContext("2d")
                ctx.reset()
                var w = width, h = height
                if (w <= 0 || h <= 0)
                    return
                ctx.lineWidth = 1
                ctx.strokeStyle = chart.rgba(chart.theme.ink, 0.055)
                ctx.beginPath()
                for (var i = 0; i < chart.yTicks.length; ++i) {
                    var y = Math.round(chart.mapY(chart.yTicks[i].value, h)) + 0.5
                    ctx.moveTo(0, y)
                    ctx.lineTo(w, y)
                }
                ctx.stroke()
                if (!chart.count)
                    return
                var d = chart.series
                chart.drawMarks(ctx, w, h)
                chart.drawArea(ctx, d.dm, w, h)
                if (chart.showChannels) {
                    chart.drawLine(ctx, d.da, w, h, chart.rgba(chart.colorA, 0.75), 1.25)
                    chart.drawLine(ctx, d.db, w, h, chart.rgba(chart.colorB, 0.75), 1.25)
                }
                if (d.hasTarget)
                    chart.drawSteps(ctx, d.tg, w, h, chart.rgba(chart.theme.target, 0.9))
                chart.drawLine(ctx, d.dm, w, h, chart.rgba(chart.accent, 1), 2)
            }

            // Brief cross-fade when switching Smooth/Raw or channel curves.
            NumberAnimation on opacity { id: modeFade; running: false; from: 0.25; to: 1; duration: 260; easing.type: Easing.OutCubic }
        }

        Repeater {
            model: chart.yTicks
            Label {
                required property var modelData
                x: 0
                width: plot.x - 10
                y: plot.y + chart.mapY(modelData.value, plot.height) - height / 2
                visible: y > -height && y < plot.y + plot.height + 2
                horizontalAlignment: Text.AlignRight
                text: modelData.label
                color: chart.theme.textFaint
                font.pixelSize: 11
                font.features: ({ "tnum": 1 })
            }
        }

        Repeater {
            model: chart.count ? chart.xTicks : []
            Label {
                required property var modelData
                x: plot.x + chart.mapX(modelData.value, plot.width) - width / 2
                y: plot.y + plot.height + 6
                text: modelData.label
                color: chart.theme.textFaint
                font.pixelSize: 11
                font.features: ({ "tnum": 1 })
            }
        }

        // Live end of the average: where the readout's number comes from.
        Rectangle {
            readonly property int last: chart.count - 1
            readonly property real v: last >= 0 ? chart.series.dm[last] : NaN
            visible: v === v && v >= chart.yMin && v <= chart.yMax && !readout.visible
            width: 7
            height: 7
            radius: 3.5
            color: chart.accent
            x: plot.x + chart.mapX(last >= 0 ? chart.series.t[last] : 0, plot.width) - 3.5
            y: plot.y + chart.mapY(v === v ? v : 0, plot.height) - 3.5
            Rectangle {
                anchors.centerIn: parent
                width: 15
                height: 15
                radius: 7.5
                color: "transparent"
                border.width: 4
                border.color: Qt.rgba(chart.accent.r, chart.accent.g, chart.accent.b, 0.14)
            }
        }

        Label {
            anchors.centerIn: plot
            visible: chart.count === 0
            text: "No samples recorded yet"
            color: chart.theme.textFaint
            font.pixelSize: 13
        }

        // Crosshair: this lane's own cursor, or the linked lane's.
        Item {
            id: readout
            readonly property real cursorX: hover.point.position.x - plot.x
            readonly property int at: hover.hovered && cursorX >= 0 && cursorX <= plot.width
                                      ? chart.nearestIndex(cursorX, plot.width) : -1
            readonly property int shown: at >= 0 ? at : chart.indexAtTime(chart.cursorTime)
            readonly property real px: shown >= 0 ? chart.mapX(chart.series.t[shown], plot.width) : 0
            readonly property real dmv: shown >= 0 ? chart.series.dm[shown] : NaN
            readonly property real revision: shown >= 0 ? chart.series.rev[shown] : NaN
            anchors.fill: plot
            visible: shown >= 0

            Rectangle {
                x: readout.px
                width: 1
                height: parent.height
                color: Qt.rgba(0.11, 0.11, 0.13, 0.22)
            }
            Rectangle {
                visible: readout.dmv === readout.dmv && readout.dmv >= chart.yMin && readout.dmv <= chart.yMax
                x: readout.px - 4
                y: chart.mapY(readout.dmv === readout.dmv ? readout.dmv : 0, plot.height) - 4
                width: 8
                height: 8
                radius: 4
                color: chart.theme.surface
                border.width: 2
                border.color: chart.accent
            }

            // Raw values for the hovered lane only.
            Rectangle {
                visible: readout.at >= 0
                x: readout.px + 14 + width > parent.width ? readout.px - 14 - width : readout.px + 14
                y: 2
                width: info.implicitWidth + 24
                height: info.implicitHeight + 18
                radius: chart.theme.radius
                color: "#F7FFFFFF"

                SoftShadow { radius: parent.radius; strength: 1.6 }

                Column {
                    id: info
                    anchors.centerIn: parent
                    spacing: 3
                    Label {
                        text: readout.at >= 0
                              ? chart.theme.clock(chart.series.t[readout.at], true)
                                + (readout.revision > 0 ? "  ·  Rev " + readout.revision : "")
                              : ""
                        color: chart.theme.textMuted
                        font.pixelSize: 11
                    }
                    Label {
                        text: "Average  " + (readout.at >= 0 ? chart.theme.fixed(chart.series.m[readout.at], chart.decimals) : "") + " " + chart.unit
                        color: chart.theme.text
                        font.pixelSize: 12
                        font.weight: Font.DemiBold
                    }
                    Label {
                        visible: chart.showChannels
                        text: chart.labelA + "  " + (readout.at >= 0 ? chart.theme.fixed(chart.series.a[readout.at], chart.decimals) : "")
                        color: chart.colorA
                        font.pixelSize: 12
                    }
                    Label {
                        visible: chart.showChannels
                        text: chart.labelB + "  " + (readout.at >= 0 ? chart.theme.fixed(chart.series.b[readout.at], chart.decimals) : "")
                        color: chart.colorB
                        font.pixelSize: 12
                    }
                    Label {
                        readonly property real value: readout.at >= 0 ? chart.series.tg[readout.at] : NaN
                        text: "Target  " + (value === value ? chart.theme.fixed(value, chart.decimals) : "Off")
                        color: chart.theme.textMuted
                        font.pixelSize: 12
                    }
                    Label {
                        text: "Raw values"
                        color: chart.theme.textFaint
                        font.pixelSize: 10
                    }
                }
            }
        }
    }
}
