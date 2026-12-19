.pragma library

// Presentation only. Preserve the original warning and every diagnostic byte.
function present(raw, prefix) {
    var text = typeof raw === "string" ? raw.trim() : ""
    var message = text
    var marker = text.lastIndexOf(" [OBS-RAW1 ")
    if (marker >= 0 && text.charAt(text.length - 1) === "]")
        message = text.substring(0, marker).trim()

    var summaries = {
        "Response is unconfirmed; collecting output response": "Observing output response",
        "Collecting synchronized temperature and humidity data": "Collecting paired sensor readings",
        "Heating prediction unconfirmed; using ordinary feedback": "Using feedback while checking prediction",
        "Drying model unconfirmed; using measured feedback": "Using measured drying feedback",
        "Mist prediction unconfirmed; observing ordinary corrections": "Observing humidifying response"
    }
    // A diagnostic suffix alone never makes a warning informational. Only
    // these exact, pair-owned observation messages receive neutral styling.
    var advisory = (prefix === "Temperature" || prefix === "Humidity")
            && Object.prototype.hasOwnProperty.call(summaries, message)
    var summary = advisory ? summaries[message] : message
    // Keep the caution colour and the original diagnostic in Details.
    if (prefix === "Humidity" && message === "Collecting paired temperature history before unconfirmed mist correction")
        summary = "Checking both temperature probes before adding mist"
    return { text: text, prefix: prefix, message: message, advisory: advisory,
             line: prefix ? prefix + " · " + summary : summary,
             detail: prefix ? prefix + " · " + text : text }
}
