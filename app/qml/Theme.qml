import QtQuick
import "Typeface.js" as Typeface

// Shared palette, type, motion and small formatting helpers.
// One continuous canvas: hierarchy comes from type, space and light, never
// from boxes. The canvas is flat so overlays (focus veil) can match it exactly.
QtObject {
    readonly property color canvas: "#F2F2F4"
    readonly property color bgTop: canvas
    readonly property color bg: canvas
    readonly property color surface: "#FFFFFF"
    readonly property color surfaceAlt: "#F7F7F9"
    readonly property color inset: Qt.rgba(0.07, 0.07, 0.10, 0.05)
    readonly property color hover: Qt.rgba(0.07, 0.07, 0.10, 0.05)
    readonly property color pressed: Qt.rgba(0.07, 0.07, 0.10, 0.10)
    readonly property color border: "#E1E1E6"
    readonly property color hairline: Qt.rgba(0.07, 0.07, 0.10, 0.08)
    readonly property color borderStrong: "#C9C9D0"
    readonly property color grid: Qt.rgba(0.07, 0.07, 0.10, 0.055)
    readonly property color ink: "#1D1D1F"
    readonly property color text: ink
    readonly property color textMuted: "#6E6E73"
    readonly property color textFaint: "#A1A1A8"
    readonly property color primary: ink
    readonly property color focus: "#0A6CF5"
    readonly property color danger: "#D93A2F"
    readonly property color dangerSoft: "#FBE9E7"
    readonly property color warning: "#A15C00"
    readonly property color warningSoft: "#FBF0DC"
    readonly property color success: "#1F8A4C"
    readonly property color successSoft: "#E4F3EA"
    readonly property color neutralSoft: Qt.rgba(0.07, 0.07, 0.10, 0.05)
    readonly property color target: "#8A8A92"

    // CH1 Cooling, CH2 Heating, CH3 Drying, CH4 Humidifying
    readonly property var channelColors: ["#2F6FDE", "#E2703A", "#BF8A22", "#139A93"]
    readonly property var channelNames: ["Cooling", "Heating", "Drying", "Humidifying"]

    readonly property int radiusLarge: 16
    readonly property int radius: 12
    readonly property int radiusSmall: 8
    readonly property int controlHeight: 36
    readonly property int motion: 220
    readonly property int motionFast: 160
    readonly property string fontFamily: Typeface.family()
    readonly property string monoFamily: "IBM Plex Mono"

    function isNum(v) { return typeof v === "number" && isFinite(v) }
    function modeLabel(mode) { return mode === "hold" ? "Hold" : mode === "single" ? "Single Test" : "" }
    function pad2(n) { return (n < 10 ? "0" : "") + n }
    function fixed(v, decimals) {
        return isNum(v) ? v.toFixed(Math.max(0, Math.min(4, decimals))) : "—"
    }
    function alpha(c, a) { return Qt.rgba(c.r, c.g, c.b, a) }
    function smoothstep(e0, e1, x) {
        var k = Math.max(0, Math.min(1, (x - e0) / (e1 - e0)))
        return k * k * (3 - 2 * k)
    }
    function clock(ms, withSeconds) {
        if (!isFinite(ms))
            return "—"
        // Native Qt resolves America/New_York, including DST. A fake backend
        // without the formatter deliberately shows no time, never host-local.
        return typeof backend !== "undefined" && backend !== null && typeof backend.formatEasternClock === "function"
               ? backend.formatEasternClock(ms, withSeconds !== false) : "—"
    }
    function isoClock(iso) { return clock(Date.parse(iso), true) }
    function isoDateTime(iso) {
        var ms = Date.parse(iso)
        if (!isFinite(ms))
            return "—"
        return typeof backend !== "undefined" && backend !== null && typeof backend.formatEasternDateTime === "function"
               ? backend.formatEasternDateTime(iso) : "—"
    }
    function duration(seconds) {
        var s = Math.max(0, Math.floor(isNum(seconds) ? seconds : 0))
        return pad2(Math.floor(s / 3600)) + ":" + pad2(Math.floor(s / 60) % 60) + ":" + pad2(s % 60)
    }
    function mmss(seconds) {
        var s = Math.max(0, Math.ceil(isNum(seconds) ? seconds : 0))
        return pad2(Math.floor(s / 60)) + ":" + pad2(s % 60)
    }
}
