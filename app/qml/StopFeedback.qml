import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Truthful stop result: per-channel output-disable readback from the backend.
// Never infers a physical shutdown from a button press.
Rectangle {
    id: box

    property var results: []
    property bool latched: false
    property bool canReset: false
    property bool canOverride: false
    signal resetRequested()
    signal overrideRequested()
    readonly property Theme theme: Theme {}

    readonly property bool hasResults: results.length > 0
    readonly property bool allConfirmed: {
        if (results.length < 4)
            return false
        for (var ch = 1; ch <= 4; ++ch) {
            var r = resultFor(ch)
            if (!r || r.confirmed !== true)
                return false
        }
        return true
    }
    readonly property bool unconfirmed: hasResults && !allConfirmed
    readonly property var errors: {
        var list = []
        for (var i = 0; i < results.length; ++i) {
            var r = results[i]
            if (r && r.confirmed !== true && r.error)
                list.push("CH" + r.channel + ": " + String(r.error).trim())
        }
        return list
    }

    function resultFor(ch) {
        for (var i = 0; i < results.length; ++i) {
            if (results[i] && results[i].channel === ch)
                return results[i]
        }
        return null
    }

    visible: hasResults || latched
    implicitHeight: column.implicitHeight + 32
    radius: theme.radius
    color: allConfirmed ? theme.successSoft : unconfirmed ? theme.dangerSoft : theme.warningSoft
    border.width: unconfirmed ? 2 : 1
    border.color: allConfirmed ? Qt.rgba(0.09, 0.47, 0.29, 0.25) : unconfirmed ? theme.danger : Qt.rgba(0.6, 0.35, 0, 0.25)

    Accessible.role: Accessible.AlertMessage
    Accessible.name: title.text + ". " + detail.text

    ColumnLayout {
        id: column
        anchors.fill: parent
        anchors.margins: 16
        spacing: 10

        RowLayout {
            Layout.fillWidth: true
            spacing: 16

            ColumnLayout {
                Layout.fillWidth: true
                spacing: 2

                Label {
                    id: title
                    Layout.fillWidth: true
                    wrapMode: Text.Wrap
                    text: box.allConfirmed ? "Outputs off · Readback confirmed"
                        : box.unconfirmed ? "STOP NOT CONFIRMED"
                        : "Stop lock active · Awaiting readback"
                    color: box.allConfirmed ? box.theme.success : box.unconfirmed ? box.theme.danger : box.theme.warning
                    font.pixelSize: box.unconfirmed ? 16 : 14
                    font.weight: Font.Bold
                }
                Label {
                    id: detail
                    Layout.fillWidth: true
                    visible: box.unconfirmed
                    wrapMode: Text.Wrap
                    text: box.unconfirmed ? "Use the physical emergency stop or isolate actuator power." : ""
                    color: box.theme.danger
                    font.pixelSize: 13
                    font.weight: Font.DemiBold
                }
            }

            AppButton {
                visible: box.latched
                enabled: box.canOverride
                text: "Override Lock"
                variant: "secondary"
                Accessible.name: "Override stop lock after verifying fresh output readback"
                onClicked: box.overrideRequested()
            }
        }

        Flow {
            Layout.fillWidth: true
            visible: box.hasResults
            spacing: 8

            Repeater {
                model: 4
                Pill {
                    required property int index
                    readonly property var result: box.resultFor(index + 1)
                    text: "CH" + (index + 1) + " " + box.theme.channelNames[index] + " · "
                          + (result && result.confirmed === true ? "Off confirmed" : "Not confirmed")
                    tone: result && result.confirmed === true ? "success" : "danger"
                    dot: true
                }
            }
        }

        Repeater {
            model: box.errors
            Label {
                required property var modelData
                Layout.fillWidth: true
                text: modelData
                color: box.theme.danger
                font.pixelSize: 12
                elide: Text.ElideRight
            }
        }
    }
}
