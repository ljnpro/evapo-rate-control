import QtQuick
import QtQuick.Controls.Basic

// Average-first readout for one interlocked group (Temperature or Humidity).
// - The large number is the pair mean, the value control acts on. It is shown
//   only when both raw readings are fresh and valid.
// - The trend line is the measured slope of real mean samples (computed by
//   Main from recorded rows); without enough fresh samples it is hidden.
// - The sensor-gap warning is advisory and never replaces the control phase.
// - While the operator scrubs a chart, the readout shows that moment instead.
Item {
    id: readout

    property string title
    property string unit
    property string transitionStatus: ""
    property string transitionDetail: ""
    property var pair: null
    property bool running: false
    property string runMode: ""
    property int decimals: 1
    property int chA: 1
    property int chB: 2
    property var infoA: ({})
    property var infoB: ({})
    property var trend: null                  // { perMin, seconds } | null
    property var scrub: null                  // { time, mean, target } | null
    property real k: 1                        // type scale
    signal statusClicked(int channel)
    signal statusHovered(int channel, bool hovered)   // lets the stage preview that subsystem
    readonly property Theme theme: Theme {}

    readonly property string phase: pair && typeof pair.phase === "string" ? pair.phase : ""
    readonly property int activeChannel: pair && theme.isNum(pair.active_channel) ? pair.active_channel : 0
    readonly property bool holding: phase === "holding"
    // The pair's permitted channel per fresh readback: enabled but reporting 0
    // is armed, not acting (same meaning as the stage labels). Unknown readback
    // keeps the plain phase name.
    readonly property var activeInfo: activeChannel === chA ? infoA : activeChannel === chB ? infoB : null
    readonly property bool activeArmed: !!activeInfo && activeInfo.fresh === true && !!activeInfo.channel
                                        && activeInfo.channel.output_disabled === false
                                        && theme.isNum(activeInfo.channel.output) && activeInfo.channel.output <= 0
    // A correction pulse is off and the controller is watching its delayed
    // response. Only for a running, enabled pair with valid readings; Off,
    // Fault, Reached and an active output keep their own status.
    readonly property var controlInfo: pair && pair.control && typeof pair.control === "object" ? pair.control : ({})
    readonly property bool settling: running && !!pair && theme.isNum(pair.target) && meanAvailable
                                     && controlInfo.response_status === "observing"
                                     && (phase === "idle" || phase === "holding" || phase === "ready" || phase === "buffer")
    // Bounded retries found no response and the actuator is inhibited: never
    // present that as Holding (the backend keeps the real target error).
    readonly property bool unconfirmed: running && !!pair && theme.isNum(pair.target)
                                        && controlInfo.response_status === "unconfirmed"
                                        && (phase === "idle" || phase === "holding" || phase === "ready" || phase === "buffer")
    readonly property bool meanAvailable: !!infoA && infoA.available === true && infoA.fresh === true
                                         && !!infoB && infoB.available === true && infoB.fresh === true
                                         && !!pair && theme.isNum(pair.mean_pv)
    readonly property string meanText: meanAvailable ? theme.fixed(pair.mean_pv, decimals) : "—"
    readonly property bool differenceWarning: meanAvailable && pair.difference_warning === true
                                             && theme.isNum(pair.sensor_difference)
    readonly property string differenceText: differenceWarning
                                             ? "Sensor gap " + theme.fixed(pair.sensor_difference, decimals) + " " + unit : ""
    readonly property bool transitionVisible: transitionStatus !== "" && running && meanAvailable && !unconfirmed
                                              && phase !== "fault" && phase !== "disabled"
    readonly property real bufferRemaining: pair && theme.isNum(pair.remaining_s) ? Math.max(0, pair.remaining_s) : 0
    readonly property bool waiting: running && !!pair && theme.isNum(pair.target) && meanAvailable
                                    && phase === "buffer" && activeChannel === 0
    readonly property bool startupWait: waiting && chA === 3 && chB === 4
                                        && controlInfo.decision === "native_prior_history_coast"
                                        && ["decay", "observation", "thermal_observation"].indexOf(controlInfo.native_startup_stage) >= 0
    readonly property real startupRemaining: startupWait && controlInfo.native_startup_stage !== "observation"
                                             && theme.isNum(controlInfo.native_startup_remaining_s)
                                             ? Math.max(bufferRemaining, controlInfo.native_startup_remaining_s) : bufferRemaining
    readonly property bool regulating: waiting && chA === 1 && chB === 2 && bufferRemaining <= 0
                                        && ["pulse_wait", "temperature_pulse_wait"].indexOf(controlInfo.reason) >= 0
    // A buffer phase can be an event-based wait. Show a timer only when the
    // host supplies a finite positive duration; zero is not a countdown.
    readonly property string statusText: {
        if (transitionVisible)
            return transitionStatus
        if (unconfirmed)
            return "No response"
        if (startupWait)
            return startupRemaining > 0
                   ? (controlInfo.native_startup_stage === "decay" ? "Settling "
                      : controlInfo.native_startup_stage === "thermal_observation" ? "Observing " : "Buffer ") + theme.mmss(startupRemaining)
                   : "Observing"
        if (phase === "buffer" && bufferRemaining > 0)
            return "Buffer " + theme.mmss(bufferRemaining)
        if (settling)
            return theme.isNum(controlInfo.coast_remaining_s) && controlInfo.coast_remaining_s > 0
                   ? "Settling " + theme.mmss(controlInfo.coast_remaining_s) : phase === "buffer" ? "Observing" : "Settling"
        if (regulating)
            return "Regulating"
        if (holding)
            return "Holding"
        switch (phase) {
        case "disabled": return "Off"
        case "idle": return running && runMode === "hold" ? "Monitoring" : "Idle"
        case "buffer": return "Waiting"
        case "reached": return "Reached"
        case "cooling": return activeArmed ? "Cooling · armed" : "Cooling"
        case "heating": return activeArmed ? "Heating · armed" : "Heating"
        case "drying": return activeArmed ? "Drying · armed" : "Drying"
        case "humidifying": return activeArmed ? "Humidifying · armed" : "Humidifying"
        case "fault": return "Fault"
        default: return phase ? phase.charAt(0).toUpperCase() + phase.slice(1) : ""
        }
    }
    readonly property string statusDetail: {
        if (transitionVisible)
            return transitionDetail
        if (startupWait) {
            if (controlInfo.native_startup_stage === "thermal_observation")
                return "Humidification waits until both temperature probes stay within 1.5 °C of the temperature target for 60 continuous seconds. The countdown starts once both readings are in range and restarts if either leaves it."
            if (controlInfo.native_startup_stage === "decay" && startupRemaining > 0)
                return "Waiting for moisture from earlier humidification to dissipate. Stable measurements are also required before humidification can resume."
            var details = {
                observation_history: "Waiting for 30 seconds of continuous measurements",
                observation_gap: "Waiting for uninterrupted measurements",
                humidity_output_not_off: "Waiting for confirmation that the humidifier is off",
                temperature_motion: "Waiting for the temperature to settle",
                humidity_rising: "Waiting for humidity to stop rising"
            }
            return (details[controlInfo.native_startup_wait_reason] || "Waiting for stable temperature and humidity measurements")
                   + " before humidification can resume. This observation stage has no fixed countdown."
        }
        if (regulating)
            return "Temperature regulation is waiting between correction pulses. The next pulse depends on the measured response, so there is no fixed countdown."
        if (phase === "buffer")
            return bufferRemaining > 0 ? "Outputs are off while the required waiting interval completes."
                   : settling ? "Observing the response to the previous correction before another output is allowed."
                   : "Waiting for control conditions to permit the next correction. There is no fixed countdown."
        return ""
    }
    readonly property color statusColor: phase === "fault" ? theme.danger
                                       : transitionVisible ? theme.textMuted
                                       : settling ? theme.textMuted
                                       : unconfirmed ? theme.warning
                                       : phase === "buffer" ? theme.warning
                                       : phase === "reached" || holding ? theme.success
                                       : activeChannel > 0 ? theme.channelColors[activeChannel - 1] : theme.textMuted
    readonly property var trendInfo: {
        if (!meanAvailable || !trend || !theme.isNum(trend.perMin))
            return null
        var v = trend.perMin
        if (Math.abs(v) < 0.5 * Math.pow(10, -decimals))
            return { glyph: "steady", text: "Steady" }
        return { glyph: v > 0 ? "up" : "down", text: Math.abs(v).toFixed(decimals) + " " + unit + "/min" }
    }
    readonly property bool scrubbing: scrub !== null
    readonly property string bigText: scrubbing ? theme.fixed(scrub.mean, decimals) : meanText

    implicitWidth: 300
    implicitHeight: column.implicitHeight

    Accessible.role: Accessible.StaticText
    Accessible.name: title + " average " + meanText + " " + unit
                     + (statusDetail ? ". " + statusDetail : "")
                     + (statusText ? ". " + statusText : "")
                     + (trendInfo ? ". Measured trend " + trendInfo.text : "")
                     + (differenceWarning ? ". " + differenceText : "")

    Column {
        id: column
        width: parent.width
        spacing: Math.round(2 * readout.k)

        Item {
            width: parent.width
            height: 20

            Label {
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                text: readout.title.toUpperCase()
                color: readout.theme.textMuted
                font.pixelSize: 11
                font.weight: Font.DemiBold
                font.letterSpacing: 1.3
            }
            // Group phase. When a subsystem is active it opens that subsystem.
            AbstractButton {
                id: status
                objectName: "readoutStatus"
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                visible: readout.statusText !== ""
                enabled: readout.activeChannel > 0
                hoverEnabled: true
                implicitWidth: statusRow.implicitWidth + 4
                implicitHeight: 20
                Accessible.role: Accessible.Button
                Accessible.name: readout.statusText + (readout.statusDetail ? ". " + readout.statusDetail : "")
                                 + (enabled ? ". Show subsystem" : "")
                onClicked: readout.statusClicked(readout.activeChannel)
                onHoveredChanged: if (enabled || !hovered) readout.statusHovered(readout.activeChannel, hovered)

                contentItem: Row {
                    id: statusRow
                    spacing: 6
                    readonly property bool ring: readout.activeArmed && readout.activeChannel > 0 && !readout.settling
                                                 && ["cooling", "heating", "drying", "humidifying"].indexOf(readout.phase) >= 0
                    Rectangle {
                        width: 7
                        height: 7
                        radius: 3.5
                        anchors.verticalCenter: parent.verticalCenter
                        color: statusRow.ring ? "transparent" : readout.statusColor
                        border.width: statusRow.ring ? 1.5 : 0
                        border.color: readout.statusColor
                        Behavior on color { ColorAnimation { duration: readout.theme.motion } }
                    }
                    Label {
                        text: readout.statusText
                        color: statusRow.ring ? readout.theme.textMuted : readout.statusColor
                        font.pixelSize: 12
                        font.weight: Font.DemiBold
                        font.underline: status.enabled && status.hovered
                        anchors.verticalCenter: parent.verticalCenter
                        Behavior on color { ColorAnimation { duration: readout.theme.motion } }
                    }
                }
                background: Item {}
            }
            // Waits have no active subsystem button. A separate hover area
            // keeps their explanation available while that button is disabled.
            Item {
                objectName: "readoutStatusHelp"
                anchors.fill: status
                HoverHandler { id: statusHover }
                ToolTip.visible: statusHover.hovered && readout.statusDetail !== ""
                ToolTip.delay: 500
                ToolTip.text: readout.statusDetail
            }
        }

        Row {
            spacing: Math.round(6 * readout.k)
            Label {
                id: big
                text: readout.bigText
                color: readout.meanAvailable || readout.scrubbing ? readout.theme.text : readout.theme.textFaint
                font.pixelSize: Math.round(58 * readout.k)
                font.weight: Font.Light
                font.letterSpacing: -1.6 * readout.k
                font.features: ({ "tnum": 1 })
            }
            Label {
                text: readout.unit
                color: readout.theme.textFaint
                font.pixelSize: Math.round(18 * readout.k)
                font.weight: Font.Normal
                anchors.baseline: big.baseline
            }
        }

        Item {
            width: parent.width
            height: 20

            // Scrubbing: the moment under the cursor.
            Label {
                visible: readout.scrubbing
                anchors.verticalCenter: parent.verticalCenter
                text: readout.scrubbing
                      ? readout.theme.clock(readout.scrub.time, true) + "  ·  Target "
                        + (readout.theme.isNum(readout.scrub.target) ? readout.theme.fixed(readout.scrub.target, readout.decimals) + " " + readout.unit : "Off")
                      : ""
                color: readout.theme.textMuted
                font.pixelSize: 12
            }
            // Live: measured trend, then the advisory sensor gap.
            Row {
                visible: !readout.scrubbing
                anchors.verticalCenter: parent.verticalCenter
                spacing: 14
                Row {
                    id: trendRow
                    visible: readout.trendInfo !== null
                    spacing: 4
                    Glyph {
                        name: readout.trendInfo ? readout.trendInfo.glyph : "steady"
                        size: 13
                        weight: 1.7
                        color: readout.theme.textMuted
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    Label {
                        text: readout.trendInfo ? readout.trendInfo.text : ""
                        color: readout.theme.textMuted
                        font.pixelSize: 12
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    HoverHandler { id: trendHover }
                    ToolTip.visible: trendHover.hovered
                    ToolTip.delay: 500
                    ToolTip.text: "Measured from the average over the last " + (readout.trend ? Math.round(readout.trend.seconds) : 60) + " s"
                }
                Row {
                    visible: readout.differenceWarning
                    spacing: 6
                    Rectangle {
                        width: 6
                        height: 6
                        radius: 3
                        color: readout.theme.warning
                        anchors.verticalCenter: parent.verticalCenter
                    }
                    Label {
                        text: readout.differenceText
                        color: readout.theme.warning
                        font.pixelSize: 12
                        font.weight: Font.DemiBold
                        anchors.verticalCenter: parent.verticalCenter
                    }
                }
            }
        }
    }
}
