import QtQuick
import QtQuick.Shapes

// Inside-chamber illustration of what a working subsystem does to the air.
// Horizontal cross-sections of the acrylic chamber (projected from the hero
// camera) drift up for heating/humidifying and down for cooling/drying, over
// a faint tint that fills from the side the effect enters. Illustrative only:
// direction encodes the subsystem's purpose, not a measurement; the measured
// trend is shown numerically beside the averages.
//
// Cost: ring and tint geometry is static; per frame only transforms and
// opacities change, so nothing is re-tessellated while animating.
Item {
    id: interior

    // Projected chamber corners (scene px): front, left, right, back edges,
    // each as bottom then top: [fb, ft, lb, lt, rb, rt, bb, bt].
    property var corners: []
    property real t: 0
    property real zoom: 1            // camera scale; keeps strokes hairline-thin
    property var shown: [false, false, false, false]   // heating, cooling, humidifying, drying
    readonly property bool ready: corners.length === 8

    readonly property var effects: [
        { key: "heating", color: "#E2703A", dir: 1 },
        { key: "cooling", color: "#2F6FDE", dir: -1 },
        { key: "humidifying", color: "#139A93", dir: 1 },
        { key: "drying", color: "#BF8A22", dir: -1 }
    ]

    function c(i) { return ready ? corners[i] : Qt.point(0, 0) }
    // Mean vertical edge (bottom to top) and the slight perspective growth.
    readonly property point edge: Qt.point((c(1).x - c(0).x + c(3).x - c(2).x + c(5).x - c(4).x + c(7).x - c(6).x) / 4,
                                           (c(1).y - c(0).y + c(3).y - c(2).y + c(5).y - c(4).y + c(7).y - c(6).y) / 4)
    readonly property real growth: ready && Math.abs(c(4).x - c(2).x) > 1 ? Math.abs(c(5).x - c(3).x) / Math.abs(c(4).x - c(2).x) : 1
    readonly property point floorCenter: Qt.point((c(0).x + c(2).x + c(4).x + c(6).x) / 4, (c(0).y + c(2).y + c(4).y + c(6).y) / 4)
    readonly property real topY: Math.min(c(3).y, c(5).y, c(7).y)
    readonly property real bottomY: Math.max(c(0).y, c(2).y, c(4).y)

    Repeater {
        model: interior.ready ? interior.effects : []

        Item {
            id: fx
            required property var modelData
            required property int index
            readonly property color tint: modelData.color
            anchors.fill: parent
            opacity: interior.shown[index] ? 1 : 0
            visible: opacity > 0.001
            Behavior on opacity { NumberAnimation { duration: 900; easing.type: Easing.InOutCubic } }

            Loader {
                anchors.fill: parent
                active: fx.visible
                sourceComponent: Item {
                    // Tint: fills from the floor (rising) or the ceiling (falling).
                    Shape {
                        anchors.fill: parent
                        preferredRendererType: Shape.CurveRenderer
                        opacity: 0.62 + 0.22 * Math.sin(interior.t * 0.7 + fx.index)
                        ShapePath {
                            strokeColor: "transparent"
                            fillGradient: LinearGradient {
                                x1: interior.floorCenter.x
                                y1: fx.modelData.dir > 0 ? interior.bottomY : interior.topY
                                x2: interior.floorCenter.x
                                y2: fx.modelData.dir > 0 ? interior.topY : interior.bottomY
                                GradientStop { position: 0; color: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0.20) }
                                GradientStop { position: 0.45; color: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0.07) }
                                GradientStop { position: 1; color: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0) }
                            }
                            PathPolyline { path: [interior.c(3), interior.c(7), interior.c(5), interior.c(4), interior.c(0), interior.c(2), interior.c(3)] }
                        }
                    }

                    // Drifting cross-sections. Each is the floor outline moved
                    // along the chamber's vertical edge.
                    Repeater {
                        model: 3
                        Shape {
                            id: ring
                            required property int index
                            readonly property real u: {
                                var v = (index / 3 + fx.modelData.dir * interior.t / 7.5) % 1
                                return v < 0 ? v + 1 : v
                            }
                            readonly property real h: 0.06 + 0.88 * u
                            anchors.fill: parent
                            preferredRendererType: Shape.CurveRenderer
                            opacity: 0.85 * Math.pow(Math.sin(Math.PI * u), 1.4)
                            transform: [
                                Scale {
                                    origin.x: interior.floorCenter.x
                                    origin.y: interior.floorCenter.y
                                    xScale: 1 + (interior.growth - 1) * ring.h
                                    yScale: 1 + (interior.growth - 1) * ring.h
                                },
                                Translate { x: interior.edge.x * ring.h; y: interior.edge.y * ring.h }
                            ]
                            // Far half and the faint plane.
                            ShapePath {
                                strokeColor: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0.32)
                                strokeWidth: 1 / interior.zoom
                                fillColor: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0.06)
                                joinStyle: ShapePath.RoundJoin
                                PathPolyline { path: [interior.c(2), interior.c(0), interior.c(4), interior.c(6), interior.c(2)] }
                            }
                            // Near half, crisper.
                            ShapePath {
                                strokeColor: Qt.rgba(fx.tint.r, fx.tint.g, fx.tint.b, 0.9)
                                strokeWidth: 1.4 / interior.zoom
                                fillColor: "transparent"
                                capStyle: ShapePath.RoundCap
                                joinStyle: ShapePath.RoundJoin
                                PathPolyline { path: [interior.c(2), interior.c(0), interior.c(4)] }
                            }
                        }
                    }
                }
            }
        }
    }
}
