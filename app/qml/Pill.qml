import QtQuick
import QtQuick.Controls.Basic

// Quiet status capsule. tone: neutral | success | warning | danger | accent
Rectangle {
    id: pill

    property string text
    property string tone: "neutral"
    property color accent: theme.textMuted
    property bool dot: false
    property bool large: false
    readonly property Theme theme: Theme {}

    readonly property color fg: tone === "success" ? theme.success
                              : tone === "warning" ? theme.warning
                              : tone === "danger" ? theme.danger
                              : tone === "accent" ? accent : theme.textMuted
    readonly property color bgColor: tone === "success" ? theme.successSoft
                                   : tone === "warning" ? theme.warningSoft
                                   : tone === "danger" ? theme.dangerSoft
                                   : tone === "accent" ? Qt.rgba(accent.r, accent.g, accent.b, 0.11) : theme.neutralSoft

    implicitHeight: large ? 28 : 24
    implicitWidth: row.implicitWidth + (large ? 24 : 20)
    radius: height / 2
    color: bgColor
    Behavior on color { ColorAnimation { duration: pill.theme.motion } }
    Behavior on implicitWidth { NumberAnimation { duration: pill.theme.motion; easing.type: Easing.OutCubic } }

    Accessible.role: Accessible.StaticText
    Accessible.name: text

    Row {
        id: row
        anchors.centerIn: parent
        spacing: 7

        // Dot with a soft halo; static, never blinking.
        Item {
            visible: pill.dot
            width: 8
            height: 8
            anchors.verticalCenter: parent.verticalCenter
            Rectangle {
                anchors.centerIn: parent
                width: 8
                height: 8
                radius: 4
                color: Qt.rgba(pill.fg.r, pill.fg.g, pill.fg.b, 0.22)
            }
            Rectangle {
                anchors.centerIn: parent
                width: 5
                height: 5
                radius: 2.5
                color: pill.fg
                Behavior on color { ColorAnimation { duration: pill.theme.motion } }
            }
        }
        Label {
            text: pill.text
            color: pill.fg
            font.pixelSize: pill.large ? 13 : 12
            font.weight: Font.DemiBold
            anchors.verticalCenter: parent.verticalCenter
            Behavior on color { ColorAnimation { duration: pill.theme.motion } }
        }
    }
}
