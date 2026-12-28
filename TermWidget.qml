import QtQuick
import Quickshell.Io
import qs.sdk

Widget {
    id: root

    property string widgetId: ""
    property string command: ""
    property int columns: 80
    property int rows: 24

    property string status: "idle"
    property string errorCode: ""
    property string errorDetail: ""
    property var runner: null

    // The screen grid, flat: index = row * columns + column
    property var chars: []
    property var fgs: []
    property var bgs: []
    property var attrs: []

    minWidth: 120
    minHeight: 70
    maxWidth: 2000
    maxHeight: 1200

    readonly property var palette: plugin ? plugin.theme : null
    readonly property string fontFamily: palette && palette.fontFamily ? palette.fontFamily : "monospace"
    readonly property bool allowed: plugin !== null && plugin.permissions.has("exec")
    readonly property string trimmed: command.trim()
    readonly property bool wantRun: visible && !previewMode && !editing && allowed && trimmed !== ""
    readonly property bool placeholder: previewMode || trimmed === "" || !allowed || status === "error"
    readonly property bool canRestart: status === "error" && !previewMode && !editing && allowed && trimmed !== ""
    readonly property var ansiNames: [
        "crust", "red", "green", "yellow", "blue", "mauve", "teal", "subtext1",
        "overlay0", "red", "green", "yellow", "sapphire", "pink", "teal", "text"
    ]
    readonly property string themeSignature: palette
        ? [palette.text, palette.surface0, palette.subtext0, palette.crust, palette.red, palette.green,
           palette.yellow, palette.blue, palette.mauve, palette.teal, palette.sapphire, palette.pink,
           palette.subtext1, palette.overlay0].join("|")
        : ""

    // -- lifecycle --

    Component.onCompleted: {
        root.resetGrid();
        if (root.wantRun) restartTimer.restart();
    }

    onCommandChanged: root.scheduleRestart()
    onColumnsChanged: root.scheduleRestart()
    onRowsChanged: root.scheduleRestart()
    onWantRunChanged: {
        if (root.wantRun) {
            restartTimer.restart();
        } else {
            restartTimer.stop();
            root.stopProcess();
        }
    }
    onThemeSignatureChanged: root.rebuildAll()

    function scheduleRestart() {
        root.status = "idle";
        root.errorCode = "";
        root.errorDetail = "";
        restartTimer.restart();
    }

    function restart() {
        root.stopProcess();
        root.status = "idle";
        root.errorCode = "";
        root.errorDetail = "";
        root.resetGrid();
        if (root.wantRun) root.startProcess();
    }

    function startProcess() {
        if (root.runner || !root.wantRun || !root.plugin) return;
        root.runner = runnerComponent.createObject(root);
        if (root.runner) root.runner.running = true;
    }

    function stopProcess() {
        if (!root.runner) return;
        const old = root.runner;
        root.runner = null;
        old.running = false;
    }

    Timer {
        id: restartTimer
        interval: 40
        onTriggered: root.restart()
    }

    Component {
        id: runnerComponent

        Process {
            id: runner

            command: [
                "python3", "-I",
                root.plugin ? root.plugin.path + "/term_ascii.py" : "",
                String(root.columns), String(root.rows), root.command
            ]
            stdout: SplitParser {
                onRead: line => {
                    if (root.runner === runner) root.consume(line);
                }
            }
            stderr: SplitParser {
                onRead: line => {
                    if (root.plugin && line !== "") root.plugin.log.warn("term_ascii: " + line);
                }
            }
            onExited: (exitCode, exitStatus) => {
                const current = root.runner === runner;
                if (current) root.runner = null;
                runner.destroy();
                if (!current) return;
                if (root.status === "error" || root.status === "done" || !root.wantRun) return;
                root.status = "error";
                root.errorCode = exitCode === 127 ? "no_python" : "driver";
                root.errorDetail = exitCode === 0 ? "" : "exit " + exitCode;
            }
        }
    }

    // -- grid --

    function resetGrid() {
        root.chars = [];
        rowsModel.clear();
        root.ensureGrid();
    }

    function ensureGrid() {
        const cols = Math.max(1, root.columns);
        const rws = Math.max(1, root.rows);
        if (root.chars.length !== cols * rws || rowsModel.count !== rws) {
            root.chars = new Array(cols * rws).fill(" ");
            root.fgs = new Array(cols * rws).fill(-1);
            root.bgs = new Array(cols * rws).fill(-1);
            root.attrs = new Array(cols * rws).fill(0);
            rowsModel.clear();
            for (let r = 0; r < rws; r++) rowsModel.append({ "html": "" });
        }
    }

    function clearCells() {
        root.ensureGrid();
        for (let i = 0; i < root.chars.length; i++) {
            root.chars[i] = " ";
            root.fgs[i] = -1;
            root.bgs[i] = -1;
            root.attrs[i] = 0;
        }
        for (let r = 0; r < rowsModel.count; r++) rowsModel.setProperty(r, "html", "");
    }

    function rebuildAll() {
        if (rowsModel.count !== Math.max(1, root.rows)) return;
        for (let r = 0; r < rowsModel.count; r++) root.rebuildRow(r);
    }

    function consume(line) {
        if (line === "") return;
        let message;
        try {
            message = JSON.parse(line);
        } catch (error) {
            return;
        }
        if (message.t === "frame") {
            root.ensureGrid();
            const dirty = {};
            for (let i = 0; i < message.cells.length; i++) {
                const cell = message.cells[i];
                const idx = cell[0];
                if (idx < 0 || idx >= root.chars.length) continue;
                root.chars[idx] = cell[1];
                root.fgs[idx] = cell[2];
                root.bgs[idx] = cell[3];
                root.attrs[idx] = cell[4];
                dirty[Math.floor(idx / root.columns)] = true;
            }
            for (const key in dirty) root.rebuildRow(Number(key));
            if (root.status !== "error") root.status = "running";
        } else if (message.t === "reset") {
            root.clearCells();
        } else if (message.t === "done") {
            root.status = "done";
        } else if (message.t === "error") {
            root.status = "error";
            root.errorCode = message.code || "failed";
            root.errorDetail = message.detail || "";
        }
    }

    // -- colours and HTML --

    function paletteColor(index) {
        if (!root.palette) return "#ffffff";
        const name = root.ansiNames[index] || "text";
        return root.palette[name] || root.palette.text || "#ffffff";
    }

    function hexColor(value) {
        return ("000000" + (value & 0xffffff).toString(16)).slice(-6);
    }

    function styleFor(fg, bg, attr) {
        const bold = (attr & 1) !== 0;
        let fgColor;
        if (fg === -1) fgColor = root.palette && root.palette.text ? root.palette.text : "#ffffff";
        else if (fg <= 15) fgColor = root.paletteColor(bold && fg < 8 ? fg + 8 : fg);
        else fgColor = "#" + root.hexColor(fg);
        let bgColor = "";
        if (bg !== -1) bgColor = bg <= 15 ? root.paletteColor(bg) : "#" + root.hexColor(bg);
        if ((attr & 16) !== 0) {
            const oldFg = fgColor;
            fgColor = bg === -1 ? (root.palette && root.palette.surface0 ? root.palette.surface0 : "#000000") : bgColor;
            bgColor = oldFg;
        }
        let open = '<span style="color:' + fgColor;
        if (bgColor !== "") open += ";background-color:" + bgColor;
        open += '">';
        let close = "</span>";
        if (bold) { open += "<b>"; close = "</b>" + close; }
        if ((attr & 4) !== 0) { open += "<i>"; close = "</i>" + close; }
        if ((attr & 8) !== 0) { open += "<u>"; close = "</u>" + close; }
        if ((attr & 32) !== 0) { open += "<s>"; close = "</s>" + close; }
        return { "open": open, "close": close };
    }

    function escapeChar(ch) {
        if (ch === " ") return "&#160;";
        return String(ch).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
    }

    function rebuildRow(row) {
        if (row < 0 || row >= rowsModel.count) return;
        const cols = Math.max(1, root.columns);
        const base = row * cols;
        let last = -1;
        for (let c = cols - 1; c >= 0; c--) {
            const i = base + c;
            if (root.chars[i] !== " " || root.fgs[i] !== -1 || root.bgs[i] !== -1 || root.attrs[i] !== 0) {
                last = c;
                break;
            }
        }
        if (last < 0) {
            rowsModel.setProperty(row, "html", "");
            return;
        }
        let html = "";
        let run = "";
        let current = null;
        for (let c = 0; c <= last; c++) {
            const i = base + c;
            const raw = root.chars[i];
            if (raw === "") continue;
            const attr = root.attrs[i];
            const style = root.styleFor(root.fgs[i], root.bgs[i], attr);
            if (current === null || style.open !== current.open) {
                if (current !== null && run !== "") html += current.open + run + current.close;
                current = style;
                run = "";
            }
            run += root.escapeChar((attr & 64) !== 0 ? " " : raw);
        }
        if (current !== null && run !== "") html += current.open + run + current.close;
        rowsModel.setProperty(row, "html", html);
    }

    function titleText() {
        if (!root.plugin) return "";
        if (root.previewMode) return root.plugin.t("name", "Terminal ASCII");
        if (!root.allowed) return root.plugin.t("err_no_permission", "Running programs is switched off for this plugin in Settings → Plugins");
        if (root.trimmed === "" && root.status !== "error") return root.plugin.t("hint", "Set a command in the widget settings");
        if (root.status === "error") {
            return root.plugin.t("err_" + root.errorCode, root.errorCode === "static" ? "This is not an animation" : "The command failed");
        }
        return "";
    }

    function subtitleText() {
        if (!root.plugin || root.previewMode || root.status !== "error") return "";
        if (root.errorDetail !== "") return root.errorDetail;
        if (root.errorCode === "static") return root.plugin.t("err_static_desc", "The command ended without changing the screen over time");
        return "";
    }

    // -- font and rendering --

    TextMetrics {
        id: probe
        font.family: root.fontFamily
        font.pixelSize: 100
        text: "MMMMMMMMMM"
    }

    readonly property real advanceRatio: probe.advanceWidth > 0 ? probe.advanceWidth / 1000 : 0.6
    readonly property real heightRatio: probe.height > 0 ? probe.height / 100 : 1.2
    readonly property real fontPx: {
        const cols = Math.max(1, root.columns);
        const rws = Math.max(1, root.rows);
        if (root.width <= 0 || root.height <= 0) return 10;
        return Math.max(1, Math.floor(Math.min(root.width / cols / root.advanceRatio, root.height / rws / root.heightRatio)));
    }
    readonly property real cellW: root.fontPx * root.advanceRatio
    readonly property real cellH: root.fontPx * root.heightRatio
    readonly property real gridX: (root.width - root.columns * root.cellW) / 2
    readonly property real gridY: (root.height - root.rows * root.cellH) / 2

    PluginCard {
        anchors.fill: parent
    }

    Item {
        anchors.fill: parent
        visible: !root.placeholder

        Repeater {
            model: rowsModel

            delegate: Text {
                x: root.gridX
                y: root.gridY + index * root.cellH
                font.family: root.fontFamily
                font.pixelSize: root.fontPx
                textFormat: Text.RichText
                text: model.html
                wrapMode: Text.NoWrap
                clip: false
            }
        }
    }

    Item {
        anchors.fill: parent
        visible: root.placeholder

        Column {
            anchors.centerIn: parent
            width: Math.min(parent.width - 24, 480)
            spacing: 6

            PluginIcon {
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.status === "error" ? "󰅚" : "󰆍"
                font.pixelSize: Math.min(40, root.height * 0.22)
            }

            PluginText {
                anchors.horizontalCenter: parent.horizontalCenter
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                text: root.titleText()
            }

            PluginText {
                anchors.horizontalCenter: parent.horizontalCenter
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                visible: text !== ""
                opacity: 0.75
                text: root.subtitleText()
            }

            PluginText {
                anchors.horizontalCenter: parent.horizontalCenter
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                wrapMode: Text.Wrap
                visible: root.canRestart
                opacity: 0.6
                text: root.plugin ? root.plugin.t("click_restart", "Click to run it again") : ""
            }
        }
    }

    MouseArea {
        anchors.fill: parent
        enabled: root.canRestart
        cursorShape: Qt.PointingHandCursor
        onClicked: root.restart()
    }

    ListModel {
        id: rowsModel
    }
}
