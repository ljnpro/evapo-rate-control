import QtQuick
import QtQuick.Window
import QtQuick.Controls.Basic
import QtQuick.Layouts
import QtQuick.Shapes
import "ControlWarnings.js" as ControlWarnings

// One continuous canvas: averages and targets on the left, the apparatus as
// the centrepiece (and navigation), history along the bottom. No cards; the
// three parts share one surface, one type scale and a linked cursor.
ApplicationWindow {
    id: root

    width: 1280
    height: 900
    minimumWidth: 960
    minimumHeight: 640
    visible: true
    title: "Evapo-Rate · R51.2"
    color: theme.canvas
    font.family: theme.fontFamily
    font.pixelSize: 13

    readonly property Theme theme: Theme {}
    readonly property bool wide: width >= 1180
    readonly property bool fullscreen: visibility === Window.FullScreen
    // The visualization pauses when nobody can see it; control never does.
    readonly property bool windowHidden: visibility === Window.Minimized || visibility === Window.Hidden
    property int restoreVisibility: Window.Windowed
    // Type and spacing scale: 1280x900 is ~0.87, full HD ~1.15, QHD caps at 1.3.
    readonly property real k: Math.max(0.86, Math.min(1.3, Math.min(width / 1480, height / 940)))
    readonly property int gutter: Math.round(30 * k)

    // Backend bridge --------------------------------------------------------
    readonly property bool hasBackend: typeof backend !== "undefined" && backend !== null
    readonly property string stateText: hasBackend && backend.stateJson !== undefined ? String(backend.stateJson) : ""
    readonly property string portsText: hasBackend && backend.portsJson !== undefined ? String(backend.portsJson) : ""
    readonly property bool busy: hasBackend && backend.busy === true

    // The native host may set this after a safe shutdown to let the window close.
    property bool closeAllowed: false

    property var st: ({})
    property bool stateValid: false
    property bool stateUnreadable: false
    property real nowMs: Date.now()
    property var chartSamples: []
    property string sampleSignature: ""
    property string noticeText: ""
    property bool noticeIsError: false
    property bool noticeIsWarning: false
    property string dismissedTransitionId: ""
    // Display-only PV smoothing for both charts; data is never altered.
    property bool chartSmoothing: true
    // Per-channel readings are detail: off by default, averages only.
    property bool showChannels: false

    // Operator draft and target transactions --------------------------------
    // The run's setpoints are the applied values. Field text is a local draft:
    // `dirty` survives polling and is cleared only by a confirmed transaction.
    property string selectedMode: "single"
    // Feedback for the next run: "software" (pair averages) or "classic"
    // (each output's own sensor). Same control either way; never written on pick.
    property string selectedEngine: "software"
    // In-flight Start/Apply snapshot:
    // { kind, runId, revision, pendingKey, temp, hum, tempValue, humValue, mode, engine }.
    property var tx: null
    // Released without confirmation (busy ended); may still be confirmed late.
    property var lateTx: null
    readonly property bool txPending: tx !== null

    readonly property bool connected: st.connected === true
    readonly property bool serialMode: st.mode === "serial"
    readonly property bool recording: st.recording === true
    readonly property bool controlRunning: st.control_running === true
    readonly property bool running: recording || controlRunning
    // Standalone compressor cooling (Advanced) is a separate, idle-only operation,
    // never an experiment: no target sync, Apply or Hold treatment while it runs.
    readonly property string liveOperation: interlock && typeof interlock.operation === "string" && interlock.operation !== ""
                                            ? interlock.operation
                                            : recording && currentRun && typeof currentRun.operation === "string" ? currentRun.operation : ""
    readonly property bool coolingActive: running && liveOperation === "cooling"
    readonly property var compressor: st.compressor && typeof st.compressor === "object" ? st.compressor : ({})
    readonly property real compressorWait: theme.isNum(compressor.remaining_s) ? Math.max(0, compressor.remaining_s) : 0
    property bool coolingStarting: false
    onCoolingActiveChanged: coolingStarting = false
    readonly property var coolingCheck: checkTarget(drawer.coolingDraft, 0, 1, -199.9, 999.9, tempDecimals)
    readonly property string coolingBlockReason: {
        if (!hasBackend) return "Backend unavailable"
        if (!stateValid) return "Waiting for state"
        if (coolingActive) return ""
        if (latched) return "Clear the stop lock first"
        if (!connected) return "Not connected"
        if (running || txPending) return "Not available during an experiment"
        if (busy || coolingStarting) return "Working…"
        if (compressorWait > 0) return "Restart protection · " + theme.mmss(compressorWait)
        if (compressor.available === false) return "Compressor unavailable"
        if (!tempSensorsReady) return "Temperature sensors unavailable"
        if (!coolingCheck.ok) return coolingCheck.error
        if (coolingCheck.value === null) return "Enter a cooling target"
        if (theme.isNum(tempMean) && coolingCheck.value >= tempMean) return "Target must be below the current temperature"
        return ""
    }
    readonly property var safety: st.safety && typeof st.safety === "object" ? st.safety : ({})
    readonly property bool latched: safety.emergency_latched === true
    readonly property var stopResults: Array.isArray(safety.stop_results) ? safety.stop_results : []
    readonly property var channels: Array.isArray(st.channels) ? st.channels : []
    readonly property var interlock: st.interlock && typeof st.interlock === "object" ? st.interlock : ({})
    readonly property var currentRun: st.run && typeof st.run === "object" ? st.run : null
    readonly property var targetTransition: st.target_transition && typeof st.target_transition === "object"
                                            ? st.target_transition : ({})
    readonly property bool transitionActive: validTransition(targetTransition)
    readonly property string transitionId: transitionActive ? targetTransition.id : ""
    readonly property string transitionTitle: transitionActive
                                             ? (targetTransition.phase === "pre_dry" ? "Drying before cooling" : "Cooling to target") : ""
    readonly property string transitionDetail: transitionActive ? transitionDescription(targetTransition) : ""
    readonly property var transitionEffectiveTargets: targetTransition.effective_targets
                                                       && typeof targetTransition.effective_targets === "object"
                                                       ? targetTransition.effective_targets : ({})
    readonly property bool transitionHintVisible: transitionActive && running && connected && !latched
                                                 && backendError === "" && tempSensorsReady && humSensorsReady
                                                 && targetTransition.hint_visible === true
                                                 && dismissedTransitionId !== transitionId
    readonly property var committedSetpoints: transitionSetpoints(targetTransition, logicalRunSetpoints(currentRun))
    readonly property var runs: Array.isArray(st.runs) ? st.runs : []
    readonly property string backendError: typeof st.error === "string" ? st.error : ""
    readonly property string storageWarning: typeof st.storage_warning === "string" ? st.storage_warning : ""
    readonly property bool storageUsingBackup: st.storage_using_backup === true
    readonly property string storageLocation: typeof st.storage_location === "string" ? st.storage_location : ""
    // Storage state of the current run, as the backend reports it.
    readonly property int storageLost: Number(st.storage_lost_samples) || 0
    readonly property int storageBuffered: Number(st.storage_buffered_samples) || 0
    readonly property bool storagePending: storageWarning !== "" || storageBuffered > 0
    readonly property string storageWarningSummary: {
        if (storageWarning === "" && storageUsingBackup && storageBuffered === 0 && storageLost === 0)
            return recording ? "Saving to backup" : "Saved to backup"
        if (storageLost > 0) return "Recording warning · " + storageLost + " samples may be missing"
        if (storageBuffered > 0) return "Recording delayed · " + storageBuffered + " samples buffered"
        return "Recording details pending save" + (recording ? " · Control continues" : "")
    }
    // Recoverable warnings, shown only while the backend reports them and never
    // acted on. control_warning is authoritative for the profile/restoration/
    // unused-sensor group; pair warnings follow while their pair is controlled.
    readonly property var controlWarnings: {
        var list = []
        // The same text twice is one warning, except that each pair owns its own.
        function add(text, prefix) {
            var s = typeof text === "string" ? text.trim() : ""
            if (s === "")
                return
            for (var i = 0; i < list.length; ++i) {
                var same = list[i].text.indexOf(s) >= 0 || s.indexOf(list[i].text) >= 0
                if (same && (list[i].prefix === "" || list[i].prefix === prefix))
                    return
            }
            list.push(ControlWarnings.present(s, prefix))
        }
        if (typeof st.control_warning === "string" && st.control_warning.trim() !== "")
            add(st.control_warning, "")
        else
            [st.profile_warning, st.profile_restore_warning, st.unused_sensor_warning].forEach(function (w) { add(w, "") })
        if (running) {
            var pairs = [["temperature", "Temperature"], ["humidity", "Humidity"]]
            for (var p = 0; p < pairs.length; ++p) {
                var pair = interlock[pairs[p][0]]
                if (pair && theme.isNum(pair.target) && pair.control)
                    add(pair.control.warning, pairs[p][1])
            }
        }
        // Actionable warnings remain ahead of model-observation notices.
        return list.filter(function (w) { return !w.advisory }).concat(
                    list.filter(function (w) { return w.advisory }))
    }
    readonly property var ports: parsePorts(portsText)
    readonly property string exportRunId: currentRun && currentRun.id ? String(currentRun.id)
                                        : runs.length > 0 && runs[0] && runs[0].id ? String(runs[0].id) : ""

    readonly property var info1: channelInfo(0)
    readonly property var info2: channelInfo(1)
    readonly property var info3: channelInfo(2)
    readonly property var info4: channelInfo(3)
    // Control needs both readings of each pair that has a target. A sensor of a
    // blank pair only warns (the backend reports it); it never blocks the other.
    readonly property bool tempSensorsReady: info1.available && info2.available
    readonly property bool humSensorsReady: info3.available && info4.available

    readonly property int tempDecimals: decimalsFor(0, 1)
    readonly property int humDecimals: decimalsFor(2, 3)
    readonly property var tempCheck: checkTarget(tempField.text, 0, 1, -199.9, 999.9, tempDecimals)
    readonly property var humCheck: checkTarget(humField.text, 2, 3, 0, 100, humDecimals)

    readonly property string runMode: currentRun && (currentRun.control_mode === "single" || currentRun.control_mode === "hold")
                                      ? currentRun.control_mode : ""
    // A run without an explicit engine predates the choice: legacy, never Classic.
    readonly property string runEngine: !currentRun ? ""
                                        : currentRun.control_engine === "classic" || currentRun.control_engine === "software"
                                          ? currentRun.control_engine : "legacy"
    readonly property bool startPending: tx !== null && tx.kind === "start"
    // The recording run's acknowledged choice; otherwise the pending Start; otherwise the draft.
    // A standalone cooling run is not an experiment: the selectors keep the draft.
    readonly property bool experimentRecording: recording && !coolingActive
    readonly property string displayMode: experimentRecording && runMode !== "" ? runMode : startPending ? tx.mode : selectedMode
    readonly property string displayEngine: experimentRecording && runEngine !== "" ? runEngine : startPending ? tx.engine : selectedEngine
    // Both choices change only before Start or after Stop.
    readonly property bool selectorsLocked: running || txPending || busy || !hasBackend
    readonly property int runRevision: currentRun && theme.isNum(currentRun.target_revision) ? currentRun.target_revision : 0
    readonly property var committedTemp: committedValue(0)
    readonly property var committedHum: committedValue(2)
    readonly property bool tempDiffers: experimentRecording && tempCheck.ok && !sameTarget(tempCheck.value, committedTemp)
    readonly property bool humDiffers: experimentRecording && humCheck.ok && !sameTarget(humCheck.value, committedHum)
    readonly property bool completed: experimentRecording && interlock.completed === true

    // Gated group means (null unless both readings are fresh and valid).
    readonly property var tempMean: tempReadout.meanAvailable ? interlock.temperature.mean_pv : null
    readonly property var humMean: humReadout.meanAvailable ? interlock.humidity.mean_pv : null
    // Measured trends from recorded mean samples (null when not enough data).
    readonly property var tempTrend: meanTrend(chartSamples, "pv1", "pv2", nowMs)
    readonly property var humTrend: meanTrend(chartSamples, "pv3", "pv4", nowMs)
    // Linked cursor across both lanes; the readouts follow it.
    readonly property real scrubTime: tempChart.hoverTime === tempChart.hoverTime ? tempChart.hoverTime : humChart.hoverTime

    readonly property string startBlockReason: {
        if (!hasBackend) return "Backend unavailable"
        if (!stateValid) return "Waiting for state"
        if (running) return ""
        if (txPending) return "Starting…"
        if (latched) return "Clear stop lock to start"
        if (!connected) return "Not connected"
        if (busy) return "Working…"
        if (!tempCheck.ok || !humCheck.ok) return "Check target values"
        if (tempCheck.value === null && humCheck.value === null) return "Enter a target"
        if (tempCheck.value !== null && !tempSensorsReady) return "Temperature sensors unavailable"
        if (humCheck.value !== null && !humSensorsReady) return "Humidity sensors unavailable"
        return ""
    }
    readonly property bool canStart: !running && startBlockReason === ""

    // Live edits while recording; both blank is a valid monitor-only draft.
    readonly property string applyBlockReason: {
        if (!recording) return ""
        if (txPending) return "Applying…"
        if (latched) return "Clear stop lock"
        if (!connected) return "Not connected"
        if (busy) return "Working…"
        if (!tempCheck.ok || !humCheck.ok) return "Check target values"
        // Adding or changing a pair needs its readings; removing never does.
        if (tempDiffers && tempCheck.value !== null && !tempSensorsReady) return "Temperature sensors unavailable"
        if (humDiffers && humCheck.value !== null && !humSensorsReady) return "Humidity sensors unavailable"
        return ""
    }
    readonly property bool canApply: experimentRecording && applyBlockReason === "" && (tempDiffers || humDiffers)
    readonly property string actionReason: txPending || coolingActive ? "" : recording ? applyBlockReason : startBlockReason

    readonly property real runSeconds: {
        if (!currentRun)
            return 0
        var start = Date.parse(currentRun.started_at)
        var end = recording ? nowMs : Date.parse(currentRun.ended_at)
        return isFinite(start) && isFinite(end) ? (end - start) / 1000 : 0
    }

    // State handling ----------------------------------------------------------
    onStateTextChanged: parseState()
    // busy ends before the result state arrives; give the state a moment to
    // confirm before releasing the transaction lock.
    onBusyChanged: {
        if (!busy && tx)
            settleTimer.restart()
        if (!busy)
            coolingStarting = false
    }
    Component.onCompleted: parseState()

    function parseState() {
        if (!hasBackend) {
            stateValid = false
            return
        }
        var parsed
        try {
            parsed = JSON.parse(stateText || "{}")
        } catch (e) {
            stateUnreadable = true
            return
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
            stateUnreadable = true
            return
        }
        stateUnreadable = false
        st = parsed
        stateValid = Object.keys(parsed).length > 0
        updateSamples(parsed.samples)
        reconcile()
        syncTargets()
    }

    // Charts repaint only when the sample window actually changes.
    function updateSamples(list) {
        var s = Array.isArray(list) ? list : []
        if (s.length > 1800)
            s = s.slice(s.length - 1800)
        var sig = s.length ? s.length + "|" + (s[0] || {}).timestamp + "|" + (s[s.length - 1] || {}).timestamp : "0"
        if (sig !== sampleSignature) {
            sampleSignature = sig
            chartSamples = s
        }
    }

    // Least-squares slope of the pair mean over the last 60 s of recorded rows,
    // per minute. Needs >= 8 rows with both readings valid spanning >= 20 s,
    // and the newest row at most 15 s old; otherwise there is no trend.
    function meanTrend(samples, keyA, keyB, now) {
        var n = samples.length
        if (n < 8)
            return null
        var lastT = Date.parse((samples[n - 1] || {}).timestamp)
        if (!isFinite(lastT) || now - lastT > 15000)
            return null
        var sx = 0, sy = 0, sxx = 0, sxy = 0, c = 0, first = lastT
        for (var i = n - 1; i >= 0; --i) {
            var r = samples[i] || {}
            var ts = Date.parse(r.timestamp)
            if (!isFinite(ts))
                continue
            if (lastT - ts > 60000)
                break
            if (r.valid === false || !theme.isNum(r[keyA]) || !theme.isNum(r[keyB]))
                continue
            var x = (ts - lastT) / 60000, y = (r[keyA] + r[keyB]) / 2
            sx += x; sy += y; sxx += x * x; sxy += x * y
            c++
            first = ts
        }
        var d = c * sxx - sx * sx
        if (c < 8 || lastT - first < 20000 || !(d > 0))
            return null
        return { perMin: (c * sxy - sx * sy) / d, seconds: (lastT - first) / 1000 }
    }

    function scrubOf(chart) {
        if (scrubTime !== scrubTime)
            return null
        var i = chart.indexAtTime(scrubTime)
        return i < 0 ? null : { time: chart.series.t[i], mean: chart.series.m[i], target: chart.series.tg[i] }
    }

    function parsePorts(text) {
        var list
        try {
            list = JSON.parse(text || "[]")
        } catch (e) {
            return []
        }
        if (list && !Array.isArray(list) && Array.isArray(list.ports))
            list = list.ports
        if (!Array.isArray(list))
            return []
        var out = []
        for (var i = 0; i < list.length; ++i) {
            var p = list[i]
            var device = typeof p === "string" ? p : p ? String(p.device || p.port || p.name || "") : ""
            if (device)
                out.push({ device: device, description: p && p.description ? String(p.description) : "" })
        }
        return out
    }

    // Per-channel readback, plus a short note for the Cooling subsystem detail:
    // experiments never use the compressor; only Advanced cooling does.
    function channelInfo(i) {
        var info = channelReadback(i)
        if (i === 0)
            info.note = coolingActive ? "Standalone compressor cooling (Advanced)"
                                      : "Not used in experiments · compressor cooling is in Advanced"
        return info
    }

    function channelReadback(i) {
        var c = channels[i] || null
        if (!stateValid || !c)
            return { channel: c, available: false, fresh: false, reason: hasBackend ? "No data" : "Unavailable" }
        if (!connected)
            return { channel: c, available: false, fresh: false, reason: "Offline" }
        if (c.updated_at !== undefined && c.updated_at !== null) {
            var at = Date.parse(c.updated_at)
            if (!isFinite(at) || nowMs - at > 10000)
                return { channel: c, available: false, fresh: false, reason: "Stale" }
        }
        if (c.sensor_error)
            return { channel: c, available: false, fresh: true, reason: "Sensor " + c.sensor_error }
        if (!theme.isNum(c.pv))
            return { channel: c, available: false, fresh: true, reason: "No reading" }
        return { channel: c, available: true, fresh: true, reason: "", outputBlock: outputBlockOf(i) }
    }

    // Backend classification of the pair's enabled channel reporting 0 output:
    // "device_ceiling" (the controller's own SP/HY holds it) or "not_responding".
    // Readback only, not contact feedback; "" when unclassified.
    function outputBlockOf(i) {
        var pair = i < 2 ? interlock.temperature : interlock.humidity
        if (!pair || pair.active_channel !== i + 1 || !pair.control)
            return ""
        var reason = pair.control.output_block_reason
        return reason === "device_ceiling" || reason === "not_responding" ? reason : ""
    }

    function decimalsFor(a, b) {
        var d = []
        if (channels[a] && theme.isNum(channels[a].decimals)) d.push(channels[a].decimals)
        if (channels[b] && theme.isNum(channels[b].decimals)) d.push(channels[b].decimals)
        return d.length ? Math.max(0, Math.min(3, Math.min.apply(Math, d))) : 1
    }

    function checkTarget(text, a, b, low, high, decimals) {
        var s = String(text || "").trim().replace(",", ".")
        if (!s.length)
            return { ok: true, value: null, error: "" }
        if (!/^-?\d+(\.\d+)?$/.test(s))
            return { ok: false, value: NaN, error: "Enter a number" }
        var fraction = (s.split(".")[1] || "").replace(/0+$/, "")
        if (fraction.length > decimals)
            return { ok: false, value: NaN, error: decimals === 0 ? "Whole numbers only" : "Up to " + decimals + " decimal place" + (decimals > 1 ? "s" : "") }
        var lo = low, hi = high
        var pair = [a, b]
        for (var i = 0; i < 2; ++i) {
            var params = channels[pair[i]] && channels[pair[i]].parameters ? channels[pair[i]].parameters : {}
            if (theme.isNum(params.psl)) lo = Math.max(lo, params.psl)
            if (theme.isNum(params.psh)) hi = Math.min(hi, params.psh)
        }
        var v = Number(s)
        if (!theme.isNum(v) || v < lo || v > hi)
            return { ok: false, value: NaN, error: "Range " + lo + " to " + hi }
        return { ok: true, value: v, error: "" }
    }

    // Applied run setpoint: number, null for an omitted group, NaN if malformed.
    function setpointAt(setpoints, i) {
        var v = Array.isArray(setpoints) ? setpoints[i] : undefined
        return theme.isNum(v) ? v : v === null || v === undefined ? null : NaN
    }
    function committedValue(i) {
        var v = currentRun ? setpointAt(committedSetpoints, i) : null
        return theme.isNum(v) ? v : null
    }
    function sameTarget(a, b) {
        return (a === null && b === null) || (theme.isNum(a) && theme.isNum(b) && Math.abs(a - b) < 1e-9)
    }
    function matchesSnapshot(setpoints, t) {
        return sameTarget(setpointAt(setpoints, 0), t.tempValue) && sameTarget(setpointAt(setpoints, 1), t.tempValue)
            && sameTarget(setpointAt(setpoints, 2), t.humValue) && sameTarget(setpointAt(setpoints, 3), t.humValue)
    }
    function validTransition(t) {
        return !!t && t.active === true && typeof t.id === "string" && t.id !== ""
               && (t.phase === "pre_dry" || t.phase === "cooling")
    }
    function transitionSetpoints(t, fallback) {
        if (!validTransition(t) || !t.requested_targets)
            return fallback
        var r = t.requested_targets
        if (!(r.temperature === null || theme.isNum(r.temperature))
                || !(r.humidity === null || theme.isNum(r.humidity)))
            return fallback
        return [r.temperature, r.temperature, r.humidity, r.humidity]
    }
    function logicalRunSetpoints(run) {
        var effective = run && Array.isArray(run.setpoints) ? run.setpoints : []
        var requested = run ? run.requested_setpoints : null
        if (!Array.isArray(requested) || requested.length !== 4)
            return effective
        for (var i = 0; i < 4; ++i) {
            if (!(requested[i] === null || theme.isNum(requested[i])))
                return effective
        }
        if (requested[0] !== requested[1] || requested[2] !== requested[3])
            return effective
        return requested
    }
    function transitionTargetText(v) {
        v = v || {}
        return (theme.isNum(v.temperature) ? theme.fixed(v.temperature, tempDecimals) + " °C" : "Temperature off")
               + " · " + (theme.isNum(v.humidity) ? theme.fixed(v.humidity, humDecimals) + " %RH" : "Humidity off")
    }
    function transitionDescription(t) {
        return "Requested: " + transitionTargetText(t.requested_targets) + ". Current: " + transitionTargetText(t.effective_targets)
               + ". Closing this message keeps protection active."
    }
    function dismissTransitionHint() {
        if (!transitionActive)
            return
        var id = transitionId
        dismissedTransitionId = id
        if (hasBackend && typeof backend.dismissTargetTransitionHint === "function")
            backend.dismissTargetTransitionHint(id)
    }
    // Identity of a run.target_update_pending record ("" when absent).
    function pendingKey(p) {
        return p && typeof p === "object"
               ? String(p.requested_at || "") + "|" + String(p.revision) + "|" + String(p.status || "") : ""
    }

    // While recording, show the applied targets in any field the operator has
    // not edited. At idle the fields stay as typed; device SPs never fill them.
    function syncTargets() {
        // A standalone cooling run never overwrites the experiment drafts.
        if (!experimentRecording || !currentRun)
            return
        syncField(tempField, committedTemp, tempDecimals)
        syncField(humField, committedHum, humDecimals)
    }
    function syncField(field, value, decimals) {
        if (field.dirty || field.editing)
            return
        var text = value === null ? "" : value.toFixed(decimals)
        if (field.text !== text)
            field.text = text
    }

    // A transaction succeeds only when the state shows it committed:
    //  Start: a new recording run whose setpoints equal the snapshot.
    //  Apply: target_revision above the snapshot, setpoints equal the snapshot
    //         and no target_update_pending (hardware AND disk commit finished).
    // A failed/interrupted pending record ends the transaction with the draft
    // kept. Fields edited after the snapshot stay dirty either way.
    function reconcile() {
        var t = tx || lateTx
        if (!t)
            return
        var runId = currentRun ? String(currentRun.id || "") : ""
        var pending = currentRun ? currentRun.target_update_pending : null
        var hasPending = !!pending && typeof pending === "object"
        if (t.kind === "start") {
            if (recording && currentRun && runId !== t.runId && !hasPending) {
                // Success needs the intended targets, mode AND feedback engine.
                var asChosen = runMode === t.mode && runEngine === t.engine
                if (asChosen && matchesSnapshot(committedSetpoints, t))
                    acknowledge(t)
                else if (!asChosen)
                    showNotice("This run uses " + (theme.modeLabel(runMode) || "an unknown mode") + " · " + engineLabel(runEngine)
                               + ", not " + theme.modeLabel(t.mode) + " · " + engineLabel(t.engine)
                               + " as chosen. Stop & Save if that is not intended.", true)
                finishTransaction(t)
            }
            return
        }
        if (!recording || !currentRun || runId !== t.runId) {
            finishTransaction(t)
            return
        }
        if (hasPending) {
            // A record left over from before this snapshot is not ours yet.
            // hardware_applied is still awaiting durable CSV/metadata commit.
            var pendingStatus = String(pending.status || "pending")
            if (pendingKey(pending) !== t.pendingKey
                    && (pendingStatus === "failed" || pendingStatus === "interrupted"))
                finishTransaction(t)
            return
        }
        if (runRevision > t.revision) {
            if (matchesSnapshot(committedSetpoints, t))
                acknowledge(t)
            finishTransaction(t)
        }
    }
    function acknowledge(t) {
        if (tempField.text === t.temp)
            tempField.dirty = false
        if (humField.text === t.hum)
            humField.dirty = false
    }
    function finishTransaction(t) {
        if (tx === t) {
            tx = null
            settleTimer.stop()
        }
        if (lateTx === t)
            lateTx = null
    }
    function settleTransaction() {
        if (!tx || busy)
            return
        // Not confirmed: unlock and keep the draft. A late confirmation still counts.
        lateTx = tx
        tx = null
    }

    function beginTransaction(kind) {
        if (!hasBackend || txPending)
            return
        // Start always names its feedback engine; a bridge that cannot take it
        // is refused rather than started with an implicit default.
        var slot = kind === "start" ? "startControlRun" : "updateTargets"
        if (typeof backend[slot] !== "function") {
            showNotice("This backend does not support " + (kind === "start" ? "choosing the control feedback." : "live target changes."), true)
            return
        }
        if (kind === "start" && selectedEngine !== "classic" && selectedEngine !== "software")
            return
        var t = {
            kind: kind,
            runId: currentRun ? String(currentRun.id || "") : "",
            revision: runRevision,
            pendingKey: pendingKey(currentRun ? currentRun.target_update_pending : null),
            temp: tempField.text,
            hum: humField.text,
            tempValue: tempCheck.value,
            humValue: humCheck.value,
            mode: selectedMode,
            engine: selectedEngine
        }
        lateTx = null
        tx = t
        try {
            if (kind === "start")
                backend.startControlRun(t.temp, t.hum, t.mode, t.engine)
            else
                backend.updateTargets(t.temp, t.hum)
        } catch (e) {
            finishTransaction(t)
            showNotice(String(e), true)
            return
        }
        if (tx === t && !busy)
            settleTimer.restart()
    }

    function engineLabel(engine) {
        return engine === "classic" ? "Classic" : engine === "software" ? "Software" : engine === "legacy" ? "Legacy" : ""
    }

    // Labels the current run (state.run), whose storage state the backend
    // reports alongside it. "Saved" only when nothing is pending or lost.
    function runStatusLabel(status) {
        var s = String(status || "")
        if (/_unconfirmed$/.test(s)) return "Stop unconfirmed"
        var stored = storagePending ? "pending save" : storageLost > 0 ? storageLost + " samples lost" : ""
        function finished(cause) {
            if (stored === "")
                return cause ? "Saved · " + cause : "Saved"
            return cause ? cause + " · " + stored : stored.charAt(0).toUpperCase() + stored.slice(1)
        }
        switch (s) {
        case "recording": return "Recording"
        case "preparing": return "Preparing"
        case "stopped": return finished("")
        case "emergency_stopped": return finished("Stop All")
        case "fault_stopped": return finished("Fault stop")
        case "start_failed":
        case "failed": return "Start failed"
        case "interrupted": return "Interrupted"
        default: return s ? (s.charAt(0).toUpperCase() + s.slice(1)).replace(/_/g, " ") + (stored ? " · " + stored : "")
                          : finished("")
        }
    }

    function showNotice(message, isError) {
        noticeText = String(message || "")
        noticeIsError = !!isError
        noticeIsWarning = false
        noticeTimer.restart()
    }

    function showWarning(message) {
        showNotice(message, false)
        noticeIsWarning = true
    }

    // Leave a target field: focus moves to the neutral page. Never applies,
    // never reverts a draft, never touches the device.
    function endEditing() {
        if (tempField.editing || humField.editing)
            page.forceActiveFocus(Qt.MouseFocusReason)
    }

    // Advanced: one-shot compressor cooling to a target, idle only. The backend
    // validates again and owns the restart protection; nothing is assumed on.
    function startCooling() {
        if (coolingBlockReason !== "")
            return
        if (typeof backend.startCooling !== "function") {
            showNotice("This backend does not support compressor cooling.", true)
            return
        }
        coolingStarting = true
        try {
            backend.startCooling(drawer.coolingDraft)
        } catch (e) {
            coolingStarting = false
            showNotice(String(e), true)
        }
    }

    function startRun() {
        if (canStart)
            beginTransaction("start")
    }

    function applyTargets() {
        if (canApply)
            beginTransaction("apply")
    }

    function stopAll() {
        if (!hasBackend) {
            showNotice("Backend unavailable. Use the physical emergency stop.", true)
            return
        }
        try {
            dismissedTransitionId = transitionId
            backend.emergencyStop()
        } catch (e) {
            showNotice("Stop All could not be sent: " + e + ". Use the physical emergency stop.", true)
        }
    }

    // Full screen: F11 toggles, Escape exits; the previous state is restored.
    function enterFullscreen() {
        if (fullscreen)
            return
        restoreVisibility = visibility === Window.Maximized ? Window.Maximized : Window.Windowed
        showFullScreen()
    }
    function exitFullscreen() {
        if (!fullscreen)
            return
        if (restoreVisibility === Window.Maximized)
            showMaximized()
        else
            showNormal()
    }
    function toggleFullscreen() {
        if (fullscreen)
            exitFullscreen()
        else
            enterFullscreen()
    }
    Shortcut {
        sequence: "F11"
        context: Qt.ApplicationShortcut
        onActivated: root.toggleFullscreen()
    }
    // Escape steps back: focused subsystem first, then full screen.
    Shortcut {
        sequence: "Esc"
        enabled: (root.fullscreen || stage.focusKey !== "") && !drawer.opened
        onActivated: {
            if (stage.focusKey !== "")
                stage.clearFocus()
            else
                root.exitFullscreen()
        }
    }

    onClosing: function (close) {
        if (closeAllowed || !hasBackend)
            return
        close.accepted = false
        backend.requestClose()
    }

    Connections {
        target: root.hasBackend ? backend : null
        ignoreUnknownSignals: true
        function onNotice(message, isError) { root.showNotice(message, isError) }
        function onWarningNotice(message) { root.showWarning(message) }
    }

    Timer {
        interval: 1000
        running: true
        repeat: true
        onTriggered: root.nowMs = Date.now()
    }

    Timer {
        id: noticeTimer
        interval: 5000
        onTriggered: if (!root.noticeIsError && !root.noticeIsWarning) root.noticeText = ""
    }

    Timer {
        id: settleTimer
        interval: 1500
        onTriggered: root.settleTransaction()
    }

    // Quiet icon button for the top bar.
    component BarButton: AbstractButton {
        id: barButton
        property string tip
        implicitWidth: 34
        implicitHeight: 34
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        Accessible.role: Accessible.Button
        ToolTip.visible: hovered && tip !== ""
        ToolTip.delay: 500
        ToolTip.text: tip
        background: Rectangle {
            radius: height / 2
            color: barButton.down ? root.theme.pressed : barButton.hovered ? root.theme.hover : "transparent"
            border.width: barButton.visualFocus ? 2 : 0
            border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
            Behavior on color { ColorAnimation { duration: root.theme.motionFast } }
        }
    }

    // Small switch for view options (not a device control).
    component ViewSwitch: AbstractButton {
        id: viewSwitch
        checkable: true
        hoverEnabled: true
        focusPolicy: Qt.StrongFocus
        implicitHeight: 30
        implicitWidth: switchRow.implicitWidth + 8
        Accessible.role: Accessible.CheckBox
        Accessible.name: text
        Accessible.checked: checked
        contentItem: Item {
            Row {
                id: switchRow
                anchors.verticalCenter: parent.verticalCenter
                spacing: 8
                Rectangle {
                    width: 30
                    height: 18
                    radius: 9
                    anchors.verticalCenter: parent.verticalCenter
                    color: viewSwitch.checked ? root.theme.ink : Qt.rgba(0.07, 0.07, 0.10, viewSwitch.hovered ? 0.16 : 0.12)
                    border.width: viewSwitch.visualFocus ? 2 : 0
                    border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
                    Behavior on color { ColorAnimation { duration: root.theme.motion } }
                    Rectangle {
                        x: viewSwitch.checked ? parent.width - width - 2 : 2
                        y: 2
                        width: 14
                        height: 14
                        radius: 7
                        color: "#FFFFFF"
                        Behavior on x { NumberAnimation { duration: 240; easing.type: Easing.OutQuint } }
                    }
                }
                Label {
                    text: viewSwitch.text
                    color: viewSwitch.checked || viewSwitch.hovered ? root.theme.text : root.theme.textMuted
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    anchors.verticalCenter: parent.verticalCenter
                }
            }
        }
        background: Item {}
    }

    // Top bar ---------------------------------------------------------------
    header: Item {
        implicitHeight: 56

        // A hairline appears only once content scrolls beneath the bar.
        Rectangle {
            anchors.bottom: parent.bottom
            width: parent.width
            height: 1
            color: root.theme.hairline
            opacity: scroll.contentItem.contentY > 1 ? 1 : 0
            Behavior on opacity { NumberAnimation { duration: root.theme.motion } }
        }

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: root.gutter - 2
            anchors.rightMargin: 14
            spacing: 12

            Image {
                Layout.preferredWidth: 24
                Layout.preferredHeight: 24
                source: "../assets/kcm.svg"
                sourceSize: Qt.size(48, 48)
                smooth: true
                Accessible.ignored: true
            }
            Row {
                spacing: 8
                Label {
                    id: brand
                    text: "Evapo-Rate"
                    color: root.theme.text
                    font.pixelSize: 15
                    font.weight: Font.DemiBold
                    font.letterSpacing: 0.2
                }
                Label {
                    visible: root.wide
                    text: "R51.2"
                    color: root.theme.textFaint
                    font.pixelSize: 13
                    anchors.baseline: brand.baseline
                }
            }
            Item { implicitWidth: 6 }

            // Connection state; opens the connection panel.
            AbstractButton {
                id: linkButton
                readonly property color tone: !root.hasBackend ? root.theme.danger
                                            : !root.stateValid ? root.theme.textFaint
                                            : !root.connected ? root.theme.warning
                                            : root.serialMode ? root.theme.success : root.theme.textFaint
                implicitHeight: 30
                implicitWidth: linkRow.implicitWidth + 22
                hoverEnabled: true
                focusPolicy: Qt.StrongFocus
                Accessible.role: Accessible.Button
                Accessible.name: linkLabel.text + ". Open connection"
                onClicked: drawer.visible ? drawer.close() : drawer.open()
                contentItem: Item {
                    Row {
                        id: linkRow
                        anchors.centerIn: parent
                        spacing: 7
                        Rectangle {
                            width: 7; height: 7; radius: 3.5
                            anchors.verticalCenter: parent.verticalCenter
                            color: linkButton.tone
                        }
                        Label {
                            id: linkLabel
                            anchors.verticalCenter: parent.verticalCenter
                            text: !root.hasBackend ? "Backend unavailable"
                                : !root.stateValid ? "Waiting for state"
                                : !root.connected ? "Disconnected"
                                : root.serialMode ? (root.st.port || "Serial") + " · Connected" : "Preview · No device"
                            color: root.hasBackend && root.connected ? root.theme.textMuted : linkButton.tone
                            font.pixelSize: 12
                            font.weight: Font.DemiBold
                        }
                    }
                }
                background: Rectangle {
                    radius: height / 2
                    color: linkButton.down ? root.theme.pressed : linkButton.hovered ? root.theme.hover : Qt.rgba(0.07, 0.07, 0.10, 0.04)
                    border.width: linkButton.visualFocus ? 2 : 0
                    border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
                }
            }

            // Recording: time, mode and feedback.
            Row {
                visible: root.recording
                spacing: 8
                Rectangle {
                    width: 8; height: 8; radius: 4
                    anchors.verticalCenter: parent.verticalCenter
                    color: root.theme.danger
                }
                Label {
                    text: "Recording  " + root.theme.duration(root.runSeconds)
                    color: root.theme.danger
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    font.features: ({ "tnum": 1 })
                    anchors.verticalCenter: parent.verticalCenter
                }
                Label {
                    visible: text !== "" && (root.wide || root.coolingActive)
                    text: root.coolingActive ? (root.wide ? "·  Compressor cooling" : "·  Cooling")
                          : [root.theme.modeLabel(root.runMode), root.engineLabel(root.runEngine)]
                          .filter(function (part) { return part !== "" }).map(function (part) { return "·  " + part }).join("  ")
                    color: root.coolingActive ? root.theme.channelColors[0] : root.theme.textMuted
                    font.pixelSize: 12
                    anchors.verticalCenter: parent.verticalCenter
                }
            }

            Item { Layout.fillWidth: true }
            BusyIndicator {
                visible: root.busy
                running: root.busy
                padding: 0
                implicitWidth: 18
                implicitHeight: 18
            }
            // Full-screen toggle (F11 / Esc).
            BarButton {
                id: fullscreenButton
                tip: root.fullscreen ? "Exit full screen (Esc)" : "Full screen (F11)"
                Accessible.name: root.fullscreen ? "Exit full screen" : "Full screen"
                onClicked: root.toggleFullscreen()
                contentItem: Shape {
                    id: fsIcon
                    preferredRendererType: Shape.CurveRenderer
                    // Four corner brackets; the elbows point outward to expand
                    // and inward to restore. Ends stay fixed, so the icon morphs.
                    readonly property real inset: root.fullscreen ? 4 : 0
                    ShapePath {
                        strokeColor: fullscreenButton.hovered ? root.theme.text : root.theme.textMuted
                        strokeWidth: 1.6
                        fillColor: "transparent"
                        capStyle: ShapePath.RoundCap
                        joinStyle: ShapePath.RoundJoin
                        startX: 10.5; startY: 14.5
                        PathLine { x: 10.5 + fsIcon.inset; y: 10.5 + fsIcon.inset }
                        PathLine { x: 14.5; y: 10.5 }
                        PathMove { x: 19.5; y: 10.5 }
                        PathLine { x: 23.5 - fsIcon.inset; y: 10.5 + fsIcon.inset }
                        PathLine { x: 23.5; y: 14.5 }
                        PathMove { x: 23.5; y: 19.5 }
                        PathLine { x: 23.5 - fsIcon.inset; y: 23.5 - fsIcon.inset }
                        PathLine { x: 19.5; y: 23.5 }
                        PathMove { x: 14.5; y: 23.5 }
                        PathLine { x: 10.5 + fsIcon.inset; y: 23.5 - fsIcon.inset }
                        PathLine { x: 10.5; y: 19.5 }
                    }
                }
            }
            AppButton {
                objectName: "settingsButton"
                text: "Settings"
                variant: "ghost"
                glyph: "sliders"
                Accessible.name: "Open settings: feedback timing, connection, parameters, sessions and activity"
                onClicked: drawer.visible ? drawer.close() : drawer.open()
            }
            AppButton {
                objectName: "stopAllButton"
                text: "Stop All"
                variant: "danger"
                glyph: "stop"
                implicitHeight: 36
                Layout.preferredWidth: 124
                font.pixelSize: 14
                font.weight: Font.Bold
                Accessible.name: "Stop All. Disable all four outputs now."
                onClicked: root.stopAll()
            }
        }
    }

    // Content -----------------------------------------------------------------
    ColumnLayout {
        anchors.fill: parent
        spacing: 0

        // Show only actionable backend/state failures here.
        Rectangle {
            id: strip
            Layout.fillWidth: true
            implicitHeight: 28
            visible: text !== ""
            readonly property bool danger: !root.hasBackend || root.stateUnreadable
            readonly property string text: !root.hasBackend ? "Backend unavailable · Controls disabled"
                                         : root.stateUnreadable ? "State data unreadable"
                                         : ""
            color: danger ? root.theme.dangerSoft : root.theme.warningSoft

            Label {
                anchors.fill: parent
                anchors.leftMargin: root.gutter
                anchors.rightMargin: root.gutter
                verticalAlignment: Text.AlignVCenter
                elide: Text.ElideRight
                font.pixelSize: 12
                color: strip.danger ? root.theme.danger : root.theme.warning
                text: strip.text
            }
        }

        // Safety feedback and backend errors sit above everything else.
        ColumnLayout {
            Layout.fillWidth: true
            Layout.leftMargin: root.gutter
            Layout.rightMargin: root.gutter
            Layout.topMargin: visible ? 10 : 0
            visible: root.latched || root.stopResults.length > 0
                     || root.backendError !== "" || root.storageWarning !== "" || root.storageUsingBackup
                     || root.controlWarnings.length > 0
            spacing: 10

            StopFeedback {
                id: stopFeedback
                Layout.fillWidth: true
                results: root.stopResults
                latched: root.latched
                canReset: root.hasBackend && !root.busy && root.safety.reset_allowed === true
                onResetRequested: backend.resetEmergency()
                canOverride: root.hasBackend && !root.busy && root.safety.override_allowed === true
                onOverrideRequested: backend.overrideStopLock()
            }

            Rectangle {
                id: warningBanner
                Layout.fillWidth: true
                visible: root.storageWarning !== "" || root.storageUsingBackup
                implicitHeight: warningLabel.implicitHeight + 22
                radius: root.theme.radius
                color: root.theme.warningSoft
                Accessible.role: Accessible.AlertMessage
                Accessible.name: root.storageWarningSummary + (root.storageLocation ? ". " + root.storageLocation : "")
                HoverHandler { id: warningHover }
                ToolTip.visible: warningHover.hovered
                ToolTip.delay: 500
                ToolTip.text: [root.storageWarning, root.storageUsingBackup ? root.storageLocation : ""].filter(function (text) { return text !== "" }).join("\n")

                Rectangle {
                    x: 12
                    width: 7
                    height: 7
                    radius: 3.5
                    anchors.verticalCenter: parent.verticalCenter
                    color: root.theme.warning
                }
                Label {
                    id: warningLabel
                    x: 28
                    width: parent.width - 44
                    anchors.verticalCenter: parent.verticalCenter
                    wrapMode: Text.Wrap
                    text: root.storageWarningSummary
                    color: root.theme.warning
                    font.pixelSize: 13
                    font.weight: Font.DemiBold
                }
            }

            // Presentation only: concise notices with selectable diagnostics.
            ControlNotice {
                id: controlWarningBanner
                Layout.fillWidth: true
                theme: root.theme
                notices: root.controlWarnings
            }

            // Backend error line (the stop panel already covers unconfirmed stops).
            Rectangle {
                id: errorBanner
                Layout.fillWidth: true
                visible: root.backendError !== "" && !(root.stopResults.length > 0 && /^STOP NOT CONFIRMED/.test(root.backendError))
                implicitHeight: errorLabel.implicitHeight + 22
                radius: root.theme.radius
                color: root.theme.dangerSoft
                Accessible.role: Accessible.AlertMessage
                Accessible.name: root.backendError

                Rectangle {
                    x: 12
                    width: 7
                    height: 7
                    radius: 3.5
                    anchors.verticalCenter: parent.verticalCenter
                    color: root.theme.danger
                }
                Label {
                    id: errorLabel
                    x: 28
                    width: parent.width - 44
                    anchors.verticalCenter: parent.verticalCenter
                    wrapMode: Text.Wrap
                    text: root.backendError
                    color: root.theme.danger
                    font.pixelSize: 13
                    font.weight: Font.DemiBold
                }
            }
        }

        // Informational only, below every safety/fault indication. The existing
        // temperature status remains available after this message is dismissed.
        Rectangle {
            Layout.leftMargin: root.gutter
            Layout.rightMargin: root.gutter
            Layout.topMargin: visible ? 10 : 0
            Layout.bottomMargin: visible ? 2 : 0
            Layout.preferredWidth: Math.min(root.width - 2 * root.gutter, transitionHintRow.implicitWidth + 24)
            implicitHeight: 36
            visible: root.transitionHintVisible
            radius: root.theme.radiusSmall
            color: root.theme.neutralSoft
            Accessible.role: Accessible.StaticText
            Accessible.name: root.transitionTitle + ". " + root.transitionDetail
            HoverHandler { id: transitionHintHover }
            ToolTip.visible: transitionHintHover.hovered
            ToolTip.text: root.transitionDetail
            ToolTip.delay: 400
            RowLayout {
                id: transitionHintRow
                anchors.fill: parent
                anchors.leftMargin: 12
                anchors.rightMargin: 4
                spacing: 12
                Label {
                    text: root.transitionTitle
                    color: root.theme.text
                    font.pixelSize: 13
                    font.weight: Font.DemiBold
                }
                Label {
                    Layout.fillWidth: true
                    Layout.maximumWidth: 420
                    elide: Text.ElideRight
                    text: "Now " + root.transitionTargetText(root.transitionEffectiveTargets)
                    color: root.theme.textMuted
                    font.pixelSize: 12
                }
                AbstractButton {
                    id: dismissTransition
                    implicitWidth: 28
                    implicitHeight: 28
                    hoverEnabled: true
                    Accessible.name: "Dismiss message. Protection remains active."
                    onClicked: root.dismissTransitionHint()
                    ToolTip.visible: hovered
                    ToolTip.text: "Hide message; keep protection active"
                    contentItem: Glyph { name: "close"; size: 12; color: root.theme.textMuted }
                    background: Rectangle { radius: 14; color: dismissTransition.hovered ? root.theme.hover : "transparent" }
                }
            }
        }

        ScrollView {
            id: scroll
            Layout.fillWidth: true
            Layout.fillHeight: true
            // Fixed implicit size: the page height follows the viewport, so
            // the viewport must not follow the page (binding loop).
            implicitWidth: 400
            implicitHeight: 300
            contentWidth: availableWidth
            contentHeight: page.height
            clip: true

            Item {
                id: page
                width: scroll.availableWidth
                readonly property real topPad: Math.round(10 * root.k)
                readonly property real railW: Math.round(Math.max(272, Math.min(380 * root.k, width * 0.235)))
                readonly property real horizonMin: 220
                readonly property real minHeight: topPad + rail.implicitHeight + 18 + horizonMin + 18
                height: Math.max(scroll.height, minHeight)
                readonly property real horizonH: Math.round(Math.max(horizonMin, Math.min(480, (height - topPad - rail.implicitHeight - 36) * 0.9, height * 0.34)))
                readonly property real upperH: height - topPad - horizonH - 36

                // Plain background (under everything): a click here only ends
                // target editing. Drafts stay; nothing is applied or sent.
                MouseArea {
                    anchors.fill: parent
                    onPressed: root.endEditing()
                }

                // Averages, targets and the run controls ------------------
                ColumnLayout {
                    id: rail
                    x: root.gutter
                    y: page.topPad
                    width: page.railW
                    height: page.upperH
                    spacing: 0

                    Readout {
                        id: tempReadout
                        Layout.fillWidth: true
                        k: root.k
                        title: "Temperature"
                        transitionStatus: root.transitionActive ? root.transitionTitle : ""
                        transitionDetail: root.transitionDetail
                        unit: "°C"
                        pair: root.interlock.temperature || null
                        running: root.running
                        runMode: root.experimentRecording ? root.runMode : ""
                        decimals: root.tempDecimals
                        chA: 1; chB: 2
                        infoA: root.info1; infoB: root.info2
                        trend: root.tempTrend
                        scrub: root.scrubOf(tempChart)
                        onStatusClicked: function (ch) { stage.focusOn(stage.keys[ch - 1]) }
                        onStatusHovered: function (ch, on) {
                            if (ch < 1)
                                return
                            if (on)
                                stage.hoverKey = stage.keys[ch - 1]
                            stage.previewKey = on ? stage.keys[ch - 1] : ""
                        }
                    }
                    TargetField {
                        id: tempField
                        Layout.fillWidth: true
                        Layout.topMargin: Math.round(8 * root.k)
                        label: "Temperature"
                        unit: "°C"
                        valueSize: Math.round(22 * root.k)
                        accessibleName: "Temperature target, degrees Celsius. Blank is off."
                        readOnly: !root.hasBackend || root.coolingActive
                        errorText: tempField.text !== "" && !root.tempCheck.ok ? root.tempCheck.error : ""
                        modified: root.tempDiffers
                        note: root.tempDiffers ? "Applied " + (root.committedTemp === null ? "Off"
                                                 : root.theme.fixed(root.committedTemp, root.tempDecimals) + " °C") : ""
                    }

                    Item { Layout.preferredHeight: Math.round(22 * root.k) }

                    Readout {
                        id: humReadout
                        Layout.fillWidth: true
                        k: root.k
                        title: "Humidity"
                        unit: "%RH"
                        pair: root.interlock.humidity || null
                        running: root.running
                        runMode: root.experimentRecording ? root.runMode : ""
                        decimals: root.humDecimals
                        chA: 3; chB: 4
                        infoA: root.info3; infoB: root.info4
                        trend: root.humTrend
                        scrub: root.scrubOf(humChart)
                        onStatusClicked: function (ch) { stage.focusOn(stage.keys[ch - 1]) }
                        onStatusHovered: function (ch, on) {
                            if (ch < 1)
                                return
                            if (on)
                                stage.hoverKey = stage.keys[ch - 1]
                            stage.previewKey = on ? stage.keys[ch - 1] : ""
                        }
                    }
                    TargetField {
                        id: humField
                        Layout.fillWidth: true
                        Layout.topMargin: Math.round(8 * root.k)
                        label: "Humidity"
                        unit: "%RH"
                        valueSize: Math.round(22 * root.k)
                        accessibleName: "Humidity target, percent relative humidity. Blank is off."
                        readOnly: !root.hasBackend || root.coolingActive
                        errorText: humField.text !== "" && !root.humCheck.ok ? root.humCheck.error : ""
                        modified: root.humDiffers
                        note: root.humDiffers ? "Applied " + (root.committedHum === null ? "Off"
                                                : root.theme.fixed(root.committedHum, root.humDecimals) + " %RH") : ""
                    }

                    Item { Layout.fillHeight: true; Layout.minimumHeight: 18; Layout.preferredHeight: 0 }

                    // How the next run is controlled: feedback, then mode.
                    // Picking only changes the draft; nothing is sent.
                    ControlSource {
                        id: sourceSelector
                        Layout.fillWidth: true
                        Layout.preferredHeight: 28
                        Layout.bottomMargin: 8
                        value: root.displayEngine
                        locked: root.selectorsLocked
                        onPicked: function (engine) {
                            root.selectedEngine = engine
                            root.endEditing()
                        }
                    }
                    ModeSelector {
                        id: modeSelector
                        Layout.fillWidth: true
                        Layout.preferredHeight: 38
                        mode: root.displayMode
                        locked: root.selectorsLocked
                        onPicked: function (mode) {
                            root.selectedMode = mode
                            root.endEditing()
                        }
                    }
                    // One line for both choices; the hold wording shortens before it would elide.
                    Label {
                        id: setupCaption
                        Layout.fillWidth: true
                        Layout.topMargin: 6
                        horizontalAlignment: Text.AlignHCenter
                        readonly property string lead: root.running ? "Locked  ·  " : ""
                        readonly property string sourceText: root.displayEngine === "classic" ? "channel sensors"
                                                           : root.displayEngine === "software" ? "pair average" : "legacy run"
                        readonly property string full: lead + (root.displayMode === "hold" ? "Reach, then hold continuously" : "Reach once, then off")
                                                       + "  ·  " + sourceText
                        readonly property string brief: lead + (root.displayMode === "hold" ? "Reach, then hold" : "Reach once, then off")
                                                        + "  ·  " + sourceText
                        TextMetrics { id: setupFull; font: setupCaption.font; text: setupCaption.full }
                        text: root.coolingActive ? "Locked  ·  compressor cooling runs separately"
                              : setupFull.advanceWidth <= width ? full : brief
                        color: root.theme.textFaint
                        font.pixelSize: 11
                        elide: Text.ElideRight
                    }

                    RowLayout {
                        Layout.fillWidth: true
                        Layout.topMargin: 14
                        spacing: 8

                        // Start at idle; Apply while recording. One transaction at a time.
                        AppButton {
                            readonly property bool applying: root.experimentRecording
                            text: applying ? (root.txPending ? "Applying…" : "Apply")
                                           : (root.txPending ? "Starting…" : "Start")
                            glyph: applying ? "check" : "play"
                            variant: "primary"
                            implicitHeight: 46
                            Layout.fillWidth: true
                            font.pixelSize: 14
                            enabled: applying ? root.canApply : root.canStart
                            Accessible.name: applying ? "Apply target changes" : "Start control and recording"
                            Accessible.description: applying ? root.applyBlockReason : root.startBlockReason
                            onClicked: applying ? root.applyTargets() : root.startRun()
                        }
                        AppButton {
                            text: "Stop & Save"
                            glyph: "stop"
                            variant: "secondary"
                            implicitHeight: 46
                            enabled: root.hasBackend && root.running
                            Accessible.name: "Stop all outputs and save recording"
                            onClicked: backend.stopRun()
                        }
                    }
                    // One quiet status line: what blocks the action, completion, or the run.
                    Label {
                        Layout.fillWidth: true
                        Layout.topMargin: 8
                        horizontalAlignment: Text.AlignHCenter
                        readonly property bool coolingRun: !!root.currentRun && root.currentRun.operation === "cooling"
                        readonly property string session: root.currentRun
                            ? (root.recording ? "" : root.runStatusLabel(root.currentRun.status) + "  ·  "
                               + (coolingRun ? "Compressor cooling" : root.engineLabel(root.runEngine)) + "  ·  ")
                              + (root.theme.isNum(root.currentRun.samples) ? root.currentRun.samples : 0) + " samples"
                            : ""
                        readonly property string coolingLine: "Compressor cooling"
                            + (root.theme.isNum(root.committedTemp) ? " to " + root.theme.fixed(root.committedTemp, root.tempDecimals) + " °C" : "")
                            + "  ·  Stop & Save ends it"
                        text: root.coolingActive ? coolingLine
                            : root.actionReason !== "" ? root.actionReason
                            : root.completed ? "All targets reached"
                            : session !== "" ? session : " "
                        color: root.coolingActive ? root.theme.channelColors[0]
                             : root.actionReason !== "" ? root.theme.warning
                             : root.completed ? root.theme.success : root.theme.textMuted
                        font.pixelSize: 12
                        font.weight: root.completed && root.actionReason === "" ? Font.DemiBold : Font.Normal
                        elide: Text.ElideRight
                    }
                }

                // The apparatus -------------------------------------------
                ChamberStage {
                    id: stage
                    x: rail.x + rail.width + Math.round(12 * root.k)
                    y: 0
                    width: page.width - x - Math.round(root.gutter * 0.5)
                    height: page.topPad + page.upperH + 8
                    k: root.k
                    compact: width < 760 || height < 440
                    paused: root.windowHidden
                    infos: [root.info1, root.info2, root.info3, root.info4]
                    interlock: root.interlock
                    running: root.running
                    runMode: root.experimentRecording ? root.runMode : ""
                    targets: [root.committedTemp, root.committedHum]
                    averages: [root.tempMean, root.humMean]
                    trends: [tempReadout.trendInfo, humReadout.trendInfo]
                    showTargets: root.recording
                    showChannels: root.showChannels
                    tempDecimals: root.tempDecimals
                    humDecimals: root.humDecimals
                }
                // A click on the renderer first ends target editing, then goes
                // on to the stage untouched (labels, parts, switcher).
                MouseArea {
                    x: stage.x; y: stage.y; width: stage.width; height: stage.height
                    onPressed: function (mouse) {
                        root.endEditing()
                        mouse.accepted = false
                    }
                }

                // History along the bottom ---------------------------------
                Item {
                    id: horizon
                    x: root.gutter
                    y: page.topPad + page.upperH + 18
                    width: page.width - 2 * root.gutter
                    height: page.horizonH

                    RowLayout {
                        id: horizonBar
                        width: parent.width
                        height: 30
                        spacing: 14

                        Label {
                            text: "HISTORY"
                            color: root.theme.textMuted
                            font.pixelSize: 11
                            font.weight: Font.DemiBold
                            font.letterSpacing: 1.3
                        }
                        Label {
                            visible: root.wide && root.chartSamples.length > 1
                            text: root.chartSamples.length + " samples"
                            color: root.theme.textFaint
                            font.pixelSize: 11
                        }
                        Item { Layout.fillWidth: true }
                        ViewSwitch {
                            text: "Channels"
                            checked: root.showChannels
                            onToggled: root.showChannels = checked
                            ToolTip.visible: hovered
                            ToolTip.delay: 600
                            ToolTip.text: "Show each channel's own reading"
                        }
                        ModeSelector {
                            compact: true
                            Layout.preferredWidth: 140
                            Layout.preferredHeight: 28
                            accessibleName: "Curve display"
                            options: [{ key: "smooth", label: "Smooth" }, { key: "raw", label: "Raw" }]
                            mode: root.chartSmoothing ? "smooth" : "raw"
                            onPicked: function (mode) { root.chartSmoothing = mode === "smooth" }
                        }
                        AppButton {
                            text: "Saved runs"
                            compact: true
                            variant: "ghost"
                            onClicked: drawer.showSavedRuns()
                        }
                        AppButton {
                            text: "Plot run"
                            compact: true
                            variant: "outline"
                            enabled: typeof archivePlots !== "undefined" && root.exportRunId !== ""
                            ToolTip.visible: hovered
                            ToolTip.delay: 450
                            ToolTip.text: "Open a snapshot of the latest run. Stop & Save also writes trend.png."
                            onClicked: archivePlots.plotRun(root.exportRunId)
                        }
                        AppButton {
                            text: "Open CSV…"
                            compact: true
                            variant: "ghost"
                            Accessible.name: "Open CSV trend"
                            enabled: typeof archivePlots !== "undefined"
                            ToolTip.visible: hovered
                            ToolTip.delay: 450
                            ToolTip.text: "Plot a saved recording or an exported CSV"
                            onClicked: archivePlots.openCsv()
                        }
                        AppButton {
                            text: "Export CSV"
                            glyph: "export"
                            variant: "ghost"
                            compact: true
                            enabled: root.hasBackend && root.exportRunId !== "" && !root.busy
                            Accessible.name: "Export time, temperature, humidity and four subsystem states"
                            ToolTip.visible: hovered
                            ToolTip.delay: 600
                            ToolTip.text: "Save temperature, humidity and subsystem states"
                            onClicked: backend.exportCsv(root.exportRunId)
                        }
                    }

                    Row {
                        anchors.top: horizonBar.bottom
                        anchors.topMargin: 8
                        anchors.bottom: parent.bottom
                        width: parent.width
                        spacing: Math.round(root.gutter * 1.4)

                        TrendChart {
                            id: tempChart
                            width: (parent.width - parent.spacing) / 2
                            height: parent.height
                            smoothing: root.chartSmoothing
                            showChannels: root.showChannels
                            cursorTime: root.scrubTime
                            title: "Temperature"
                            unit: "°C"
                            samples: root.chartSamples
                            keyA: "pv1"
                            keyB: "pv2"
                            targetKey: "temperature_target"
                            enabledKey: "temperature_enabled"
                            spKeyA: "sp1"
                            spKeyB: "sp2"
                            labelA: "CH1"
                            labelB: "CH2"
                            colorA: root.theme.channelColors[0]
                            colorB: root.theme.channelColors[1]
                            decimals: root.tempDecimals
                            minSpan: 2
                            fallbackMin: 15
                            fallbackMax: 72
                            fixedTickStep: 15
                        }
                        TrendChart {
                            id: humChart
                            width: (parent.width - parent.spacing) / 2
                            height: parent.height
                            smoothing: root.chartSmoothing
                            showChannels: root.showChannels
                            cursorTime: root.scrubTime
                            title: "Humidity"
                            unit: "%RH"
                            samples: root.chartSamples
                            keyA: "pv3"
                            keyB: "pv4"
                            targetKey: "humidity_target"
                            enabledKey: "humidity_enabled"
                            spKeyA: "sp3"
                            spKeyB: "sp4"
                            labelA: "CH3"
                            labelB: "CH4"
                            colorA: root.theme.channelColors[2]
                            colorB: root.theme.channelColors[3]
                            decimals: root.humDecimals
                            minSpan: 5
                            fallbackMin: 0
                            fallbackMax: 100
                            fixedTickStep: 25
                        }
                    }
                }
            }
        }
    }

    // Notices from the backend. Errors stay until dismissed.
    Rectangle {
        id: toast
        parent: Overlay.overlay
        z: 100
        visible: root.noticeText !== ""
        x: parent ? (parent.width - width) / 2 : 0
        y: parent ? parent.height - height - 24 : 0
        width: Math.min(560, toastRow.implicitWidth + 36)
        implicitHeight: toastRow.implicitHeight + 22
        radius: height / 2 > 26 ? root.theme.radiusLarge : height / 2
        color: root.noticeIsError ? root.theme.dangerSoft : root.noticeIsWarning ? root.theme.warningSoft : Qt.rgba(0.11, 0.11, 0.12, 0.94)
        Accessible.role: Accessible.AlertMessage
        Accessible.name: root.noticeText
        onVisibleChanged: if (visible) toastFade.restart()

        NumberAnimation { id: toastFade; target: toast; property: "opacity"; from: 0; to: 1; duration: 220; easing.type: Easing.OutCubic }
        SoftShadow { radius: toast.radius; strength: 1.6 }

        RowLayout {
            id: toastRow
            x: 20
            width: parent.width - 32
            anchors.verticalCenter: parent.verticalCenter
            spacing: 12

            Label {
                Layout.fillWidth: true
                Layout.maximumWidth: 420
                wrapMode: Text.Wrap
                text: root.noticeText
                color: root.noticeIsError ? root.theme.danger : root.noticeIsWarning ? root.theme.warning : "#FFFFFF"
                font.pixelSize: 13
                font.weight: root.noticeIsError || root.noticeIsWarning ? Font.DemiBold : Font.Normal
            }
            AbstractButton {
                id: dismiss
                implicitWidth: 28
                implicitHeight: 28
                hoverEnabled: true
                Accessible.role: Accessible.Button
                Accessible.name: "Dismiss"
                onClicked: root.noticeText = ""
                contentItem: Item {
                    Glyph {
                        anchors.centerIn: parent
                        name: "close"
                        size: 14
                        color: root.noticeIsError ? root.theme.danger : root.noticeIsWarning ? root.theme.warning : "#FFFFFF"
                    }
                }
                background: Rectangle {
                    radius: 14
                    color: dismiss.hovered ? Qt.rgba(1, 1, 1, root.noticeIsError || root.noticeIsWarning ? 0.6 : 0.14) : "transparent"
                }
            }
        }
    }

    SettingsDrawer {
        id: drawer
        objectName: "settingsDrawer"
        y: root.header ? root.header.height : 0
        width: Math.min(600, Math.max(420, root.width * 0.4))
        height: root.height - y
        st: root.st
        ports: root.ports
        hasBackend: root.hasBackend
        busy: root.busy
        connected: root.connected
        running: root.running
        latched: root.latched
        // Advanced: standalone compressor cooling.
        coolingActive: root.coolingActive
        coolingStarting: root.coolingStarting
        coolingBlockReason: root.coolingBlockReason
        coolingTarget: root.committedTemp
        compressorWait: root.compressorWait
        compressorRestS: root.theme.isNum(root.compressor.min_off_s) ? root.compressor.min_off_s : 300
        coolerInfo: root.info1
        currentTemperature: root.tempMean
        tempDecimals: root.tempDecimals
        onCoolingStartRequested: root.startCooling()
        onCoolingStopRequested: backend.stopRun()
    }
}
