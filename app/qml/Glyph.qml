import QtQuick
import QtQuick.Shapes

// Small vector glyphs on a 16-unit grid, drawn with the curve renderer so
// they stay crisp at any scale. Filled glyphs carry a matching soft stroke.
Shape {
    id: glyph

    property string name
    property color color: "#1D1D1F"
    property real size: 16
    property real weight: 1.6

    readonly property var table: ({
        play: { d: "M5.2 3.6 L12.6 8 L5.2 12.4 Z", fill: true },
        check: { d: "M3.4 8.4 L6.5 11.4 L12.6 4.6", fill: false },
        stop: { d: "M4.6 4.6 L11.4 4.6 L11.4 11.4 L4.6 11.4 Z", fill: true },
        save: { d: "M8 2.8 L8 10 M4.9 7.1 L8 10.2 L11.1 7.1 M3 12.9 L13 12.9", fill: false },
        export: { d: "M8 10.2 L8 2.6 M5 5.4 L8 2.4 L11 5.4 M3.2 9.4 L3.2 12.2 Q3.2 13.4 4.4 13.4 L11.6 13.4 Q12.8 13.4 12.8 12.2 L12.8 9.4", fill: false },
        sliders: { d: "M2.6 5 L7.6 5 M11.6 5 L13.4 5 M9.6 3.1 A1.9 1.9 0 1 1 9.6 6.9 A1.9 1.9 0 1 1 9.6 3.1 M2.6 11 L4.4 11 M8.4 11 L13.4 11 M6.4 9.1 A1.9 1.9 0 1 1 6.4 12.9 A1.9 1.9 0 1 1 6.4 9.1", fill: false },
        back: { d: "M10 3.4 L5.4 8 L10 12.6", fill: false },
        close: { d: "M4.4 4.4 L11.6 11.6 M11.6 4.4 L4.4 11.6", fill: false },
        up: { d: "M8 13 L8 3.4 M4.4 7 L8 3.4 L11.6 7", fill: false },
        down: { d: "M8 3 L8 12.6 M4.4 9 L8 12.6 L11.6 9", fill: false },
        steady: { d: "M2.8 8 L12.8 8 M9.2 4.4 L12.8 8 L9.2 11.6", fill: false },
        dot: { d: "M8 5 A3 3 0 1 1 8 11 A3 3 0 1 1 8 5 Z", fill: true }
    })
    readonly property var entry: table[name] || table.dot

    implicitWidth: size
    implicitHeight: size
    preferredRendererType: Shape.CurveRenderer

    ShapePath {
        scale: Qt.size(glyph.size / 16, glyph.size / 16)
        strokeColor: glyph.color
        strokeWidth: glyph.entry.fill ? 1.1 : glyph.weight
        fillColor: glyph.entry.fill ? glyph.color : "transparent"
        capStyle: ShapePath.RoundCap
        joinStyle: ShapePath.RoundJoin
        PathSvg { path: glyph.entry.d }
    }
}
