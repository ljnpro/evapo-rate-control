import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

Rectangle {
    id: notice
    objectName: "controlNotice"
    property var theme: Theme {}
    property var notices: []
    property bool expanded: false
    property string detailSnapshot: ""
    property string snapshotKey: ""
    readonly property bool advisory: notices.length > 0 && notices.every(function (w) { return w.advisory === true })
    readonly property string summary: notices.map(function (w) { return w.line }).join("\n")
    readonly property string noticeKey: notices.map(function (w) { return w.prefix + ":" + w.message }).join("\n")
    function captureDetails() {
        detailSnapshot = notices.map(function (w) { return w.detail }).join("\n\n")
        snapshotKey = notices.map(function (w) { return w.prefix + ":" + w.message }).join("\n")
    }
    onExpandedChanged: if (expanded) captureDetails()
    onNoticesChanged: if (notices.length === 0) expanded = false
    onNoticeKeyChanged: if (expanded && snapshotKey !== noticeKey) captureDetails()

    visible: notices.length > 0
    implicitHeight: content.implicitHeight + 16
    radius: theme.radius
    color: advisory ? theme.neutralSoft : theme.warningSoft
    Accessible.role: advisory ? Accessible.StaticText : Accessible.AlertMessage
    Accessible.name: summary

    ColumnLayout {
        id: content
        x: 12
        y: 8
        width: parent.width - 24
        spacing: 10

        RowLayout {
            Layout.fillWidth: true
            spacing: 10
            Rectangle {
                implicitWidth: 6
                implicitHeight: 6
                radius: 3
                color: notice.advisory ? notice.theme.textMuted : notice.theme.warning
            }
            Label {
                objectName: "controlNoticeSummary"
                Layout.fillWidth: true
                text: notice.summary
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                maximumLineCount: 3
                elide: Text.ElideRight
                color: notice.advisory ? notice.theme.textMuted : notice.theme.warning
                font.pixelSize: 13
                font.weight: Font.DemiBold
            }
            AppButton {
                objectName: "controlNoticeToggle"
                text: notice.expanded ? "Hide details" : "Details"
                compact: true
                Accessible.name: notice.expanded ? "Hide control notice details" : "Show control notice details"
                onClicked: notice.expanded = !notice.expanded
            }
        }

        ColumnLayout {
            Layout.fillWidth: true
            visible: notice.expanded
            spacing: 8
            Rectangle {
                Layout.fillWidth: true
                implicitHeight: 1
                color: notice.theme.hairline
            }
            RowLayout {
                Layout.fillWidth: true
                Label {
                    Layout.fillWidth: true
                    text: "Diagnostic snapshot · Select text to copy"
                    textFormat: Text.PlainText
                    wrapMode: Text.Wrap
                    color: notice.theme.textMuted
                    font.pixelSize: 12
                }
                AppButton {
                    objectName: "controlNoticeRefresh"
                    text: "Refresh"
                    compact: true
                    Accessible.name: "Refresh control diagnostic snapshot"
                    onClicked: notice.captureDetails()
                }
            }
            ScrollView {
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(180, details.implicitHeight + 8)
                clip: true
                TextArea {
                    id: details
                    objectName: "controlNoticeDetails"
                    text: notice.detailSnapshot
                    textFormat: TextEdit.PlainText
                    readOnly: true
                    selectByMouse: true
                    wrapMode: TextEdit.WrapAnywhere
                    font.family: notice.theme.monoFamily
                    font.pixelSize: 11
                    color: notice.theme.text
                    background: null
                    Accessible.name: "Full control diagnostic snapshot"
                }
            }
        }
    }
}
