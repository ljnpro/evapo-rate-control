import QtQuick
import QtQuick.Controls.Basic

// Capsule segmented control with a sliding thumb. Emits picked(key); the
// owner holds the value. `locked` freezes the choice (e.g. while recording).
FocusScope {
    id: selector

    property string mode: options.length ? options[0].key : ""
    property var options: [{ key: "single", label: "Single Test" }, { key: "hold", label: "Hold" }]
    property bool locked: false
    property bool compact: false
    property string accessibleName: "Control mode"
    signal picked(string mode)
    readonly property Theme theme: Theme {}
    readonly property int count: Math.max(1, options.length)
    readonly property int selectedIndex: {
        for (var i = 0; i < options.length; ++i) {
            if (options[i].key === mode)
                return i
        }
        return 0
    }
    readonly property real inset: compact ? 2 : 3
    readonly property real segmentWidth: (width - 2 * inset) / count

    function pickIndex(i) {
        if (!locked && i >= 0 && i < options.length && i !== selectedIndex)
            picked(options[i].key)
    }

    implicitWidth: compact ? 148 : 240
    implicitHeight: compact ? 30 : 38
    activeFocusOnTab: true

    Accessible.role: Accessible.Grouping
    Accessible.name: accessibleName
    Accessible.description: locked ? "Locked" : ""

    Keys.onLeftPressed: pickIndex(selectedIndex - 1)
    Keys.onRightPressed: pickIndex(selectedIndex + 1)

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
        visible: selector.activeFocus
    }

    // Sliding thumb marks the active option.
    Rectangle {
        id: thumb
        x: selector.inset + selector.selectedIndex * selector.segmentWidth
        y: selector.inset
        width: selector.segmentWidth
        height: selector.height - 2 * selector.inset
        radius: height / 2
        color: selector.theme.surface
        Behavior on x { NumberAnimation { duration: 280; easing.type: Easing.OutQuint } }

        SoftShadow { radius: thumb.radius; strength: 1.2 }
    }

    Row {
        x: selector.inset
        y: selector.inset
        Repeater {
            model: selector.options
            AbstractButton {
                id: segment
                required property var modelData
                required property int index
                readonly property bool selected: selector.selectedIndex === index
                width: selector.segmentWidth
                height: selector.height - 2 * selector.inset
                hoverEnabled: true
                focusPolicy: Qt.NoFocus
                enabled: !selector.locked || selected
                Accessible.role: Accessible.RadioButton
                Accessible.name: modelData.label
                Accessible.checked: selected
                onClicked: selector.pickIndex(index)

                contentItem: Text {
                    text: segment.modelData.label
                    horizontalAlignment: Text.AlignHCenter
                    verticalAlignment: Text.AlignVCenter
                    font.family: selector.theme.fontFamily
                    font.pixelSize: selector.compact ? 12 : 13
                    font.weight: segment.selected ? Font.DemiBold : Font.Normal
                    color: segment.selected || (segment.hovered && !selector.locked) ? selector.theme.text : selector.theme.textMuted
                    opacity: selector.locked && !segment.selected ? 0.4 : 1
                    Behavior on color { ColorAnimation { duration: selector.theme.motionFast } }
                    Behavior on opacity { NumberAnimation { duration: selector.theme.motion } }
                }
                background: Item {}
            }
        }
    }
}
