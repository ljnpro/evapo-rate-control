import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Shapes
import "../assets/evapo-rate-runtime/chamber/ChamberData.js" as ChamberData

// Chamber stage: path-traced plates of the real apparatus (offline Cycles,
// tools/opus-blender-chamber.py and tools/opus-blender-focus.py) with state
// layers, an inside-chamber illustration and light 2D motion, drawn straight
// onto the canvas.
//
// Overview shows the whole apparatus with four subsystem labels. Selecting a
// subsystem (label, part or Readout phase) pushes a virtual camera in on it
// while its isolated render - the same hero camera, only that subsystem's
// parts, rendered at 1.6-2.9x density - fades in exactly in place and the
// rest of the apparatus dissolves away. Then that channel's state appears.
//
// Honesty contract: a subsystem animates only when the controller readback
// for its channel is connected, fresh, output-enabled and output > 0. Enabled
// at 0 is "armed" (static). Offline, stale or incomplete readback is never
// animated. Motion is illustrative; it is not measured airflow or RPM.
//
// Cost contract: one clock (<= ~60 Hz) runs only while something is working
// or the camera is moving, and only while the window is shown. Otherwise the
// stage is static and never redraws. Isolated plates load on demand.
Item {
    id: stage

    property var infos: []              // channelInfo() for CH1..CH4
    property var interlock: ({})
    property bool running: false
    property string runMode: ""
    property var targets: [null, null]  // applied temperature / humidity targets
    property var averages: [null, null] // gated group means (null when unavailable)
    property var trends: [null, null]   // measured trend labels for the groups (Readout.trendInfo)
    property bool showTargets: false
    property int tempDecimals: 1
    property int humDecimals: 1
    property bool paused: false         // minimized / hidden window
    property bool compact: false
    property bool showChannels: false
    property real k: 1                  // type scale
    readonly property Theme theme: Theme {}

    readonly property var geo: ChamberData.anchors
    readonly property var layerData: ChamberData.layers
    readonly property var focusData: ChamberData.focus
    readonly property string assetRoot: Qt.resolvedUrl("../assets/evapo-rate-runtime/chamber/")

    // Readback-only work state per channel (index 0..3 = CH1..CH4).
    function workState(info) {
        var c = info && info.channel ? info.channel : null
        if (!info || info.available !== true || info.fresh !== true || !c)
            return "unknown"
        if (typeof c.output_disabled !== "boolean" || !theme.isNum(c.output))
            return "unknown"
        if (c.output_disabled)
            return "off"
        return c.output > 0 ? "working" : "armed"
    }
    readonly property var work: [workState(infos[0]), workState(infos[1]), workState(infos[2]), workState(infos[3])]
    readonly property bool coolOn: work[0] === "working"
    readonly property bool heatOn: work[1] === "working"
    readonly property bool dryOn: work[2] === "working"
    readonly property bool humidOn: work[3] === "working"
    readonly property bool anyOn: coolOn || heatOn || dryOn || humidOn
    readonly property bool tempConflict: coolOn && heatOn
    readonly property bool humConflict: dryOn && humidOn

    // Subsystems, index = channel - 1. `hot` are pick points on the render.
    readonly property var subsystems: [
        { key: "cooling", i: 0, ch: 1, name: "Cooling", group: "Temperature", unit: "°C", effect: "Lowers temperature",
          side: "left", ly: 0.60, anchor: geo.cooling.anchor,
          hot: [geo.cooling.anchor, geo.cooling.condenser, geo.cooling.condenser_top] },
        { key: "heating", i: 1, ch: 2, name: "Heating", group: "Temperature", unit: "°C", effect: "Raises temperature",
          side: "right", ly: 0.74, anchor: geo.heating.anchor,
          hot: [geo.heating.anchor, geo.heating.outlet] },
        { key: "drying", i: 2, ch: 3, name: "Drying", group: "Humidity", unit: "%RH", effect: "Lowers humidity",
          side: "right", ly: 0.20, anchor: geo.drying.beds[0],
          hot: [geo.drying.beds[0], geo.drying.beds[1], geo.drying.pump, geo.drying.anchor] },
        { key: "humidifying", i: 3, ch: 4, name: "Humidifying", group: "Humidity", unit: "%RH", effect: "Raises humidity",
          side: "left", ly: 0.32, anchor: geo.humidifying.anchors[0],
          hot: [geo.humidifying.anchors[0], geo.humidifying.anchors[1], geo.humidifying.reservoir] }
    ]
    readonly property var keys: ["cooling", "heating", "drying", "humidifying"]
    function indexOf(key) { return keys.indexOf(key) }
    function workOf(key) { var i = indexOf(key); return i >= 0 ? work[i] : "unknown" }

    // Shared clock. Timer-driven so updates stay at or below ~60 Hz even on
    // high-refresh displays, and stop completely when idle or hidden.
    property real t: 0
    property real clockBase: 0
    readonly property bool animating: (anyOn || transitioning) && !paused && visible && width > 0
                                      && plate.status === Image.Ready
    onAnimatingChanged: {
        if (animating)
            clockBase = Date.now() - t * 1000
        console.info("[chamber] clock", animating ? "running" : "stopped")
    }
    onPausedChanged: if (paused) camP = 1
    // Measurement hook: one line when the full plate is decoded and shown.
    readonly property real createdMs: Date.now()
    Timer {
        interval: 17
        repeat: true
        running: stage.animating
        onTriggered: {
            var now = Date.now()
            stage.t = (now - stage.clockBase) / 1000
            if (stage.camP < 1) {
                // Hold just after the start until the isolated plate is decoded
                // (normally already prefetched on hover), at most one second.
                if (stage.waitingForPlate && stage.camP >= 0.06 && now - stage.focusStartedAt < 1200)
                    stage.camStart += now - stage.lastTick
                stage.camP = Math.min(1, (now - stage.camStart) / stage.camDuration)
            }
            stage.lastTick = now
        }
    }

    // Plate geometry: the apparatus fills the stage height, leaving room for
    // labels on both sides. Outside the apparatus the plate is transparent.
    readonly property real aspect: geo.image.width / geo.image.height
    readonly property var app: geo.apparatus_rect
    readonly property real labelRoom: compact ? 112 : 160
    readonly property real padTop: 14
    readonly property real padBottom: compact ? 30 : 40
    readonly property real plateH: Math.max(1, Math.min((height - padTop - padBottom) / (app[3] - app[1]),
                                                        (width - 2 * labelRoom) / ((app[2] - app[0]) * aspect)))
    readonly property real plateW: plateH * aspect
    readonly property real plateX: width / 2 - (app[0] + app[2]) / 2 * plateW
    readonly property real plateY: padTop + (height - padTop - padBottom) / 2 - (app[1] + app[3]) / 2 * plateH
    function px(n) { return plateX + n * plateW }
    function py(n) { return plateY + n * plateH }
    function pt(v) { return Qt.point(px(v[0]), py(v[1])) }
    function lerpPt(a, b, k) { return [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k] }
    function quadPt(q, u, v) {   // bilinear point inside a projected quad
        return pt(lerpPt(lerpPt(q[0], q[1], u), lerpPt(q[3], q[2], u), v))
    }

    // Focus camera and choreography ---------------------------------------
    //
    // Every visual quantity is a channel weight interpolated from a snapshot
    // (taken when a transition starts, so interruptions stay continuous) to
    // its target, over a channel- and transition-specific window of camP:
    //   ov    the whole apparatus (plate, state layers, chamber interior)
    //   dof   focus pull: the apparatus falls out of focus (pre-blurred plate)
    //   lab   overview labels;  pan  focus panel;  nav  subsystem switcher
    //   <key> that subsystem's isolated parts (their shadow follows 1 - ov)
    // The camera follows a critically damped spring, like a game camera: it
    // answers on the first frame and settles without a visible stop.
    // "in": the selected parts sharpen in place (pixel-aligned renders) while
    // everything else falls out of focus and dissolves. "switch" arcs back so
    // the whole apparatus shows, out of focus, between the two subsystems.
    // "out" reverses "in": the apparatus returns soft, then comes into focus.
    property string focusKey: ""
    property string transType: ""
    property var camFrom: ({ s: 1, x: 0, y: 0, key: "" })
    property var wFrom: ({ ov: 1, dof: 0, lab: 1, pan: 0, nav: 0, cooling: 0, heating: 0, drying: 0, humidifying: 0 })
    property real camP: 1
    property real camStart: 0
    readonly property int camDuration: transType === "switch" ? 1150 : 950
    readonly property bool transitioning: camP < 1
    readonly property real panelW: compact ? 220 : Math.round(Math.max(250, Math.min(320, width * 0.27)))
    readonly property real switcherH: 44
    readonly property var viewport: ({ x: 24, y: 22, w: Math.max(80, width - panelW - 64), h: Math.max(80, height - switcherH - 40) })
    readonly property real dpr: Screen.devicePixelRatio > 0 ? Screen.devicePixelRatio : 1

    function subjectOf(key) {
        var f = focusData ? focusData[key] : null
        return f ? f.subject : app
    }
    function camFor(key) {
        if (indexOf(key) < 0)
            return { s: 1, x: 0, y: 0 }
        var f = subjectOf(key)
        var x0 = px(f[0]), y0 = py(f[1]), x1 = px(f[2]), y1 = py(f[3])
        var v = viewport
        // Fit the parts; never magnify the isolated plate past one texel per
        // device pixel, so the focus view is always sharp.
        var fd = focusData ? focusData[key] : null
        var texelCap = fd ? fd.scale * geo.image.width / (plateW * dpr) : 4600 / plateW
        var s = Math.max(1, Math.min(v.w / (x1 - x0), v.h / (y1 - y0), texelCap))
        return { s: s, x: v.x + v.w / 2 - (x0 + x1) / 2 * s, y: v.y + v.h / 2 - (y0 + y1) / 2 * s }
    }
    function spring(p) {    // critically damped (omega 7), normalised to end exactly at 1
        return (1 - (1 + 7 * p) * Math.exp(-7 * p)) / (1 - 8 * Math.exp(-7))
    }
    readonly property var camTo: camFor(focusKey)
    readonly property real camE: camP >= 1 ? 1 : transType === "switch" ? 0.5 - 0.5 * Math.cos(Math.PI * camP) : spring(camP)
    // Dolly: the scene point under the stage centre moves in a straight line
    // while the scale changes geometrically (with a pull-back arc on switch).
    readonly property real camS: camFrom.s * Math.pow(camTo.s / camFrom.s, camE)
                                 * (transType === "switch" ? 1 - 0.24 * Math.sin(Math.PI * camE) : 1)
    readonly property real camX: {
        var c = width / 2
        var a = (c - camFrom.x) / camFrom.s, b = (c - camTo.x) / camTo.s
        return c - (a + (b - a) * camE) * camS
    }
    readonly property real camY: {
        var c = height / 2
        var a = (c - camFrom.y) / camFrom.s, b = (c - camTo.y) / camTo.s
        return c - (a + (b - a) * camE) * camS
    }

    function target(ch) {
        if (ch === "ov" || ch === "lab")
            return focusKey === "" ? 1 : 0
        if (ch === "pan" || ch === "nav" || ch === "dof")
            return focusKey === "" ? 0 : 1
        return focusKey === ch ? 1 : 0
    }
    function windowOf(ch, rising) {
        switch (ch) {
        case "ov": return rising ? [0.0, 0.32] : [0.10, 0.46]
        case "dof": return rising ? [0.0, 0.26] : [0.32, 0.86]
        case "lab": return rising ? [0.58, 0.95] : [0.0, 0.18]
        case "pan": return rising ? [0.36, 0.82] : [0.0, 0.18]
        case "nav": return rising ? [0.28, 0.72] : [0.0, 0.22]
        default: return transType === "switch" ? (rising ? [0.50, 0.86] : [0.08, 0.44])
                                               : (rising ? [0.03, 0.28] : [0.20, 0.55])
        }
    }
    function weight(ch) {
        var a = wFrom[ch], b = target(ch)
        if (camP >= 1)
            return b
        var w = windowOf(ch, b > a)
        var v = a + (b - a) * theme.smoothstep(w[0], w[1], camP)
        if (transType === "switch") {
            if (ch === "ov")    // context glimpse while the camera arcs
                v = Math.max(v, 0.45 * Math.pow(Math.sin(Math.PI * camP), 2))
            if (ch === "pan")   // old panel out, new panel in
                v = camP < 0.45 ? 1 - theme.smoothstep(0.0, 0.22, camP) : theme.smoothstep(0.52, 1.0, camP)
        }
        return v
    }
    // Isolated plates that are still decoding keep the overview visible, so
    // nothing ever flashes to an empty canvas.
    property var isoReady: ({})
    function setIsoReady(key, ready) {
        if (!!isoReady[key] === ready)
            return
        var m = Object.assign({}, isoReady)
        m[key] = ready
        isoReady = m
    }
    property var isoFailed: ({})
    function setIsoFailed(key) {
        var m = Object.assign({}, isoFailed)
        m[key] = true
        isoFailed = m
    }
    property real lastTick: 0
    property real focusStartedAt: 0
    readonly property bool waitingForPlate: focusKey !== "" && isoReady[focusKey] !== true && isoFailed[focusKey] !== true
    readonly property bool isolatable: focusKey === "" || isoReady[focusKey] === true
    // Once a subsystem view has settled, keep every isolated plate warm so
    // switching between subsystems never waits; release them in the overview.
    property bool warmAll: false
    onCamPChanged: {
        if (camP >= 1)
            warmAll = focusKey !== ""
    }

    // Hover preview (overview at rest): the part under the pointer, its label
    // or its readout phase comes forward as its isolated render while the
    // rest recedes a little - a preview of what a click will show.
    property string previewKey: ""
    property string liftKey: ""
    onPreviewKeyChanged: if (previewKey !== "") liftKey = previewKey
    readonly property bool previewing: previewKey !== "" && focusKey === "" && !transitioning && isoReady[previewKey] === true
    property real lift: previewing ? 1 : 0
    Behavior on lift { NumberAnimation { duration: 260; easing.type: Easing.OutCubic } }
    readonly property real liftShown: transitioning || focusKey !== "" ? 0 : lift

    readonly property real ovRaw: weight("ov")
    // Without a decoded isolated plate the whole apparatus stays (zoom only).
    readonly property real ovAmount: (isolatable ? ovRaw : 1) * (1 - 0.18 * liftShown)
    readonly property real dofAmount: isolatable ? weight("dof") : 0
    function isoShown(key) { return Math.max(weight(key), key === liftKey ? liftShown : 0) }
    readonly property var iso: ({ cooling: isoShown("cooling"), heating: isoShown("heating"),
                                  drying: isoShown("drying"), humidifying: isoShown("humidifying") })
    readonly property real labelAmount: weight("lab")
    readonly property real navAmount: weight("nav")
    readonly property real panelAmount: weight("pan")
    readonly property string panelKey: focusKey === "" ? (panelAmount > 0.001 ? camFrom.key : "")
                                     : (transType === "switch" && camP < 0.45 ? camFrom.key : focusKey)
    // Kept for callers of the previous stage: 1 while focused, 0 in overview.
    readonly property real veilAmount: navAmount
    readonly property real overviewAmount: labelAmount
    function focusOn(key) {
        if (key !== "" && indexOf(key) < 0)
            key = ""
        if (key === focusKey)
            return
        var visual = camP < 0.5 ? camFrom.key : focusKey
        wFrom = { ov: ovAmount, dof: dofAmount, lab: labelAmount, pan: panelAmount, nav: navAmount,
                  cooling: iso.cooling, heating: iso.heating, drying: iso.drying, humidifying: iso.humidifying }
        transType = key === "" ? "out" : (visual === "" ? "in" : "switch")
        camFrom = { s: camS, x: camX, y: camY, key: visual }
        focusKey = key
        hoverOutside = false
        previewKey = ""
        camStart = Date.now()
        lastTick = camStart
        focusStartedAt = camStart
        camP = paused || !visible || width <= 0 ? 1 : 0
    }
    function clearFocus() { focusOn("") }
    // Screen point -> plate-normalized point through the current camera.
    function toPlate(x, y) {
        return [((x - camX) / camS - plateX) / plateW, ((y - camY) / camS - plateY) / plateH]
    }
    function toScreen(v) {
        return Qt.point(px(v[0]) * camS + camX, py(v[1]) * camS + camY)
    }
    function pick(x, y) {
        if (focusKey !== "")
            return ""
        var p = toPlate(x, y)
        var best = "", bestD = 0.05
        for (var i = 0; i < subsystems.length; ++i) {
            var hot = subsystems[i].hot
            for (var j = 0; j < hot.length; ++j) {
                var d = Math.sqrt(Math.pow((p[0] - hot[j][0]) * aspect, 2) + Math.pow(p[1] - hot[j][1], 2))
                if (d < bestD) {
                    bestD = d
                    best = subsystems[i].key
                }
            }
        }
        return best
    }
    // True when a screen point lies on the focused parts (or the panel).
    function onSubject(x, y) {
        if (x > width - panelW - 24)
            return true
        var s = subjectOf(focusKey)
        var p = toPlate(x, y)
        return p[0] >= s[0] && p[0] <= s[2] && p[1] >= s[1] && p[1] <= s[3]
    }
    property string hoverKey: ""

    // Motion overlay wrapper: `shown` follows readback (with its own fade);
    // `presence` follows the camera, so motion is only ever drawn where its
    // subsystem is visible and in focus. Unloads when hidden.
    component Fade: Item {
        property bool shown: false
        property real presence: 1
        property real level: shown ? 1 : 0
        Behavior on level { NumberAnimation { duration: 600; easing.type: Easing.InOutCubic } }
        anchors.fill: parent
        opacity: level * presence
        visible: opacity > 0.001
    }
    // Isolated, or part of the in-focus apparatus.
    function presenceOf(key) { return Math.max(iso[key], ovAmount * (1 - dofAmount)) }

    Accessible.role: Accessible.Graphic
    Accessible.name: (focusKey !== "" ? subsystems[indexOf(focusKey)].name + " shown alone. " : "Chamber. ")
                     + (anyOn ? ["Cooling", "Heating", "Drying", "Humidifying"].filter(function (n, i) { return stage.work[i] === "working" }).join(", ") + " working."
                              : "No output working.")

    // Scene: everything that lives in plate space moves with the camera. No
    // backdrop of its own; every plate is transparent outside the parts and
    // every shadow is zero at its edges, so the scene sits on the canvas.
    Item {
        id: viewportClip
        anchors.fill: parent
        // Only while zoomed; the feather below hides the clip edge.
        clip: stage.camS > 1.0005

        Item {
            id: scene
            width: stage.width
            height: stage.height
            transform: [
                Scale { xScale: stage.camS; yScale: stage.camS },
                Translate { x: stage.camX; y: stage.camY }
            ]

            // The whole apparatus: dissolves away while a subsystem is shown.
            Item {
                id: overviewPlate
                anchors.fill: parent
                opacity: stage.ovAmount
                visible: opacity > 0.001

                // Grounding shadow: a separate path-traced catcher pass, shaped
                // offline to fade to exactly zero (process_shadow in the tool).
                Image {
                    x: stage.plateX; y: stage.plateY; width: stage.plateW; height: stage.plateH
                    source: stage.assetRoot + ChamberData.shadow.file
                    smooth: true
                }

                // Out of focus: the same plate pre-blurred (tools/opus-blender-depthblur.py),
                // under the sharp one while the camera pulls focus to a subsystem.
                Image {
                    x: stage.plateX; y: stage.plateY; width: stage.plateW; height: stage.plateH
                    source: stage.assetRoot + "base_blur.webp"
                    asynchronous: true
                    smooth: true
                    visible: stage.dofAmount > 0.001
                }

                Item {
                    id: inFocus
                    anchors.fill: parent
                    opacity: 1 - stage.dofAmount
                    visible: opacity > 0.001

                    // Instant low-res first frame; the full plate fades in once decoded off-thread.
                    Image {
                        x: stage.plateX; y: stage.plateY; width: stage.plateW; height: stage.plateH
                        source: stage.assetRoot + "base_preview.webp"
                        smooth: true
                        visible: plate.opacity < 1
                    }
                    Image {
                        id: plate
                        x: stage.plateX; y: stage.plateY; width: stage.plateW; height: stage.plateH
                        source: stage.assetRoot + "base.webp"
                        asynchronous: true
                        mipmap: true
                        smooth: true
                        opacity: status === Image.Ready ? 1 : 0
                        Behavior on opacity { NumberAnimation { duration: 420; easing.type: Easing.OutCubic } }
                        onStatusChanged: {
                            if (status === Image.Ready)
                                console.info("[chamber] plate ready ms", Date.now() - stage.createdMs)
                            else if (status === Image.Error)
                                console.warn("[chamber] plate failed", source)
                        }
                    }

                    // Path-traced state layers (effect-masked, so concurrent layers compose).
                    Repeater {
                        model: [{ key: "drying", ch: 2 }, { key: "cooling", ch: 0 }, { key: "heating", ch: 1 }, { key: "humidifying", ch: 3 }]
                        Image {
                            required property var modelData
                            readonly property var rect: stage.layerData[modelData.key].rect
                            x: stage.px(rect[0]); y: stage.py(rect[1])
                            width: (rect[2] - rect[0]) * stage.plateW
                            height: (rect[3] - rect[1]) * stage.plateH
                            source: stage.assetRoot + stage.layerData[modelData.key].file
                            asynchronous: true
                            mipmap: true
                            smooth: true
                            opacity: stage.work[modelData.ch] === "working" && status === Image.Ready ? 1 : 0
                            visible: opacity > 0.001
                            Behavior on opacity { NumberAnimation { duration: 700; easing.type: Easing.InOutCubic } }
                        }
                    }

                    // Inside the chamber: what the working subsystems do to the air.
                    // Overview-only: it leaves as soon as the camera starts to push in.
                    ChamberInterior {
                        anchors.fill: parent
                        opacity: Math.max(0, 1 - (stage.camS - 1) * 6)
                        visible: opacity > 0.001
                        t: stage.t
                        zoom: stage.camS
                        corners: stage.geo.chamber.corners.map(function (c) { return stage.pt(c) })
                        shown: [stage.heatOn, stage.coolOn, stage.humidOn, stage.dryOn]
                    }
                }
            }

            // Lens vignette while the zoomed apparatus is still on screen: the
            // out-of-focus surroundings fade radially into the canvas, so the
            // stage never reads as a rectangle mid-move. Screen-fixed ellipse
            // expressed in scene coordinates; drawn under the selected parts.
            Shape {
                id: vignette
                objectName: "vignette"
                readonly property color c: stage.theme.canvas
                readonly property real scx: (stage.viewport.x + stage.viewport.w / 2 - stage.camX) / stage.camS
                readonly property real scy: (stage.viewport.y + stage.viewport.h / 2 - stage.camY) / stage.camS
                readonly property real r: Math.max(stage.viewport.w, stage.viewport.h) * 0.62 / stage.camS
                readonly property real squash: Math.max(0.45, Math.min(1, (stage.viewport.h + 80) / Math.max(1, stage.viewport.w)))
                width: 1
                height: 1
                opacity: Math.min(1, (stage.camS - 1) * 4) * Math.min(1, stage.ovAmount * 3)
                visible: opacity > 0.001
                preferredRendererType: Shape.CurveRenderer
                transform: Scale { origin.x: vignette.scx; origin.y: vignette.scy; yScale: vignette.squash }
                ShapePath {
                    strokeColor: "transparent"
                    fillGradient: RadialGradient {
                        centerX: vignette.scx; centerY: vignette.scy; centerRadius: vignette.r
                        focalX: vignette.scx; focalY: vignette.scy; focalRadius: 0
                        GradientStop { position: 0; color: Qt.rgba(vignette.c.r, vignette.c.g, vignette.c.b, 0) }
                        GradientStop { position: 0.48; color: Qt.rgba(vignette.c.r, vignette.c.g, vignette.c.b, 0) }
                        GradientStop { position: 0.8; color: Qt.rgba(vignette.c.r, vignette.c.g, vignette.c.b, 0.82) }
                        GradientStop { position: 1; color: vignette.c }
                    }
                    startX: -20000; startY: -20000
                    PathLine { x: 20000; y: -20000 }
                    PathLine { x: 20000; y: 20000 }
                    PathLine { x: -20000; y: 20000 }
                    PathLine { x: -20000; y: -20000 }
                }
            }
            // Isolated subsystems: only that subsystem's parts, same camera,
            // higher density. Loaded on hover/focus; each carries its own
            // grounding shadow and an effect layer driven by readback.
            Repeater {
                model: stage.subsystems
                Item {
                    id: isolated
                    required property var modelData
                    readonly property string key: modelData.key
                    readonly property var fd: stage.focusData ? stage.focusData[key] : null
                    readonly property real amount: stage.iso[key]
                    readonly property bool wanted: fd !== null && (amount > 0.001 || stage.focusKey === key || stage.warmAll
                                                                   || stage.hoverKey === key || stage.camFrom.key === key)
                    anchors.fill: parent
                    opacity: amount
                    visible: amount > 0.001

                    function place(item, r) {
                        item.x = Qt.binding(function () { return stage.px(r[0]) })
                        item.y = Qt.binding(function () { return stage.py(r[1]) })
                        item.width = Qt.binding(function () { return (r[2] - r[0]) * stage.plateW })
                        item.height = Qt.binding(function () { return (r[3] - r[1]) * stage.plateH })
                    }

                    Loader {
                        anchors.fill: parent
                        active: isolated.wanted
                        onActiveChanged: if (!active) stage.setIsoReady(isolated.key, false)
                        sourceComponent: Item {
                            Image {
                                id: isoShadow
                                Component.onCompleted: if (isolated.fd.shadow) isolated.place(isoShadow, isolated.fd.rect)
                                visible: !!isolated.fd.shadow && opacity > 0.001
                                source: isolated.fd.shadow ? stage.assetRoot + isolated.fd.shadow.file : ""
                                asynchronous: true
                                smooth: true
                                opacity: Math.max(0, 1 - stage.ovAmount * 1.4)
                            }
                            Image {
                                id: isoOff
                                Component.onCompleted: isolated.place(isoOff, isolated.fd.rect)
                                source: stage.assetRoot + isolated.fd.file
                                asynchronous: true
                                mipmap: true
                                smooth: true
                                onStatusChanged: {
                                    stage.setIsoReady(isolated.key, status === Image.Ready)
                                    if (status === Image.Error) {
                                        console.warn("[chamber] isolated plate failed", source)
                                        stage.setIsoFailed(isolated.key)
                                    }
                                }
                            }
                            Image {
                                id: isoOn
                                Component.onCompleted: if (isolated.fd.on) isolated.place(isoOn, isolated.fd.on.rect)
                                visible: !!isolated.fd.on && opacity > 0.001
                                source: isolated.fd.on ? stage.assetRoot + isolated.fd.on.file : ""
                                asynchronous: true
                                mipmap: true
                                smooth: true
                                opacity: stage.work[isolated.modelData.i] === "working" && status === Image.Ready ? 1 : 0
                                Behavior on opacity { NumberAnimation { duration: 700; easing.type: Easing.InOutCubic } }
                            }
                        }
                    }
                }
            }

            // Motion overlays: each exists only while its subsystem is working.
            Fade {
                shown: stage.heatOn
                presence: stage.presenceOf("heating")
                Image {
                    readonly property real s: stage.plateH * 0.20
                    source: stage.assetRoot + "glow_heat.png"
                    x: stage.px(stage.geo.heating.anchor[0]) - s / 2
                    y: stage.py(stage.geo.heating.anchor[1]) - s / 2
                    width: s; height: s
                    opacity: 0.50 + 0.14 * Math.sin(stage.t * 1.7)
                }
                Loader {
                    anchors.fill: parent
                    active: parent.visible
                    sourceComponent: ChamberPuffs {
                        t: stage.t
                        count: 9; life: 3.4; seed: 1
                        origins: [stage.pt(stage.geo.heating.outlet), stage.pt(stage.geo.heating.anchor)]
                        readonly property real alone: stage.iso.heating
                        target: stage.pt(stage.lerpPt(stage.geo.heating.into_chamber,
                                                      stage.lerpPt(stage.geo.heating.anchor, stage.geo.heating.into_chamber, 0.55), alone))
                        rise: stage.plateH * (0.07 - 0.03 * alone)
                        spread: stage.plateH * (0.035 - 0.012 * alone)
                        size0: stage.plateH * 0.025 * (1 - 0.4 * alone); size1: stage.plateH * 0.075 * (1 - 0.45 * alone)
                        peak: 0.32 - 0.14 * alone          // a breath of warm air, not a smudge, up close
                        sprite: stage.assetRoot + "puff_warm.png"
                    }
                }
            }

            Fade {
                shown: stage.coolOn
                presence: stage.presenceOf("cooling")
                Image {
                    readonly property real s: stage.plateH * 0.30
                    source: stage.assetRoot + "glow_cool.png"
                    x: stage.px(stage.geo.cooling.anchor[0]) - s / 2
                    y: stage.py(stage.geo.cooling.anchor[1]) - s / 2
                    width: s; height: s
                    opacity: 0.30 + 0.10 * Math.sin(stage.t * 1.3 + 1.0)
                }
                Loader {
                    anchors.fill: parent
                    active: parent.visible
                    sourceComponent: ChamberPuffs {
                        readonly property var q: stage.geo.cooling.plate_corners
                        t: stage.t
                        count: 10; life: 4.2; seed: 2
                        origins: [stage.quadPt(q, 0.3, 0.25), stage.quadPt(q, 0.7, 0.35),
                                  stage.quadPt(q, 0.4, 0.65), stage.quadPt(q, 0.65, 0.8)]
                        target: stage.pt(stage.geo.cooling.into_chamber)
                        rise: -stage.plateH * 0.05          // cold air sinks
                        spread: stage.plateH * 0.05
                        size0: stage.plateH * 0.03 * (1 - 0.3 * stage.iso.cooling); size1: stage.plateH * 0.09 * (1 - 0.35 * stage.iso.cooling)
                        peak: 0.26
                        sprite: stage.assetRoot + "puff_cold.png"
                    }
                }
            }

            Fade {
                shown: stage.humidOn
                presence: stage.presenceOf("humidifying")
                Repeater {
                    model: stage.geo.humidifying.anchors
                    Image {
                        required property var modelData
                        readonly property real s: stage.plateH * 0.11
                        source: stage.assetRoot + "glow_humid.png"
                        x: stage.px(modelData[0]) - s / 2
                        y: stage.py(modelData[1]) - s / 2
                        width: s; height: s
                        opacity: 0.45 + 0.15 * Math.sin(stage.t * 2.4)
                    }
                }
                Loader {
                    anchors.fill: parent
                    active: parent.visible
                    sourceComponent: ChamberPuffs {
                        readonly property var h: stage.geo.humidifying
                        t: stage.t
                        count: 14; life: 4.0; seed: 3
                        origins: [stage.pt(h.anchors[0]), stage.pt(h.anchors[1])]
                        target: stage.pt(stage.lerpPt(h.into_chamber[0], h.into_chamber[1], 0.5))
                        rise: -stage.plateH * 0.025
                        spread: stage.plateH * 0.06
                        size0: stage.plateH * 0.03 * (1 - 0.3 * stage.iso.humidifying); size1: stage.plateH * 0.11 * (1 - 0.35 * stage.iso.humidifying)
                        peak: 0.42
                        sprite: stage.assetRoot + "puff_mist.png"
                    }
                }
            }

            Fade {
                shown: stage.dryOn
                presence: stage.presenceOf("drying")
                Repeater {
                    model: stage.geo.drying.beds
                    Image {
                        required property var modelData
                        readonly property real s: stage.plateH * 0.16
                        source: stage.assetRoot + "glow_dry.png"
                        x: stage.px(modelData[0]) - s / 2
                        y: stage.py(modelData[1]) - s / 2
                        width: s; height: s
                        opacity: 0.30 + 0.10 * Math.sin(stage.t * 1.5)
                    }
                }
                Loader {
                    anchors.fill: parent
                    active: parent.visible
                    sourceComponent: ChamberFlow {
                        t: stage.t
                        speed: 60
                        spacing: 64
                        isoMix: stage.iso.drying
                        dotSize: Math.max(6, stage.plateH * 0.012)
                        sprite: stage.assetRoot + "dot_flow.png"
                        paths: stage.geo.drying.hoses.map(function (h) {
                            return { length: h.length_mm,
                                     pts: h.points.map(function (p) { return [stage.px(p[0]), stage.py(p[1]), p[2], p.length > 3 ? p[3] : p[2]] }) }
                        })
                    }
                }
            }
        }

        // Feathered stage edges while zoomed: hides the clip edge.
        Item {
            id: feather
            anchors.fill: parent
            opacity: Math.min(1, (stage.camS - 1) * 25)
            visible: opacity > 0.001
            readonly property color c0: Qt.rgba(stage.theme.canvas.r, stage.theme.canvas.g, stage.theme.canvas.b, 0)
            Rectangle {
                width: parent.width; height: 40
                gradient: Gradient {
                    GradientStop { position: 0; color: stage.theme.canvas }
                    GradientStop { position: 1; color: feather.c0 }
                }
            }
            Rectangle {
                y: parent.height - height; width: parent.width; height: 40
                gradient: Gradient {
                    GradientStop { position: 0; color: feather.c0 }
                    GradientStop { position: 1; color: stage.theme.canvas }
                }
            }
            Rectangle {
                width: 40; height: parent.height
                gradient: Gradient {
                    orientation: Gradient.Horizontal
                    GradientStop { position: 0; color: stage.theme.canvas }
                    GradientStop { position: 1; color: feather.c0 }
                }
            }
            Rectangle {
                x: parent.width - width; width: 40; height: parent.height
                gradient: Gradient {
                    orientation: Gradient.Horizontal
                    GradientStop { position: 0; color: feather.c0 }
                    GradientStop { position: 1; color: stage.theme.canvas }
                }
            }
        }
    }

    // Picking on the render: hover previews (and prefetches the isolated
    // plate), click flies the camera in. While a subsystem is shown, the
    // empty canvas around it is the way back: hovering it lights the Overview
    // pill, clicking it pulls the camera out.
    property bool hoverOutside: false
    MouseArea {
        id: picker
        anchors.fill: parent
        hoverEnabled: true
        acceptedButtons: Qt.LeftButton
        cursorShape: stage.previewKey !== "" || stage.hoverOutside ? Qt.PointingHandCursor : Qt.ArrowCursor
        onPositionChanged: function (mouse) {
            if (stage.focusKey !== "") {
                stage.hoverOutside = !stage.onSubject(mouse.x, mouse.y)
                return
            }
            stage.hoverOutside = false
            var key = stage.pick(mouse.x, mouse.y)
            if (key !== "")
                stage.hoverKey = key
            stage.previewKey = key
        }
        onExited: {
            stage.previewKey = ""
            stage.hoverOutside = false
        }
        onClicked: function (mouse) {
            if (stage.focusKey !== "") {
                if (!stage.onSubject(mouse.x, mouse.y))
                    stage.clearFocus()
                return
            }
            var key = stage.pick(mouse.x, mouse.y)
            if (key !== "")
                stage.focusOn(key)
        }
    }

    // Overview labels -------------------------------------------------------
    Item {
        id: overview
        anchors.fill: parent
        opacity: stage.labelAmount
        visible: opacity > 0.01
        enabled: stage.focusKey === ""

        function labelX(side, w) {
            var gap = stage.compact ? 14 : 30
            return side === "left"
                   ? Math.max(8, stage.px(stage.app[0]) - gap - w)
                   : Math.min(stage.width - w - 8, stage.px(stage.app[2]) + gap)
        }

        Repeater {
            id: labelRepeater
            model: stage.subsystems
            Item {
                id: callout
                required property var modelData
                required property int index
                readonly property color accent: stage.theme.channelColors[modelData.i]
                readonly property bool working: stage.work[modelData.i] === "working"
                readonly property bool hot: tag.hot || stage.previewKey === modelData.key
                readonly property point anchorPt: stage.toScreen(modelData.anchor)
                readonly property point start: Qt.point(tag.x + tag.dotX, tag.y + tag.dotY)
                anchors.fill: parent

                Shape {
                    anchors.fill: parent
                    preferredRendererType: Shape.CurveRenderer
                    ShapePath {
                        strokeWidth: 1
                        fillColor: "transparent"
                        strokeColor: callout.working || callout.hot
                                     ? Qt.rgba(callout.accent.r, callout.accent.g, callout.accent.b, callout.hot ? 0.85 : 0.55)
                                     : Qt.rgba(0.11, 0.11, 0.13, 0.16)
                        startX: callout.start.x; startY: callout.start.y
                        PathLine { x: callout.anchorPt.x; y: callout.anchorPt.y }
                    }
                }
                // Anchor point on the part.
                Rectangle {
                    width: callout.hot ? 9 : 7
                    height: width
                    radius: width / 2
                    x: callout.anchorPt.x - width / 2
                    y: callout.anchorPt.y - height / 2
                    color: "#FFFFFF"
                    border.width: 1.5
                    border.color: callout.working || callout.hot ? callout.accent : Qt.rgba(0.11, 0.11, 0.13, 0.32)
                }
                StageLabel {
                    id: tag
                    x: overview.labelX(callout.modelData.side, width)
                    y: Math.max(6, Math.min(stage.height - height - stage.padBottom, stage.py(callout.modelData.ly) - height / 2))
                    leftSide: callout.modelData.side === "left"
                    name: callout.modelData.name
                    chNumber: callout.modelData.ch
                    accent: callout.accent
                    work: stage.work[callout.modelData.i]
                    info: stage.infos[callout.modelData.i] || ({})
                    showChannels: stage.showChannels
                    unit: callout.modelData.unit
                    decimals: callout.modelData.ch <= 2 ? stage.tempDecimals : stage.humDecimals
                    t: stage.t
                    highlighted: stage.previewKey === callout.modelData.key
                    onClicked: stage.focusOn(callout.modelData.key)
                    // Keyboard and pointer both warm the isolated plate and preview it.
                    onHotChanged: {
                        if (hot) {
                            stage.hoverKey = callout.modelData.key
                            stage.previewKey = callout.modelData.key
                        } else if (stage.previewKey === callout.modelData.key) {
                            stage.previewKey = ""
                        }
                    }
                }
            }
        }

        Label {
            visible: !stage.compact
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            anchors.rightMargin: 4
            anchors.bottomMargin: 8
            text: "Motion follows controller readback · illustrative"
            color: stage.theme.textFaint
            font.pixelSize: 11
        }
    }

    // Focused subsystem -----------------------------------------------------
    FocusPanel {
        id: focusPanel
        readonly property int idx: stage.indexOf(stage.panelKey)
        readonly property var s: idx >= 0 ? stage.subsystems[idx] : null
        x: stage.width - stage.panelW - 8 + (1 - stage.panelAmount) * 18
        width: stage.panelW
        anchors.verticalCenter: parent.verticalCenter
        anchors.verticalCenterOffset: -stage.switcherH / 2
        opacity: stage.panelAmount
        visible: opacity > 0.01 && s !== null
        k: stage.k
        subsystem: s
        work: idx >= 0 ? stage.work[idx] : "unknown"
        info: idx >= 0 ? stage.infos[idx] || ({}) : ({})
        accent: idx >= 0 ? stage.theme.channelColors[idx] : stage.theme.textMuted
        showChannels: stage.showChannels
        decimals: idx >= 2 ? stage.humDecimals : stage.tempDecimals
        average: idx < 0 ? null : stage.averages[idx < 2 ? 0 : 1]
        trend: idx < 0 ? null : stage.trends[idx < 2 ? 0 : 1]
        target: idx < 0 ? null : stage.targets[idx < 2 ? 0 : 1]
        showTarget: stage.showTargets
        conflict: idx < 0 ? false : idx < 2 ? stage.tempConflict : stage.humConflict
    }

    // Switcher: back to the overview or straight to another subsystem.
    Row {
        id: switcher
        // Centred under the parts, but never past the stage edges (960 px).
        x: Math.max(8, Math.min(stage.width - width - 8, stage.viewport.x + (stage.viewport.w - width) / 2))
        anchors.bottom: parent.bottom
        anchors.bottomMargin: 6
        height: 32
        spacing: 4
        opacity: stage.navAmount
        visible: opacity > 0.01
        enabled: stage.focusKey !== ""

        AbstractButton {
            id: backButton
            height: 32
            implicitWidth: backRow.implicitWidth + 24
            hoverEnabled: true
            focusPolicy: Qt.StrongFocus
            Accessible.role: Accessible.Button
            Accessible.name: "Back to overview"
            onClicked: stage.clearFocus()
            contentItem: Item {
                Row {
                    id: backRow
                    anchors.centerIn: parent
                    spacing: 4
                    Glyph { name: "back"; size: 14; color: stage.theme.text; anchors.verticalCenter: parent.verticalCenter }
                    Label { text: "Overview"; color: stage.theme.text; font.pixelSize: 13; font.weight: Font.DemiBold; anchors.verticalCenter: parent.verticalCenter }
                }
            }
            background: Rectangle {
                radius: height / 2
                color: backButton.down ? stage.theme.pressed
                     : backButton.hovered || stage.hoverOutside ? Qt.rgba(0.07, 0.07, 0.10, 0.11) : Qt.rgba(0.07, 0.07, 0.10, 0.05)
                Behavior on color { ColorAnimation { duration: stage.theme.motionFast } }
                border.width: backButton.visualFocus ? 2 : 0
                border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
            }
        }
        Item { width: 10; height: 1 }
        Repeater {
            model: stage.subsystems
            AbstractButton {
                id: chip
                required property var modelData
                readonly property bool current: stage.focusKey === modelData.key
                readonly property bool working: stage.work[modelData.i] === "working"
                height: 32
                implicitWidth: chipRow.implicitWidth + 22
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                Accessible.role: Accessible.Button
                Accessible.name: "Show " + modelData.name
                onClicked: stage.focusOn(modelData.key)
                onHoveredChanged: if (hovered && !current) stage.hoverKey = modelData.key
                contentItem: Item {
                    Row {
                        id: chipRow
                        anchors.centerIn: parent
                        spacing: 6
                        Rectangle {
                            width: 6; height: 6; radius: 3
                            anchors.verticalCenter: parent.verticalCenter
                            color: chip.working ? stage.theme.channelColors[chip.modelData.i] : "transparent"
                            border.width: chip.working ? 0 : 1.2
                            border.color: stage.workOf(chip.modelData.key) === "unknown" ? stage.theme.warning : stage.theme.borderStrong
                        }
                        Label {
                            text: chip.modelData.name
                            color: chip.current || chip.hovered ? stage.theme.text : stage.theme.textMuted
                            font.pixelSize: 13
                            font.weight: chip.current ? Font.DemiBold : Font.Normal
                            anchors.verticalCenter: parent.verticalCenter
                        }
                    }
                }
                background: Rectangle {
                    radius: height / 2
                    color: chip.current ? stage.theme.surface : chip.hovered ? stage.theme.hover : "transparent"
                    border.width: chip.visualFocus ? 2 : 0
                    border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
                    SoftShadow { visible: chip.current; radius: parent.radius; strength: 0.9 }
                }
            }
        }
    }

    // Paired outputs must never both run; if readback says so, say it plainly.
    Rectangle {
        visible: stage.tempConflict || stage.humConflict
        anchors.horizontalCenter: parent.horizontalCenter
        y: 4
        width: conflict.implicitWidth + 28
        height: 30
        radius: 15
        color: stage.theme.dangerSoft
        Label {
            id: conflict
            anchors.centerIn: parent
            text: (stage.tempConflict ? "CH1 and CH2" : "CH3 and CH4") + " both report output"
            color: stage.theme.danger
            font.pixelSize: 13
            font.weight: Font.DemiBold
        }
    }
}
