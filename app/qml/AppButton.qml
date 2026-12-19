import QtQuick
import QtQuick.Controls.Basic

// Capsule buttons. variant: primary (ink) | danger | secondary (tinted) |
// outline (tinted, quieter) | ghost (text only). An optional glyph leads the label.
Button {
    id: control

    property string variant: "secondary"
    property bool compact: false
    property bool capsule: true
    property string glyph: ""
    readonly property Theme theme: Theme {}

    readonly property bool solid: variant === "primary" || variant === "danger"
    readonly property color baseColor: variant === "primary" ? theme.ink : theme.danger
    readonly property color fillColor: {
        if (solid && !enabled)      // quiet, not a dead grey slab
            return Qt.rgba(0.07, 0.07, 0.10, 0.06)
        if (solid)
            return down ? Qt.darker(baseColor, 1.2) : hovered ? Qt.lighter(baseColor, variant === "primary" ? 1.5 : 1.08) : baseColor
        if (variant === "ghost")
            return down ? theme.pressed : hovered ? theme.hover : "transparent"
        var a = variant === "outline" ? 0.04 : 0.06
        return Qt.rgba(0.07, 0.07, 0.10, down ? a + 0.07 : hovered ? a + 0.035 : a)
    }
    readonly property color labelColor: solid && !enabled ? theme.textFaint
                                      : solid ? "#FFFFFF"
                                      : variant === "ghost" && !hovered ? theme.textMuted : theme.text

    implicitHeight: compact ? 30 : theme.controlHeight
    leftPadding: (compact ? 12 : 18) - (glyph ? 2 : 0)
    rightPadding: compact ? 12 : 18
    topPadding: 0
    bottomPadding: 0
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    opacity: enabled || solid ? 1 : 0.4
    Behavior on opacity { NumberAnimation { duration: control.theme.motion } }
    font.family: theme.fontFamily
    font.pixelSize: compact ? 12 : 13
    font.weight: Font.DemiBold

    Accessible.role: Accessible.Button
    Accessible.name: text

    contentItem: Item {
        implicitWidth: row.implicitWidth
        implicitHeight: row.implicitHeight
        Row {
            id: row
            anchors.centerIn: parent
            spacing: control.compact ? 5 : 7
            Glyph {
                visible: control.glyph !== ""
                name: control.glyph
                size: control.compact ? 13 : 15
                color: control.labelColor
                anchors.verticalCenter: parent.verticalCenter
            }
            Text {
                text: control.text
                font: control.font
                color: control.labelColor
                anchors.verticalCenter: parent.verticalCenter
                Behavior on color { ColorAnimation { duration: control.theme.motionFast } }
            }
        }
    }

    background: Rectangle {
        implicitWidth: control.compact ? 44 : 64
        implicitHeight: control.implicitHeight
        radius: control.capsule ? height / 2 : control.theme.radiusSmall + 2
        color: control.fillColor
        Behavior on color { ColorAnimation { duration: control.theme.motionFast } }
        scale: control.down ? 0.97 : 1
        Behavior on scale { NumberAnimation { duration: control.theme.motionFast; easing.type: Easing.OutCubic } }

        Rectangle {
            anchors.fill: parent
            anchors.margins: -3
            radius: parent.radius + 3
            color: "transparent"
            border.width: 2
            border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
            visible: control.visualFocus
        }
    }
}
