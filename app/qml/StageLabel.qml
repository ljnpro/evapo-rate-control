import QtQuick
import QtQuick.Controls.Basic

// Subsystem label on the chamber stage: type directly on the canvas, no chip.
// The dot is the channel's readback state: filled and breathing while
// working, a ring while armed, hollow grey when off, amber when unknown.
// Clicking (or Enter) opens the focused view of the subsystem.
AbstractButton {
    id: label

    property string name
    property int chNumber: 1
    property bool leftSide: false
    property color accent: theme.textMuted
    property string work: "unknown"
    property var info: ({})
    property bool showChannels: false
    property string unit
    property int decimals: 1
    property real t: 0
    property bool highlighted: false
    readonly property Theme theme: Theme {}

    readonly property var ch: info && info.channel ? info.channel : null
    readonly property bool working: work === "working"
    readonly property string stateText: work === "working" ? "Working"
                                      : work === "armed" ? "Armed"
                                      : work === "off" ? "Off"
                                      : (info && info.reason ? info.reason : "No data")
    readonly property color stateColor: working ? accent : work === "unknown" ? theme.warning : theme.textMuted
    readonly property string pvText: info && info.available === true && ch
                                     ? theme.fixed(ch.pv, theme.isNum(ch.decimals) ? ch.decimals : decimals) + " " + unit : "—"
    // Leader attachment point, relative to this item.
    readonly property real dotX: leftSide ? width - 6 : 6
    readonly property real dotY: 10
    readonly property bool hot: hovered || highlighted || visualFocus

    implicitWidth: row.implicitWidth
    implicitHeight: row.implicitHeight
    hoverEnabled: true
    focusPolicy: Qt.StrongFocus
    Accessible.role: Accessible.Button
    Accessible.name: "CH" + chNumber + " " + name + ", " + stateText
                     + (showChannels ? ", " + pvText : "") + ". Show subsystem"

    contentItem: Row {
        id: row
        layoutDirection: label.leftSide ? Qt.RightToLeft : Qt.LeftToRight
        spacing: 9

        Item {
            width: 12
            height: 20
            Rectangle {
                anchors.centerIn: parent
                width: 20
                height: 20
                radius: 10
                visible: label.working
                color: Qt.rgba(label.accent.r, label.accent.g, label.accent.b, 0.13 + 0.09 * Math.sin(label.t * 2.1))
            }
            Rectangle {
                anchors.centerIn: parent
                width: 8
                height: 8
                radius: 4
                color: label.working ? label.accent : label.theme.canvas
                border.width: label.working ? 0 : 1.5
                border.color: label.work === "armed" ? label.accent
                            : label.work === "unknown" ? label.theme.warning : label.theme.borderStrong
                Behavior on color { ColorAnimation { duration: label.theme.motion } }
            }
        }

        Column {
            spacing: 1
            Label {
                anchors.right: label.leftSide ? parent.right : undefined
                text: label.name
                color: label.theme.text
                font.pixelSize: 13
                font.weight: Font.DemiBold
                font.underline: label.hot
            }
            Label {
                anchors.right: label.leftSide ? parent.right : undefined
                text: (label.showChannels ? "CH" + label.chNumber + "  " : "") + label.stateText
                color: label.stateColor
                font.pixelSize: 12
                Behavior on color { ColorAnimation { duration: label.theme.motion } }
            }
            Label {
                anchors.right: label.leftSide ? parent.right : undefined
                visible: label.showChannels
                text: label.pvText
                color: label.theme.textMuted
                font.pixelSize: 12
                font.features: ({ "tnum": 1 })
            }
        }
    }
    background: Item {}
}
