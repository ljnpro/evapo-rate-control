import QtQuick
import QtQuick.Controls.Basic
import QtQuick.Layouts

// Inline numeric target: a caption and an editable value on one line, with a
// hairline that becomes the focus colour while editing. `dirty` marks user
// edits so state updates never overwrite what the operator is typing.
// Blank means the group is off.
ColumnLayout {
    id: field

    property string label                   // group name (lookup, accessibility)
    property string caption: "Target"
    property string unit
    property string accessibleName: label
    property string errorText
    property string note
    property bool modified: false
    property bool readOnly: false
    property bool dirty: false
    property real valueSize: 22
    property alias text: input.text
    readonly property bool editing: input.activeFocus
    readonly property Theme theme: Theme {}

    spacing: 3

    // One click target for the whole line - caption, gap, well, unit and
    // hairline - so a single click always edits this field. The text input
    // sits on top and keeps its own cursor placement and drag selection.
    Item {
        Layout.fillWidth: true
        implicitWidth: line.implicitWidth
        implicitHeight: line.implicitHeight

        MouseArea {
            anchors.fill: parent
            cursorShape: field.readOnly ? Qt.ArrowCursor : Qt.IBeamCursor
            onPressed: {
                input.forceActiveFocus(Qt.MouseFocusReason)
                input.cursorPosition = input.length
            }
        }

        RowLayout {
            id: line
            anchors.fill: parent
            spacing: 10

            Label {
                Layout.alignment: Qt.AlignBaseline
                text: field.caption
                color: field.theme.textMuted
                font.pixelSize: 13
            }
            Rectangle {
                Layout.alignment: Qt.AlignVCenter
                implicitWidth: 6
                implicitHeight: 6
                radius: 3
                color: field.theme.focus
                opacity: field.modified ? 1 : 0
                Behavior on opacity { NumberAnimation { duration: field.theme.motion } }
            }
            Item { Layout.fillWidth: true }

            Item {
                id: well
                Layout.preferredWidth: Math.round(field.valueSize * 5.6)
                Layout.preferredHeight: Math.round(field.valueSize * 1.75)
                readonly property bool hot: input.activeFocus || hover.hovered

                HoverHandler { id: hover; cursorShape: field.readOnly ? Qt.ArrowCursor : Qt.IBeamCursor }

                TextField {
                    id: input
                    anchors.left: parent.left
                    anchors.right: unitLabel.left
                    anchors.rightMargin: 6
                    anchors.top: parent.top
                    anchors.bottom: parent.bottom
                    readOnly: field.readOnly
                    background: null
                    padding: 0
                    horizontalAlignment: TextInput.AlignRight
                    verticalAlignment: TextInput.AlignVCenter
                    placeholderText: "Off"
                    placeholderTextColor: field.theme.textFaint
                    font.family: field.theme.fontFamily
                    font.pixelSize: field.valueSize
                    font.weight: Font.Normal
                    font.letterSpacing: -0.3
                    color: field.readOnly ? field.theme.textMuted : field.theme.text
                    selectByMouse: true
                    inputMethodHints: Qt.ImhFormattedNumbersOnly
                    validator: RegularExpressionValidator { regularExpression: /^-?\d{0,4}([.,]\d{0,3})?$/ }
                    Accessible.name: field.accessibleName
                    Accessible.description: field.errorText || field.note
                    onTextEdited: field.dirty = true
                }
                Label {
                    id: unitLabel
                    anchors.right: parent.right
                    anchors.baseline: input.baseline
                    text: field.unit
                    color: field.theme.textFaint
                    font.pixelSize: Math.round(field.valueSize * 0.6)
                }
                // Hairline: hover darkens it, editing turns it blue, errors red.
                Rectangle {
                    anchors.bottom: parent.bottom
                    width: parent.width
                    height: input.activeFocus || field.errorText ? 2 : 1
                    radius: 1
                    color: field.errorText ? field.theme.danger
                         : input.activeFocus ? field.theme.focus
                         : well.hot ? field.theme.borderStrong : field.theme.border
                    Behavior on color { ColorAnimation { duration: field.theme.motionFast } }
                }
            }
        }
    }

    Label {
        Layout.fillWidth: true
        horizontalAlignment: Text.AlignRight
        text: field.errorText || field.note || " "
        color: field.errorText ? field.theme.danger : field.theme.textMuted
        font.pixelSize: 11
        elide: Text.ElideLeft
    }
}
