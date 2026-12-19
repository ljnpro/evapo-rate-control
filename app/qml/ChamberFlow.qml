import QtQuick

// Flow markers travelling along projected hose centre-lines (drying loops).
// paths: [{ pts: [[x, y, visibility, isolatedVisibility], ...] in parent
// pixels, length: mm }]. Visibility comes from offline ray casts: 1 direct,
// 0.6 behind clear acrylic, 0 occluded, so markers fade where the hose is
// hidden. The isolated value ignores parts of other subsystems; `isoMix`
// blends to it while the drying subsystem is shown alone. Speed is illustrative.
Item {
    id: flow

    property real t: 0
    property var paths: []
    property real speed: 60          // mm per second, illustrative only
    property real spacing: 70        // mm between markers
    property real dotSize: 9
    property real isoMix: 0
    property url sprite

    function sample(path, s) {
        var pts = path.pts
        var n = pts.length
        if (n < 2)
            return { x: 0, y: 0, v: 0 }
        var f = Math.max(0, Math.min(1, s / path.length)) * (n - 1)
        var i = Math.min(n - 2, Math.floor(f))
        var k = f - i
        var a = pts[i], b = pts[i + 1]
        var va = a[2] + (a[3] - a[2]) * isoMix, vb = b[2] + (b[3] - b[2]) * isoMix
        return { x: a[0] + (b[0] - a[0]) * k, y: a[1] + (b[1] - a[1]) * k, v: va + (vb - va) * k }
    }

    Repeater {
        model: flow.paths

        Item {
            id: lane
            required property var modelData
            readonly property int dots: Math.max(2, Math.floor(modelData.length / flow.spacing))
            anchors.fill: parent

            Repeater {
                model: lane.dots

                Image {
                    required property int index
                    readonly property real s: (flow.t * flow.speed + index * lane.modelData.length / lane.dots) % lane.modelData.length
                    readonly property var p: flow.sample(lane.modelData, s)
                    readonly property real edge: Math.min(1, s / 18, (lane.modelData.length - s) / 18)
                    source: flow.sprite
                    sourceSize: Qt.size(48, 48)
                    smooth: true
                    width: flow.dotSize
                    height: flow.dotSize
                    x: p.x - width / 2
                    y: p.y - height / 2
                    opacity: Math.max(0, Math.min(1, p.v * 1.15)) * Math.max(0, edge)
                }
            }
        }
    }
}
