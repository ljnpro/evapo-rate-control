import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Secondary panel: live feedback timing, connection, parameters and saved data.
// Non-modal so the header Stop All button stays reachable while it is open.
Drawer {
    id: drawer

    property var st: ({})
    property var ports: []
    property bool hasBackend: false
    property bool busy: false
    property bool connected: false
    property bool running: false
    property bool latched: false
    readonly property Theme theme: Theme {}

    // Advanced: standalone compressor cooling. Main owns the rules and the
    // backend call; this tab shows them and returns the draft target.
    property bool coolingActive: false
    property bool coolingStarting: false
    property string coolingBlockReason: ""
    property var coolingTarget: null
    property real compressorWait: 0
    property real compressorRestS: 300
    property var coolerInfo: ({})
    property var currentTemperature: null
    property int tempDecimals: 1
    readonly property alias coolingDraft: coolField.text
    signal coolingStartRequested()
    signal coolingStopRequested()
    // Compressor output from fresh readback only (as on the stage): never from permission.
    readonly property string coolerWork: {
        var info = coolerInfo || {}
        var c = info.channel
        if (info.available !== true || info.fresh !== true || !c || typeof c.output_disabled !== "boolean" || !theme.isNum(c.output))
            return "unknown"
        return c.output_disabled ? "off" : c.output > 0 ? "running" : "armed"
    }
    readonly property string coolingState: coolingActive ? "active"
                                         : compressorWait > 0 ? "rest"
                                         : coolingBlockReason === "Not available during an experiment" ? "experiment"
                                         : coolingBlockReason === "Compressor unavailable" ? "unavailable" : "ready"

    readonly property var baudRates: [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200]
    readonly property var portNames: ["AUTO"].concat(ports.map(function (p) { return p.device }))
    readonly property string activeRunId: st.run && st.run.id ? String(st.run.id) : ""
    readonly property var activeRun: st.run && typeof st.run === "object" ? st.run : null
    readonly property bool stopConfirmed: !!st.safety && st.safety.stop_confirmed === true
    readonly property bool stopUnconfirmed: (latched || st.mode === "serial") && !stopConfirmed
    readonly property string connectBlockReason: !hasBackend ? "Backend unavailable."
                                               : running ? "Stop & Save before changing the connection."
                                               : latched && modeBox.currentIndex !== 1 ? "Clear the stop lock before switching to Preview."
                                               : busy ? "Working…" : ""

    function showSavedRuns() {
        tabs.currentIndex = 2
        open()
    }

    property var eventModel: []
    property var runModel: []
    property var paramModel: []
    property string eventSig: ""
    property string runSig: ""
    property string paramSig: ""
    property string formError: ""
    property string portValue: ""
    readonly property var feedbackTiming: st.feedback_timing && typeof st.feedback_timing === "object" ? st.feedback_timing : ({})
    readonly property real heatingOff: theme.isNum(feedbackTiming.heating_steady_off_s) ? feedbackTiming.heating_steady_off_s : 10
    readonly property real humidifyingOff: theme.isNum(feedbackTiming.humidifying_off_s) ? feedbackTiming.humidifying_off_s : 5
    readonly property real dryingOff: theme.isNum(feedbackTiming.drying_off_s) ? feedbackTiming.drying_off_s : 10
    readonly property int timingRevision: theme.isNum(feedbackTiming.revision) ? feedbackTiming.revision : 0
    readonly property bool timingSupported: hasBackend && typeof backend.updateFeedbackTiming === "function"
    property var timingTx: null
    property var lateTimingTx: null
    readonly property bool timingPending: timingTx !== null
    property string timingMessage: ""
    property bool timingError: false
    readonly property string timingValidation: {
        if (!timingNumber(heaterOffField.text, 5, 60)) return "Heating: enter 5–60 seconds."
        if (!timingNumber(mistOffField.text, 5, 120)) return "Humidifying: enter 5–120 seconds."
        if (!timingNumber(dryOffField.text, 10, 300)) return "Drying: enter 10–300 seconds."
        return ""
    }
    readonly property bool timingDirty: Number(heaterOffField.text) !== heatingOff
                                        || Number(mistOffField.text) !== humidifyingOff
                                        || Number(dryOffField.text) !== dryingOff

    edge: Qt.RightEdge
    modal: false
    dim: false
    interactive: true
    dragMargin: 0
    closePolicy: Popup.CloseOnEscape
    padding: 0

    onStChanged: { refreshModels(); reconcileTiming() }
    // A refreshed port list resets the combo box; keep the operator's choice.
    onPortNamesChanged: Qt.callLater(function () { portBox.editText = drawer.portValue })
    onAboutToShow: {
        loadForm()
        if (hasBackend && !busy)
            backend.refreshPorts()
    }

    function refreshModels() {
        var ev = Array.isArray(st.events) ? st.events : []
        var last = ev.length ? ev[ev.length - 1] || {} : {}
        var sig = ev.length + "|" + last.timestamp + "|" + last.message
        if (sig !== eventSig) {
            eventSig = sig
            eventModel = ev.slice().reverse()
        }

        var runs = Array.isArray(st.runs) ? st.runs : []
        sig = runs.map(function (r) { return r ? r.id + ":" + r.status : "" }).join(",")
        if (sig !== runSig) {
            runSig = sig
            runModel = runs.filter(function (r) { return r && r.id })
        }

        var channels = Array.isArray(st.channels) ? st.channels : []
        sig = JSON.stringify(channels.map(function (c) { return c ? [c.parameters, c.decimals] : null }))
        if (sig !== paramSig) {
            paramSig = sig
            paramModel = buildParams(channels)
        }
    }

    function formatParam(v) {
        if (typeof v === "number")
            return Number.isInteger(v) ? String(v) : String(Math.round(v * 1000) / 1000)
        if (v === null || v === undefined)
            return "—"
        return String(v)
    }

    function buildParams(channels) {
        var order = ["sp", "al", "alp", "sc", "p", "i", "d", "at", "hy", "cool", "dp", "psh", "psl"]
        var keys = []
        var seen = {}
        for (var c = 0; c < 4; ++c) {
            var params = channels[c] && channels[c].parameters ? channels[c].parameters : {}
            for (var k in params)
                seen[k] = true
        }
        order.forEach(function (k) { if (seen[k]) keys.push(k) })
        Object.keys(seen).sort().forEach(function (k) { if (order.indexOf(k) < 0) keys.push(k) })
        if (!keys.length)
            return []
        var cells = [{ text: "Code", head: true }]
        for (c = 1; c <= 4; ++c)
            cells.push({ text: "CH" + c, head: true })
        keys.forEach(function (key) {
            cells.push({ text: key.toUpperCase(), head: false, key: true })
            for (var i = 0; i < 4; ++i) {
                var p = channels[i] && channels[i].parameters ? channels[i].parameters : {}
                cells.push({ text: formatParam(p[key]), head: false })
            }
        })
        cells.push({ text: "DECIMALS", head: false, key: true })
        for (var j = 0; j < 4; ++j)
            cells.push({ text: formatParam(channels[j] ? channels[j].decimals : null), head: false })
        return cells
    }

    function loadForm() {
        formError = ""
        modeBox.currentIndex = st.mode === "serial" ? 1 : 0
        portValue = st.port_selection === "auto" ? "AUTO" : (typeof st.port === "string" && st.port ? st.port : "AUTO")
        portBox.editText = portValue
        var b = baudRates.indexOf(st.baudrate)
        baudBox.currentIndex = b >= 0 ? b : 3
        addressField.text = String(typeof st.address === "number" ? st.address : 1)
        loadTimingForm()
    }

    function timingNumber(text, minimum, maximum) {
        var clean = String(text).trim()
        var n = Number(clean)
        return /^\d+(\.\d+)?$/.test(clean) && isFinite(n) && n >= minimum && n <= maximum
    }

    function loadTimingForm() {
        if (timingPending)
            return
        heaterOffField.text = String(heatingOff)
        mistOffField.text = String(humidifyingOff)
        dryOffField.text = String(dryingOff)
        lateTimingTx = null
        timingMessage = ""
        timingError = false
    }

    function applyTiming() {
        if (!timingSupported || busy || timingPending || timingValidation !== "" || !timingDirty)
            return
        timingTx = { revision: timingRevision, heating: heaterOffField.text, mist: mistOffField.text, dry: dryOffField.text }
        lateTimingTx = null
        timingMessage = "Applying…"
        timingError = false
        timingSettle.restart()
        backend.updateFeedbackTiming(timingTx.heating, timingTx.mist, timingTx.dry)
    }

    function reconcileTiming() {
        var t = timingTx || lateTimingTx
        // Read the new snapshot directly: onStChanged can run before the
        // derived display bindings have received their change notifications.
        var applied = st.feedback_timing || {}
        if (!t || !theme.isNum(applied.revision) || applied.revision <= t.revision)
            return
        var accepted = applied.heating_steady_off_s === Number(t.heating)
                       && applied.humidifying_off_s === Number(t.mist) && applied.drying_off_s === Number(t.dry)
        // Confirm against the applied revision, and keep any newer edits.
        if (accepted) {
            if (heaterOffField.text === t.heating) heaterOffField.text = String(applied.heating_steady_off_s)
            if (mistOffField.text === t.mist) mistOffField.text = String(applied.humidifying_off_s)
            if (dryOffField.text === t.dry) dryOffField.text = String(applied.drying_off_s)
        }
        timingMessage = accepted ? (running ? "Applied. Recording continues." : "Applied.") : "Applied values changed. Your draft is kept."
        timingError = !accepted
        timingTx = null
        lateTimingTx = null
        timingSettle.stop()
    }

    function settleTiming() {
        if (!timingTx)
            return
        lateTimingTx = timingTx
        timingTx = null
        timingMessage = "Change not yet confirmed. Your draft is kept; you can retry."
        timingError = true
    }

    Timer {
        id: timingSettle
        interval: 1500
        onTriggered: drawer.busy ? restart() : drawer.settleTiming()
    }

    function doConnect() {
        var serial = modeBox.currentIndex === 1
        var portPattern = /^COM[1-9][0-9]{0,3}$/
        var port = String(portBox.editText || "").trim().toUpperCase()
        if (!serial)
            port = portPattern.test(String(st.port || "").toUpperCase()) ? String(st.port).toUpperCase() : "COM3"
        else if (port !== "AUTO" && !portPattern.test(port)) {
            formError = "Select Auto or a COM port."
            return
        }
        var address = parseInt(addressField.text, 10)
        if (!(address >= 1 && address <= 247)) {
            formError = "Address must be 1 to 247."
            return
        }
        formError = ""
        backend.connectDevice(serial ? "serial" : "simulation", port, baudRates[baudBox.currentIndex] || 9600, address)
    }

    component DrawerTab: TabButton {
        id: tab
        readonly property Theme theme: Theme {}
        implicitHeight: 40
        font.pixelSize: 13
        font.weight: checked ? Font.DemiBold : Font.Normal
        contentItem: Label {
            text: tab.text
            font: tab.font
            color: tab.checked ? tab.theme.text : tab.theme.textMuted
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
        background: Rectangle {
            color: tab.hovered ? tab.theme.hover : "transparent"
            border.width: tab.visualFocus ? 2 : 0
            border.color: tab.theme.focus
            Rectangle {
                anchors.bottom: parent.bottom
                width: parent.width
                height: 2
                color: tab.checked ? tab.theme.primary : "transparent"
            }
        }
    }

    component FieldLabel: Label {
        color: "#5C636E"
        font.pixelSize: 12
        font.weight: Font.DemiBold
    }

    component FormCombo: ComboBox {
        id: combo
        readonly property Theme theme: Theme {}
        implicitHeight: 36
        font.pixelSize: 13
        background: Rectangle {
            radius: combo.theme.radiusSmall
            color: combo.enabled ? combo.theme.surface : combo.theme.surfaceAlt
            border.width: combo.activeFocus ? 2 : 1
            border.color: combo.activeFocus ? combo.theme.focus : combo.theme.borderStrong
        }
    }

    component TimingField: TextField {
        id: timingField
        property real minimum: 0
        property real maximum: 300
        implicitWidth: 100
        implicitHeight: 36
        leftPadding: 10
        rightPadding: 10
        font.pixelSize: 14
        font.features: ({ "tnum": 1 })
        horizontalAlignment: Text.AlignRight
        selectByMouse: true
        readOnly: !drawer.timingSupported
        inputMethodHints: Qt.ImhFormattedNumbersOnly
        validator: DoubleValidator { bottom: timingField.minimum; top: timingField.maximum; decimals: 1; notation: DoubleValidator.StandardNotation; locale: "en_US" }
        onAccepted: timingApply.forceActiveFocus()
        background: Rectangle {
            radius: drawer.theme.radiusSmall
            color: timingField.readOnly ? drawer.theme.surfaceAlt : drawer.theme.surface
            border.width: timingField.activeFocus ? 2 : 1
            border.color: timingField.activeFocus ? drawer.theme.focus : drawer.theme.borderStrong
        }
    }

    background: Rectangle {
        color: drawer.theme.surface
        Rectangle {
            width: 1
            height: parent.height
            color: drawer.theme.border
        }
    }

    contentItem: ColumnLayout {
        spacing: 0

        RowLayout {
            Layout.fillWidth: true
            Layout.leftMargin: 20
            Layout.rightMargin: 12
            Layout.topMargin: 12
            Layout.bottomMargin: 4

            Label {
                Layout.fillWidth: true
                text: "Settings"
                color: drawer.theme.text
                font.pixelSize: 15
                font.weight: Font.DemiBold
            }
            AppButton {
                text: "Close"
                variant: "ghost"
                compact: true
                Accessible.name: "Close panel"
                onClicked: drawer.close()
            }
        }

        TabBar {
            id: tabs
            Layout.fillWidth: true
            Layout.leftMargin: 12
            Layout.rightMargin: 12
            background: Rectangle {
                color: "transparent"
                Rectangle {
                    anchors.bottom: parent.bottom
                    width: parent.width
                    height: 1
                    color: drawer.theme.border
                }
            }
            DrawerTab { text: "General" }
            DrawerTab { text: "Parameters" }
            DrawerTab { text: "Sessions" }
            DrawerTab { text: "Activity" }
            DrawerTab { text: "Advanced"; Accessible.name: "Advanced: compressor cooling" }
        }

        StackLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            currentIndex: tabs.currentIndex

            // Connection ------------------------------------------------
            ScrollView {
                id: connScroll
                clip: true
                contentWidth: availableWidth
                contentHeight: connColumn.implicitHeight + 40

                ColumnLayout {
                    id: connColumn
                    width: connScroll.availableWidth - 40
                    x: 20
                    y: 20
                    spacing: 14

                    Label {
                        text: "Feedback timing"
                        color: drawer.theme.text
                        font.pixelSize: 15
                        font.weight: Font.DemiBold
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: "Minimum OFF time between corrections. Heating uses this interval near its target. Adjust these while an experiment is running."
                        color: drawer.theme.textMuted
                        font.pixelSize: 12
                    }
                    GridLayout {
                        Layout.fillWidth: true
                        columns: 3
                        columnSpacing: 10
                        rowSpacing: 8
                        FieldLabel { Layout.fillWidth: true; text: "Heating" }
                        FieldLabel { Layout.fillWidth: true; text: "Humidifying" }
                        FieldLabel { Layout.fillWidth: true; text: "Drying" }
                        TimingField {
                            id: heaterOffField
                            objectName: "heatingOffField"
                            Layout.fillWidth: true
                            minimum: 5; maximum: 60
                            Accessible.name: "Heating steady minimum OFF seconds, 5 to 60"
                        }
                        TimingField {
                            id: mistOffField
                            objectName: "humidifyingOffField"
                            Layout.fillWidth: true
                            minimum: 5; maximum: 120
                            Accessible.name: "Humidifying minimum OFF seconds, 5 to 120"
                        }
                        TimingField {
                            id: dryOffField
                            objectName: "dryingOffField"
                            Layout.fillWidth: true
                            minimum: 10; maximum: 300
                            Accessible.name: "Drying minimum OFF seconds, 10 to 300"
                        }
                        Label { text: "5–60 s"; color: drawer.theme.textFaint; font.pixelSize: 11 }
                        Label { text: "5–120 s"; color: drawer.theme.textFaint; font.pixelSize: 11 }
                        Label { text: "10–300 s"; color: drawer.theme.textFaint; font.pixelSize: 11 }
                    }
                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 10
                        AppButton {
                            id: timingApply
                            objectName: "applyFeedbackTiming"
                            text: drawer.timingPending ? "Applying…" : "Apply live"
                            variant: "primary"
                            enabled: drawer.timingSupported && !drawer.busy && !drawer.timingPending && drawer.timingValidation === "" && drawer.timingDirty
                            Accessible.name: "Apply feedback timing immediately"
                            onClicked: drawer.applyTiming()
                        }
                        Label {
                            Layout.fillWidth: true
                            wrapMode: Text.Wrap
                            text: "Applied: " + drawer.heatingOff + " / " + drawer.humidifyingOff + " / " + drawer.dryingOff + " s"
                            color: drawer.theme.textMuted
                            font.pixelSize: 11
                            Accessible.name: "Applied minimum OFF time: heating " + drawer.heatingOff + ", humidifying " + drawer.humidifyingOff + ", drying " + drawer.dryingOff + " seconds"
                        }
                    }
                    Label {
                        Layout.fillWidth: true
                        visible: text !== ""
                        wrapMode: Text.Wrap
                        text: !drawer.timingSupported ? "Live timing is unavailable with this backend."
                              : drawer.timingValidation || drawer.timingMessage
                        color: drawer.timingValidation !== "" || drawer.timingError ? drawer.theme.warning : drawer.theme.success
                        font.pixelSize: 12
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: "Changes use the time already elapsed since the output turned off. Protection and adaptive settling may require a longer wait."
                        color: drawer.theme.textFaint
                        font.pixelSize: 11
                    }
                    Rectangle { Layout.fillWidth: true; Layout.topMargin: 2; Layout.bottomMargin: 2; implicitHeight: 1; color: drawer.theme.border }
                    Label {
                        text: "Connection"
                        color: drawer.theme.text
                        font.pixelSize: 15
                        font.weight: Font.DemiBold
                    }

                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: drawer.connected
                              ? (drawer.st.mode === "serial"
                                 ? "Connected · " + (drawer.st.port || "—") + " · " + (drawer.st.baudrate || "—") + " baud · address " + (drawer.st.address || "—")
                                 : "Preview · No device connected")
                              : "Not connected"
                        color: drawer.theme.text
                        font.pixelSize: 13
                        font.weight: Font.DemiBold
                    }

                    GridLayout {
                        Layout.fillWidth: true
                        columns: 2
                        columnSpacing: 12
                        rowSpacing: 10

                        FieldLabel { text: "Mode" }
                        FormCombo {
                            id: modeBox
                            Layout.fillWidth: true
                            model: ["Preview", "Serial device"]
                            Accessible.name: "Connection mode"
                        }

                        FieldLabel { text: "Port"; visible: modeBox.currentIndex === 1 }
                        RowLayout {
                            visible: modeBox.currentIndex === 1
                            Layout.fillWidth: true
                            spacing: 8
                            FormCombo {
                                id: portBox
                                Layout.fillWidth: true
                                editable: true
                                model: drawer.portNames
                                Accessible.name: "Serial port"
                                onActivated: function (index) { drawer.portValue = textAt(index) }
                                onEditTextChanged: if (activeFocus) drawer.portValue = editText
                            }
                            AppButton {
                                text: "Refresh"
                                enabled: drawer.hasBackend && !drawer.busy
                                Accessible.name: "Refresh serial ports"
                                onClicked: backend.refreshPorts()
                            }
                        }

                        Item { width: 1; height: 1; visible: modeBox.currentIndex === 1 && portHint.text !== "" }
                        Label {
                            id: portHint
                            visible: modeBox.currentIndex === 1 && text !== ""
                            Layout.fillWidth: true
                            elide: Text.ElideRight
                            color: drawer.theme.textFaint
                            font.pixelSize: 12
                            text: {
                                var dev = String(portBox.editText || "").toUpperCase()
                                if (dev === "AUTO") return "Detect KCM controller on any USB port."
                                for (var i = 0; i < drawer.ports.length; ++i) {
                                    if (drawer.ports[i].device.toUpperCase() === dev)
                                        return drawer.ports[i].description
                                }
                                return drawer.ports.length ? "" : "No ports found. Type a port such as COM3."
                            }
                        }

                        FieldLabel { text: "Baud rate"; visible: modeBox.currentIndex === 1 }
                        FormCombo {
                            id: baudBox
                            visible: modeBox.currentIndex === 1
                            Layout.fillWidth: true
                            model: drawer.baudRates
                            Accessible.name: "Baud rate"
                        }

                        FieldLabel { text: "Address"; visible: modeBox.currentIndex === 1 }
                        TextField {
                            id: addressField
                            visible: modeBox.currentIndex === 1
                            Layout.fillWidth: true
                            implicitHeight: 36
                            leftPadding: 10
                            font.pixelSize: 13
                            selectByMouse: true
                            validator: IntValidator { bottom: 1; top: 247 }
                            inputMethodHints: Qt.ImhDigitsOnly
                            Accessible.name: "Device address, 1 to 247"
                            background: Rectangle {
                                radius: drawer.theme.radiusSmall
                                color: drawer.theme.surface
                                border.width: addressField.activeFocus ? 2 : 1
                                border.color: addressField.activeFocus ? drawer.theme.focus : drawer.theme.borderStrong
                            }
                        }
                    }

                    Label {
                        Layout.fillWidth: true
                        visible: text !== ""
                        wrapMode: Text.Wrap
                        text: drawer.formError || drawer.connectBlockReason
                        color: drawer.formError ? drawer.theme.danger : drawer.theme.warning
                        font.pixelSize: 12
                    }

                    RowLayout {
                        spacing: 8
                        AppButton {
                            text: drawer.latched && modeBox.currentIndex === 1 ? "Retry stop" : "Connect"
                            variant: "primary"
                            enabled: drawer.connectBlockReason === ""
                            onClicked: drawer.doConnect()
                        }
                        AppButton {
                            text: "Disconnect"
                            enabled: drawer.hasBackend && drawer.connected && !drawer.busy && !drawer.running && !drawer.stopUnconfirmed
                            onClicked: backend.disconnectDevice()
                        }
                    }

                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: "Disconnecting does not stop device outputs."
                        color: drawer.theme.textFaint
                        font.pixelSize: 12
                    }
                }
            }

            // Parameters ------------------------------------------------
            ScrollView {
                id: paramScroll
                clip: true
                contentWidth: availableWidth
                contentHeight: paramColumn.implicitHeight + 32

                ColumnLayout {
                    id: paramColumn
                    width: paramScroll.availableWidth - 40
                    x: 20
                    y: 16
                    spacing: 10

                    Label {
                        text: drawer.paramModel.length ? "Read from the controller · Read-only" : "No parameters read yet."
                        color: drawer.theme.textMuted
                        font.pixelSize: 12
                    }

                    GridLayout {
                        Layout.fillWidth: true
                        columns: 5
                        columnSpacing: 0
                        rowSpacing: 0

                        Repeater {
                            model: drawer.paramModel
                            Rectangle {
                                id: cell
                                required property var modelData
                                required property int index
                                Layout.fillWidth: true
                                Layout.preferredWidth: 1
                                implicitHeight: 30
                                color: modelData.head ? drawer.theme.neutralSoft
                                     : Math.floor(index / 5) % 2 === 0 ? drawer.theme.surfaceAlt : drawer.theme.surface
                                Label {
                                    anchors.fill: parent
                                    anchors.leftMargin: 8
                                    anchors.rightMargin: 8
                                    verticalAlignment: Text.AlignVCenter
                                    horizontalAlignment: cell.modelData.key || (cell.modelData.head && cell.index === 0)
                                                         ? Text.AlignLeft : Text.AlignRight
                                    text: cell.modelData.text
                                    elide: Text.ElideRight
                                    color: cell.modelData.head || cell.modelData.key ? drawer.theme.textMuted : drawer.theme.text
                                    font.pixelSize: 12
                                    font.weight: cell.modelData.head ? Font.DemiBold : Font.Normal
                                    font.family: cell.modelData.head ? drawer.theme.fontFamily : drawer.theme.monoFamily
                                }
                            }
                        }
                    }
                }
            }

            // Sessions --------------------------------------------------
            ColumnLayout {
                spacing: 8

                RowLayout {
                    Layout.fillWidth: true
                    Layout.leftMargin: 20
                    Layout.rightMargin: 20
                    Layout.topMargin: 16

                    Label {
                        Layout.fillWidth: true
                        text: drawer.runModel.length + (drawer.runModel.length === 1 ? " saved run" : " saved runs")
                        color: drawer.theme.textMuted
                        font.pixelSize: 12
                    }
                    AppButton {
                        text: "Open Data Folder"
                        compact: true
                        enabled: drawer.hasBackend
                        onClicked: backend.openDataFolder()
                    }
                }

                ListView {
                    id: runList
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    clip: true
                    model: drawer.runModel
                    ScrollBar.vertical: ScrollBar {}

                    delegate: Rectangle {
                        id: runRow
                        required property var modelData
                        readonly property bool live: modelData.id === drawer.activeRunId && drawer.activeRun !== null
                        readonly property var info: live ? drawer.activeRun : modelData
                        readonly property bool bad: /unconfirmed|failed|interrupted/.test(String(info.status || ""))
                        width: runList.width
                        implicitHeight: 64
                        color: "transparent"

                        Rectangle {
                            anchors.bottom: parent.bottom
                            anchors.left: parent.left
                            anchors.right: parent.right
                            anchors.leftMargin: 20
                            anchors.rightMargin: 20
                            height: 1
                            color: drawer.theme.border
                        }

                        RowLayout {
                            anchors.fill: parent
                            anchors.leftMargin: 20
                            anchors.rightMargin: 20
                            spacing: 8

                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 2
                                Label {
                                    text: drawer.theme.isoDateTime(runRow.info.started_at)
                                    color: drawer.theme.text
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                }
                                Label {
                                    Layout.fillWidth: true
                                    elide: Text.ElideRight
                                    text: (drawer.theme.isNum(runRow.info.samples) ? runRow.info.samples : 0) + " samples · "
                                          + String(runRow.info.status || "unknown").replace(/_/g, " ")
                                          + (runRow.info.operation === "cooling" ? " · compressor cooling" : "")
                                          + (runRow.info.mode === "simulation" ? " · preview" : "")
                                          + (runRow.info.storage_using_backup ? " · backup" : "")
                                    color: runRow.bad ? drawer.theme.danger : drawer.theme.textMuted
                                    font.pixelSize: 12
                                }
                                Label {
                                    text: runRow.modelData.id
                                    color: drawer.theme.textFaint
                                    font.family: drawer.theme.monoFamily
                                    font.pixelSize: 11
                                }
                            }
                            AppButton {
                                text: "Plot"
                                compact: true
                                variant: "outline"
                                Accessible.name: "Plot run " + runRow.modelData.id
                                enabled: typeof archivePlots !== "undefined"
                                onClicked: {
                                    drawer.close()
                                    archivePlots.plotRun(runRow.modelData.id)
                                }
                            }
                            AppButton {
                                text: "CSV"
                                variant: "outline"
                                compact: true
                                enabled: drawer.hasBackend && !drawer.busy
                                Accessible.name: "Export run " + runRow.modelData.id + " as CSV"
                                onClicked: backend.exportCsv(runRow.modelData.id)
                            }
                            AppButton {
                                text: "JSON"
                                variant: "ghost"
                                compact: true
                                enabled: drawer.hasBackend && !drawer.busy
                                Accessible.name: "Export run " + runRow.modelData.id + " as JSON"
                                onClicked: backend.exportJson(runRow.modelData.id)
                            }
                        }
                    }

                    Label {
                        anchors.centerIn: parent
                        visible: runList.count === 0
                        text: "No saved runs yet."
                        color: drawer.theme.textFaint
                        font.pixelSize: 13
                    }
                }
            }

            // Activity --------------------------------------------------
            ListView {
                id: eventList
                clip: true
                topMargin: 12
                bottomMargin: 12
                model: drawer.eventModel
                ScrollBar.vertical: ScrollBar {}

                delegate: Item {
                    id: eventRow
                    required property var modelData
                    readonly property string level: String(modelData.level || "info")
                    width: eventList.width
                    implicitHeight: eventLine.implicitHeight + 10

                    RowLayout {
                        id: eventLine
                        x: 20
                        y: 5
                        width: parent.width - 40
                        spacing: 10

                        Label {
                            Layout.alignment: Qt.AlignTop
                            text: drawer.theme.isoClock(eventRow.modelData.timestamp)
                            color: drawer.theme.textFaint
                            font.family: drawer.theme.monoFamily
                            font.pixelSize: 11
                            topPadding: 1
                        }
                        Rectangle {
                            Layout.alignment: Qt.AlignTop
                            Layout.topMargin: 6
                            implicitWidth: 6
                            implicitHeight: 6
                            radius: 3
                            color: eventRow.level === "error" ? drawer.theme.danger
                                 : eventRow.level === "warning" ? drawer.theme.warning : drawer.theme.borderStrong
                        }
                        Label {
                            Layout.fillWidth: true
                            wrapMode: Text.Wrap
                            text: String(eventRow.modelData.message || "")
                            color: eventRow.level === "error" ? drawer.theme.danger : drawer.theme.text
                            font.pixelSize: 12
                        }
                    }
                }

                Label {
                    anchors.centerIn: parent
                    visible: eventList.count === 0
                    text: "No activity yet."
                    color: drawer.theme.textFaint
                    font.pixelSize: 13
                }
            }

            // Advanced: standalone compressor cooling -------------------
            ScrollView {
                id: advScroll
                clip: true
                contentWidth: availableWidth
                contentHeight: advColumn.implicitHeight + 40

                // A click on the panel background ends editing; nothing is sent.
                MouseArea {
                    width: advScroll.availableWidth
                    height: Math.max(advScroll.height, advColumn.implicitHeight + 40)
                    onPressed: advFocusSink.forceActiveFocus()
                }
                Item { id: advFocusSink }

                ColumnLayout {
                    id: advColumn
                    width: advScroll.availableWidth - 40
                    x: 20
                    y: 20
                    spacing: 12

                    Label {
                        text: "Compressor cooling"
                        color: drawer.theme.text
                        font.pixelSize: 15
                        font.weight: Font.DemiBold
                    }
                    Label {
                        Layout.fillWidth: true
                        wrapMode: Text.Wrap
                        text: "A separate, one-time cooldown. Experiments never run the compressor; they cool passively."
                        color: drawer.theme.textMuted
                        font.pixelSize: 12
                    }

                    // Status: operation, readback and restart protection.
                    Rectangle {
                        id: coolStatus
                        Layout.fillWidth: true
                        Layout.topMargin: 4
                        implicitHeight: statusRow.implicitHeight + 22
                        radius: drawer.theme.radius
                        readonly property color accent: drawer.theme.channelColors[0]
                        color: drawer.coolingState === "active" ? Qt.rgba(accent.r, accent.g, accent.b, 0.09)
                             : drawer.coolingState === "rest" ? drawer.theme.warningSoft : drawer.theme.surfaceAlt
                        readonly property string title: drawer.coolingState === "active"
                            ? "Cooling" + (drawer.theme.isNum(drawer.coolingTarget) ? " to " + drawer.theme.fixed(drawer.coolingTarget, drawer.tempDecimals) + " °C" : "")
                            : drawer.coolingState === "rest" ? "Restart protection"
                            : drawer.coolingState === "experiment" ? "Unavailable during an experiment"
                            : drawer.coolingState === "unavailable" ? "Compressor unavailable" : "Ready"
                        readonly property string detail: drawer.coolingState === "active"
                            ? (drawer.coolerWork === "running" ? "Compressor running" : drawer.coolerWork === "armed" ? "Compressor enabled · output 0"
                               : drawer.coolerWork === "off" ? "Compressor off" : "Compressor readback unavailable") + " · stops at the target"
                            : drawer.coolingState === "rest" ? "Off for " + Math.round(drawer.compressorRestS / 60) + " minutes after each stop"
                            : drawer.theme.isNum(drawer.currentTemperature)
                              ? "Now " + drawer.theme.fixed(drawer.currentTemperature, drawer.tempDecimals) + " °C" : "Temperature unavailable"
                        Accessible.role: Accessible.StaticText
                        Accessible.name: title + ". " + detail + (drawer.coolingState === "rest" ? ". " + drawer.theme.mmss(drawer.compressorWait) + " left" : "")

                        RowLayout {
                            id: statusRow
                            x: 14
                            width: parent.width - 28
                            anchors.verticalCenter: parent.verticalCenter
                            spacing: 10
                            Rectangle {
                                Layout.alignment: Qt.AlignTop
                                Layout.topMargin: 5
                                implicitWidth: 8
                                implicitHeight: 8
                                radius: 4
                                // Solid only when the readback reports output; a ring when merely enabled.
                                color: drawer.coolingState === "active" && drawer.coolerWork === "running" ? coolStatus.accent
                                     : drawer.coolingState === "rest" ? drawer.theme.warning : "transparent"
                                border.width: color === "transparent" ? 1.5 : 0
                                border.color: drawer.coolingState === "active" ? coolStatus.accent : drawer.theme.borderStrong
                            }
                            ColumnLayout {
                                Layout.fillWidth: true
                                spacing: 2
                                Label {
                                    Layout.fillWidth: true
                                    elide: Text.ElideRight
                                    text: coolStatus.title
                                    color: drawer.coolingState === "active" ? coolStatus.accent
                                         : drawer.coolingState === "rest" ? drawer.theme.warning : drawer.theme.text
                                    font.pixelSize: 13
                                    font.weight: Font.DemiBold
                                }
                                Label {
                                    Layout.fillWidth: true
                                    elide: Text.ElideRight
                                    text: coolStatus.detail
                                    color: drawer.theme.textMuted
                                    font.pixelSize: 12
                                }
                            }
                            Label {
                                visible: drawer.coolingState === "rest"
                                text: drawer.theme.mmss(drawer.compressorWait)
                                color: drawer.theme.warning
                                font.pixelSize: 20
                                font.weight: Font.DemiBold
                                font.features: ({ "tnum": 1 })
                            }
                        }
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        spacing: 10
                        FieldLabel { text: "Target" }
                        Item { Layout.fillWidth: true }
                        TextField {
                            id: coolField
                            implicitWidth: 120
                            implicitHeight: 36
                            leftPadding: 10
                            rightPadding: 10
                            horizontalAlignment: Text.AlignRight
                            font.pixelSize: 15
                            font.features: ({ "tnum": 1 })
                            selectByMouse: true
                            readOnly: drawer.coolingActive || !drawer.hasBackend
                            placeholderText: "°C"
                            inputMethodHints: Qt.ImhFormattedNumbersOnly
                            validator: RegularExpressionValidator { regularExpression: /^-?\d{0,3}([.,]\d{0,3})?$/ }
                            Accessible.name: "Cooling target, degrees Celsius"
                            // Enter only ends editing; starting is always an explicit click.
                            onAccepted: advFocusSink.forceActiveFocus()
                            background: Rectangle {
                                radius: drawer.theme.radiusSmall
                                color: coolField.readOnly ? drawer.theme.surfaceAlt : drawer.theme.surface
                                border.width: coolField.activeFocus ? 2 : 1
                                border.color: coolField.activeFocus ? drawer.theme.focus : drawer.theme.borderStrong
                            }
                        }
                        Label {
                            text: "°C"
                            color: drawer.theme.textMuted
                            font.pixelSize: 13
                        }
                    }

                    Label {
                        Layout.fillWidth: true
                        visible: text !== ""
                        wrapMode: Text.Wrap
                        // The countdown already shows the rest; repeat no other text.
                        text: drawer.coolingActive || drawer.coolingState === "rest" || drawer.coolingState === "experiment"
                              || drawer.coolingState === "unavailable" ? "" : drawer.coolingBlockReason
                        color: drawer.theme.warning
                        font.pixelSize: 12
                    }

                    RowLayout {
                        spacing: 8
                        AppButton {
                            text: drawer.coolingStarting ? "Starting…" : "Start cooling"
                            glyph: "play"
                            variant: "primary"
                            enabled: !drawer.coolingActive && drawer.coolingBlockReason === ""
                            Accessible.name: "Start compressor cooling to the target"
                            Accessible.description: drawer.coolingBlockReason
                            onClicked: {
                                advFocusSink.forceActiveFocus()
                                drawer.coolingStartRequested()
                            }
                        }
                        AppButton {
                            text: "Stop cooling"
                            glyph: "stop"
                            variant: "secondary"
                            enabled: drawer.hasBackend && drawer.coolingActive
                            Accessible.name: "Stop compressor cooling and save its recording"
                            onClicked: drawer.coolingStopRequested()
                        }
                    }

                    Label {
                        Layout.fillWidth: true
                        Layout.topMargin: 4
                        wrapMode: Text.Wrap
                        text: "Runs once and stops itself at the target; other outputs stay off and its recording is saved. "
                              + "After any stop the compressor rests " + Math.round(drawer.compressorRestS / 60) + " minutes before it can start again."
                        color: drawer.theme.textFaint
                        font.pixelSize: 11
                    }
                }
            }
        }
    }
}
