import QtQuick

// Soft layered depth for a card. Declare as a child of the card; z: -1
// renders it beneath its parent, so no effect pass is needed.
Item {
    property real radius: 10
    property real strength: 1

    anchors.fill: parent
    z: -1

    Rectangle {
        anchors.fill: parent
        anchors.topMargin: 6
        anchors.bottomMargin: -8
        anchors.leftMargin: 4
        anchors.rightMargin: 4
        radius: parent.radius + 6
        color: Qt.rgba(0.07, 0.09, 0.14, 0.035 * parent.strength)
    }
    Rectangle {
        anchors.fill: parent
        anchors.topMargin: 2
        anchors.bottomMargin: -3
        anchors.leftMargin: 1
        anchors.rightMargin: 1
        radius: parent.radius + 2
        color: Qt.rgba(0.07, 0.09, 0.14, 0.045 * parent.strength)
    }
    Rectangle {
        anchors.fill: parent
        anchors.bottomMargin: -1
        radius: parent.radius + 1
        color: Qt.rgba(0.07, 0.09, 0.14, 0.05 * parent.strength)
    }
}
