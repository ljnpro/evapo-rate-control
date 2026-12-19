import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Focused subsystem: the channel's state from controller readback, what the
// subsystem does, and its group's average (with the measured trend) and
// target. Typography only. The state is a status, never a control:
//   On  = output enabled (Working when output > 0, Armed at 0)
//   Off = output disabled
//   Otherwise the readback reason (Offline, Stale, Sensor …) in amber.
ColumnLayout {
    id: panel

    property var subsystem: null       // { name, ch, group, unit, effect }
    property string work: "unknown"
    property var info: ({})
    property color accent: theme.textMuted
    property bool showChannels: false
    property int decimals: 1
    property var average: null         // group mean (already gated) or null
    property var trend: null           // Readout.trendInfo { glyph, text } or null
    property var target: null          // applied target or null
    property bool showTarget: false
    property bool conflict: false      // both outputs of this pair report working
    property real k: 1
    readonly property Theme theme: Theme {}

    readonly property var ch: info && info.channel ? info.channel : null
    readonly property bool known: work !== "unknown"
    // On only while fresh readback reports output > 0; enabled at 0 is Armed.
    readonly property bool isOn: work === "working"
    readonly property bool armed: work === "armed"
    readonly property string switchText: !known ? "Unknown" : isOn ? "On" : armed ? "Armed" : "Off"
    // Enabled at 0: the backend tells a local device limit (the controller's own
    // SP/HY) apart from no reported output. Readback, not contact feedback.
    readonly property string outputBlock: info && typeof info.outputBlock === "string" ? info.outputBlock : ""
    readonly property string detailText: work === "working" ? "Working"
                                       : armed && outputBlock === "device_ceiling" ? "Held at device limit"
                                       : armed && outputBlock === "not_responding" ? "No output reported"
                                       : armed ? "Enabled · output 0"
                                       : work === "off" ? "Output disabled"
                                       : (info && info.reason ? info.reason : "No data")
    readonly property string unit: subsystem ? subsystem.unit : ""

    spacing: 0

    Accessible.role: Accessible.Grouping
    Accessible.name: subsystem ? "CH" + subsystem.ch + " " + subsystem.name + ". " + switchText + ", " + detailText
                                 + (conflict ? ". Both outputs of this pair report output" : "") : ""

    component Fact: RowLayout {
        property string key
        property string value
        property color valueColor: panel.theme.text
        property string glyph: ""
        Layout.fillWidth: true
        Layout.topMargin: 9
        spacing: 12
        Label {
            text: parent.key
            color: panel.theme.textMuted
            font.pixelSize: 13
        }
        Item { Layout.fillWidth: true }
        Glyph {
            visible: parent.glyph !== ""
            name: parent.glyph
            size: 12
            weight: 1.7
            color: panel.theme.textMuted
        }
        Label {
            text: parent.value
            color: parent.valueColor
            font.pixelSize: 13
            font.weight: Font.DemiBold
            font.features: ({ "tnum": 1 })
        }
    }

    Label {
        text: panel.subsystem ? ("CH" + panel.subsystem.ch + "  ·  " + panel.subsystem.group).toUpperCase() : ""
        color: panel.theme.textMuted
        font.pixelSize: 11
        font.weight: Font.DemiBold
        font.letterSpacing: 1.3
    }
    Label {
        Layout.topMargin: 2
        text: panel.subsystem ? panel.subsystem.name : ""
        color: panel.theme.text
        font.pixelSize: Math.round(34 * panel.k)
        font.weight: Font.DemiBold
        font.letterSpacing: -0.6
    }

    // Channel state from readback.
    RowLayout {
        Layout.topMargin: 12
        spacing: 10
        Rectangle {
            implicitWidth: switchRow.implicitWidth + 24
            implicitHeight: 30
            radius: 15
            color: !panel.known ? panel.theme.warningSoft
                 : panel.isOn ? panel.accent
                 : panel.theme.neutralSoft
            Behavior on color { ColorAnimation { duration: panel.theme.motion } }
            Row {
                id: switchRow
                anchors.centerIn: parent
                spacing: 7
                // Same marks as the stage labels: solid = output, ring = armed at 0.
                Rectangle {
                    width: 8
                    height: 8
                    radius: 4
                    anchors.verticalCenter: parent.verticalCenter
                    color: !panel.known ? panel.theme.warning : panel.isOn ? "#FFFFFF"
                         : panel.armed ? "transparent" : panel.theme.textFaint
                    border.width: panel.armed ? 1.5 : 0
                    border.color: panel.accent
                }
                Label {
                    text: panel.switchText
                    color: !panel.known ? panel.theme.warning : panel.isOn ? "#FFFFFF"
                         : panel.armed ? panel.theme.text : panel.theme.textMuted
                    font.pixelSize: 13
                    font.weight: Font.Bold
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
        }
        Label {
            text: panel.detailText
            color: panel.known ? panel.theme.textMuted : panel.theme.warning
            font.pixelSize: 13
            HoverHandler { id: detailHover }
            ToolTip.visible: detailHover.hovered && ToolTip.text !== ""
            ToolTip.delay: 500
            ToolTip.text: panel.work !== "armed" ? ""
                          : panel.outputBlock === "device_ceiling" ? "Output is enabled, but the controller's own setpoint/hysteresis holds it at 0."
                          : panel.outputBlock === "not_responding" ? "Output is enabled and not held by the device limit, yet the controller reports 0."
                          : ""
        }
    }
    Label {
        visible: panel.conflict
        Layout.topMargin: 8
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        text: "Both outputs of this pair report output"
        color: panel.theme.danger
        font.pixelSize: 12
        font.weight: Font.DemiBold
    }

    Item { Layout.preferredHeight: 10 }

    Fact {
        key: "Output"
        value: panel.known && panel.ch && panel.theme.isNum(panel.ch.output) ? String(panel.ch.output) : "—"
    }
    Fact {
        key: "Effect"
        value: panel.subsystem ? panel.subsystem.effect : ""
        valueColor: panel.theme.textMuted
    }
    Fact {
        key: (panel.subsystem ? panel.subsystem.group : "") + " average"
        value: panel.theme.isNum(panel.average) ? panel.theme.fixed(panel.average, panel.decimals) + " " + panel.unit : "—"
    }
    Fact {
        visible: panel.trend !== null && panel.theme.isNum(panel.average)
        key: "Measured trend"
        glyph: panel.trend ? panel.trend.glyph : ""
        value: panel.trend ? panel.trend.text : ""
        valueColor: panel.theme.textMuted
    }
    Fact {
        visible: panel.showTarget
        key: "Target"
        value: panel.theme.isNum(panel.target) ? panel.theme.fixed(panel.target, panel.decimals) + " " + panel.unit : "Off"
    }
    Fact {
        visible: panel.showChannels
        key: "CH" + (panel.subsystem ? panel.subsystem.ch : "") + " sensor"
        value: panel.info && panel.info.available === true && panel.ch
               ? panel.theme.fixed(panel.ch.pv, panel.theme.isNum(panel.ch.decimals) ? panel.ch.decimals : panel.decimals) + " " + panel.unit : "—"
    }

    // Subsystem-specific note (Cooling: experiments never use the compressor).
    Label {
        visible: text !== ""
        Layout.topMargin: 12
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        text: panel.info && typeof panel.info.note === "string" ? panel.info.note : ""
        color: panel.theme.textMuted
        font.pixelSize: 12
    }
    Label {
        Layout.topMargin: 16
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        text: "Shown alone. State from controller readback; motion is illustrative."
        color: panel.theme.textFaint
        font.pixelSize: 11
    }
}
