import QtQuick
import QtQuick.Controls.Basic

// Feedback source for the next run. Classic: each output follows its own
// channel sensor. Software: both outputs of a pair follow the pair average.
// Control and safety are identical; only the feedback differs. Emits
// picked(key); the owner holds the value and decides when it is locked.
// Picking never writes anything or restarts a run.
FocusScope {
    id: source

    property string value: "software"   // anything else (e.g. a legacy run) shows no selection
    property bool locked: false
    signal picked(string value)
    readonly property Theme theme: Theme {}
    readonly property var options: [
        { key: "classic", label: "Classic", joined: false,
          tip: "Each output follows its own sensor\nHeating CH2 · Cooling CH1 · Humidifying CH4 · Drying CH3",
          spoken: "each output follows its own channel sensor" },
        { key: "software", label: "Software", joined: true,
          tip: "Both outputs follow the pair average\nTemperature (CH1 + CH2) / 2 · Humidity (CH3 + CH4) / 2",
          spoken: "both outputs follow the pair average" }
    ]
    readonly property int selectedIndex: value === "classic" ? 0 : value === "software" ? 1 : -1
    readonly property real inset: 2

    function pickIndex(i) {
        if (!locked && i >= 0 && i < options.length && i !== selectedIndex)
            picked(options[i].key)
    }

    implicitWidth: 260
    implicitHeight: 28
    activeFocusOnTab: true

    Accessible.role: Accessible.Grouping
    Accessible.name: "Control feedback"
    Accessible.description: (selectedIndex >= 0 ? options[selectedIndex].label + ", " + options[selectedIndex].spoken + ". " : "")
                            + (locked ? "Locked" : "Same control and safety limits either way")

    Keys.onLeftPressed: pickIndex(Math.max(0, selectedIndex - 1))
    Keys.onRightPressed: pickIndex(selectedIndex < 0 ? 1 : selectedIndex + 1)

    Label {
        id: caption
        anchors.left: parent.left
        anchors.verticalCenter: parent.verticalCenter
        text: "FEEDBACK"
        color: source.theme.textMuted
        font.pixelSize: 11
        font.weight: Font.DemiBold
        font.letterSpacing: 1.3
        HoverHandler { id: captionHover }
        ToolTip.visible: captionHover.hovered
        ToolTip.delay: 500
        ToolTip.text: "The reading the outputs follow. Both use the same control and safety limits;\n"
                      + "the readings above stay pair averages. "
                      + (source.locked ? "Locked while a run is active." : "Choose before Start.")
    }

    Item {
        id: track
        anchors.left: caption.right
        anchors.leftMargin: 12
        anchors.right: parent.right
        height: parent.height
        readonly property real segmentWidth: (width - 2 * source.inset) / source.options.length

        Rectangle {
            anchors.fill: parent
            radius: height / 2
            color: Qt.rgba(0.07, 0.07, 0.10, 0.06)
        }
        Rectangle {
            anchors.fill: parent
            anchors.margins: -3
            radius: height / 2
            color: "transparent"
            border.width: 2
            border.color: Qt.rgba(0.04, 0.42, 0.96, 0.55)
            visible: source.activeFocus
        }
        // Sliding thumb marks the chosen source.
        Rectangle {
            id: thumb
            x: source.inset + Math.max(0, source.selectedIndex) * track.segmentWidth
            y: source.inset
            width: track.segmentWidth
            height: track.height - 2 * source.inset
            radius: height / 2
            color: source.theme.surface
            opacity: source.selectedIndex >= 0 ? 1 : 0
            Behavior on x { NumberAnimation { duration: 280; easing.type: Easing.OutQuint } }
            Behavior on opacity { NumberAnimation { duration: source.theme.motion } }

            SoftShadow { radius: thumb.radius; strength: 1.2 }
        }

        Row {
            x: source.inset
            y: source.inset
            Repeater {
                model: source.options
                AbstractButton {
                    id: segment
                    required property var modelData
                    required property int index
                    readonly property bool selected: source.selectedIndex === index
                    readonly property color tone: selected || (hovered && !source.locked) ? source.theme.text : source.theme.textMuted
                    width: track.segmentWidth
                    height: track.height - 2 * source.inset
                    hoverEnabled: true
                    focusPolicy: Qt.NoFocus
                    enabled: !source.locked || selected
                    Accessible.role: Accessible.RadioButton
                    Accessible.name: modelData.label
                    Accessible.description: modelData.spoken
                    Accessible.checked: selected
                    onClicked: source.pickIndex(index)
                    ToolTip.visible: hovered
                    ToolTip.delay: 500
                    ToolTip.text: modelData.tip

                    contentItem: Item {
                        opacity: source.locked && !segment.selected ? 0.4 : 1
                        Behavior on opacity { NumberAnimation { duration: source.theme.motion } }
                        Row {
                            anchors.centerIn: parent
                            spacing: 6
                            // Two sensors: apart (each its own) or joined (their average).
                            Item {
                                width: 17
                                height: 6
                                anchors.verticalCenter: parent.verticalCenter
                                Rectangle {
                                    visible: segment.modelData.joined
                                    x: 4; y: 2.4
                                    width: 9; height: 1.2
                                    color: segment.tone
                                }
                                Repeater {
                                    model: 2
                                    Rectangle {
                                        required property int index
                                        x: index * 12
                                        y: 0.5
                                        width: 5; height: 5; radius: 2.5
                                        color: segment.tone
                                    }
                                }
                            }
                            Text {
                                text: segment.modelData.label
                                anchors.verticalCenter: parent.verticalCenter
                                font.family: source.theme.fontFamily
                                font.pixelSize: 12
                                font.weight: segment.selected ? Font.DemiBold : Font.Normal
                                color: segment.tone
                                Behavior on color { ColorAnimation { duration: source.theme.motionFast } }
                            }
                        }
                    }
                    background: Item {}
                }
            }
        }
    }
}
