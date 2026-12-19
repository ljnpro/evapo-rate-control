import QtQuick

// Stateless soft-sprite emitter. Every sprite's position, size and opacity is
// a pure function of the shared stage clock `t` (seconds), so nothing animates
// on its own: when the clock stops, the scene stops redrawing entirely.
// Illustrative motion only; not measured airflow or mist output.
Item {
    id: emitter

    property real t: 0
    property int count: 9
    property real life: 3.0              // seconds per sprite cycle
    property var origins: []             // [Qt.point] in parent pixels
    property point target: Qt.point(0, 0)
    property real spread: 24             // lateral jitter, pixels
    property real rise: 0                // extra upward drift over a life, pixels
    property real size0: 18
    property real size1: 56
    property real peak: 0.35             // maximum opacity
    property real seed: 0
    property url sprite

    function rand(i, k) {
        var v = Math.sin((i + 1) * 12.9898 + (k + seed) * 78.233) * 43758.5453
        return v - Math.floor(v)
    }

    Repeater {
        model: emitter.origins.length > 0 ? emitter.count : 0

        Image {
            id: sprite
            required property int index
            readonly property real r1: emitter.rand(index, 1)
            readonly property real r2: emitter.rand(index, 2)
            readonly property real r3: emitter.rand(index, 3)
            readonly property real u: (emitter.t / emitter.life + index / emitter.count + r1 * 0.37) % 1
            readonly property point origin: emitter.origins[index % emitter.origins.length]
            readonly property real eased: 1 - Math.pow(1 - u, 1.7)
            readonly property real s: emitter.size0 + (emitter.size1 - emitter.size0) * u

            source: emitter.sprite
            sourceSize: Qt.size(128, 128)
            smooth: true
            width: s
            height: s
            rotation: r3 * 360 + u * 50
            x: origin.x + (emitter.target.x - origin.x) * eased + (r2 - 0.5) * emitter.spread * (0.35 + u) - s / 2
            y: origin.y + (emitter.target.y - origin.y) * eased - emitter.rise * u
               + (r3 - 0.5) * emitter.spread * 0.5 * u - s / 2
            opacity: emitter.peak * Math.pow(Math.sin(Math.PI * u), 1.3)
        }
    }
}
