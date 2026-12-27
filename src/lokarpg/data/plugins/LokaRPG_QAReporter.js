/*:
 * @target MV MZ
 * @plugindesc Captures a screenshot + active dialogue/map context on hotkey (default F7) for LokaRPG QA reporting.
 * @author LokaRPG
 *
 * @param repoUrl
 * @text Repository URL
 * @desc GitHub repository URL used for the text-only Issue fallback on JoiPlay/browser.
 * @type string
 * @default https://github.com/isyanpcr/LokaRPG
 *
 * @param hotkey
 * @text Capture Hotkey
 * @desc Keyboard event.key value that triggers a QA report capture (default: F7).
 * @type string
 * @default F7
 *
 * @help LokaRPG_QAReporter.js
 * Press F7 during playtesting to capture the current frame and active message context.
 *
 * - On NW.js desktop: saves PNG + JSON directly into ./qa_reports/ using Node fs
 *   (no CORS requests, unaffected by Chromium Local Network Access prompts).
 * - On JoiPlay / browser: downloads the PNG locally and opens a text-only GitHub
 *   Issue tab (never embeds base64 image payloads in the URL).
 */

(function () {
    "use strict";

    var PLUGIN_NAME = "LokaRPG_QAReporter";
    var DEFAULT_REPO_URL = "https://github.com/isyanpcr/LokaRPG";
    var DEFAULT_HOTKEY = "F7";

    function isSafeGitHubRepoUrl(url) {
        if (!/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(url)) {
            return false;
        }
        var pathPart = url.slice("https://github.com/".length);
        var segs = pathPart.split("/");
        if (segs.length !== 2) {
            return false;
        }
        var owner = segs[0];
        var repo = segs[1];
        if (/^\.+$/.test(owner) || /^\.+$/.test(repo)) {
            return false;
        }
        if (owner.charAt(owner.length - 1) === "." || repo.charAt(repo.length - 1) === ".") {
            return false;
        }
        return true;
    }

    function loadParams() {
        if (typeof PluginManager === "undefined" || typeof PluginManager.parameters !== "function") {
            return { repoUrl: DEFAULT_REPO_URL, hotkey: DEFAULT_HOTKEY };
        }
        var raw = PluginManager.parameters(PLUGIN_NAME) || {};
        var candidateUrl = String(raw.repoUrl || DEFAULT_REPO_URL).trim().replace(/\/+$/, "");
        var normalizedUrl = candidateUrl.replace(/\.git$/i, "");
        var repoUrl = isSafeGitHubRepoUrl(candidateUrl) && isSafeGitHubRepoUrl(normalizedUrl)
            ? normalizedUrl
            : DEFAULT_REPO_URL;
        var hotkey = String(raw.hotkey || DEFAULT_HOTKEY).trim() || DEFAULT_HOTKEY;
        return { repoUrl: repoUrl, hotkey: hotkey };
    }

    function detectEngine() {
        if (typeof Utils !== "undefined" && Utils.RPGMAKER_NAME) {
            return String(Utils.RPGMAKER_NAME);
        }
        return "UNKNOWN";
    }

    function collectActiveContext() {
        var mapId = typeof $gameMap !== "undefined" && $gameMap ? $gameMap.mapId() : 0;
        var mapName = "";
        if (typeof $dataMapInfos !== "undefined" && $dataMapInfos && $dataMapInfos[mapId]) {
            mapName = String($dataMapInfos[mapId].name || "");
        }
        var eventId = 0;
        if (
            typeof $gameMap !== "undefined" &&
            $gameMap &&
            $gameMap._interpreter &&
            typeof $gameMap._interpreter.eventId === "function"
        ) {
            eventId = $gameMap._interpreter.eventId() || 0;
        }
        var speaker = "";
        var texts = [];
        if (typeof $gameMessage !== "undefined" && $gameMessage) {
            if (typeof $gameMessage.speakerName === "function") {
                speaker = String($gameMessage.speakerName() || "");
            }
            if (Array.isArray($gameMessage._texts)) {
                texts = $gameMessage._texts.map(function (line) {
                    return String(line);
                });
            }
        }
        return {
            timestamp: new Date().toISOString(),
            engine: detectEngine(),
            mapId: mapId,
            mapName: mapName,
            eventId: eventId,
            speaker: speaker,
            texts: texts
        };
    }

    function capturePngDataUrl() {
        if (typeof SceneManager === "undefined" || typeof SceneManager.snap !== "function") {
            return null;
        }
        var snap = null;
        try {
            snap = SceneManager.snap();
            if (!snap || !snap.canvas || typeof snap.canvas.toDataURL !== "function") {
                return null;
            }
            return snap.canvas.toDataURL("image/png");
        } finally {
            if (snap && typeof snap.destroy === "function") {
                snap.destroy();
            }
        }
    }

    function timestampSlug() {
        return new Date().toISOString().replace(/[:.]/g, "-");
    }

    function ensureDirSync(fs, path, dirPath) {
        var resolved = path.resolve(dirPath);
        if (fs.existsSync(resolved)) {
            return;
        }
        var parts = resolved.split(path.sep);
        var current = path.isAbsolute(resolved) ? (parts[0] || path.sep) : "";
        var startIdx = path.isAbsolute(resolved) ? 1 : 0;
        for (var i = startIdx; i < parts.length; i++) {
            if (!parts[i]) {
                continue;
            }
            current = current ? path.join(current, parts[i]) : parts[i];
            if (!fs.existsSync(current)) {
                try {
                    fs.mkdirSync(current);
                } catch (err) {
                    if (!err || err.code !== "EEXIST") {
                        throw err;
                    }
                }
            }
        }
    }

    function resolveNwjsBaseDir(path) {
        if (
            typeof process !== "undefined" &&
            process.mainModule &&
            process.mainModule.filename
        ) {
            return path.dirname(process.mainModule.filename);
        }
        if (typeof process !== "undefined" && process.execPath) {
            return path.dirname(process.execPath);
        }
        return process.cwd();
    }

    function cloneMetadataWithScreenshot(context, screenshotName) {
        var out = {};
        for (var k in context) {
            if (Object.prototype.hasOwnProperty.call(context, k)) {
                out[k] = context[k];
            }
        }
        out.screenshot = screenshotName;
        return out;
    }

    function decodeBase64Buffer(payload) {
        if (typeof Buffer !== "undefined" && typeof Buffer.from === "function") {
            return Buffer.from(payload, "base64");
        }
        return new Buffer(payload, "base64");
    }

    function saveViaNwjs(dataUrl, context) {
        var fs = require("fs");
        var path = require("path");
        var baseDir = resolveNwjsBaseDir(path);
        var outDir = path.join(baseDir, "qa_reports");
        ensureDirSync(fs, path, outDir);

        var slug = timestampSlug();
        var baseName = "qa_" + slug;
        var pngPath = path.join(outDir, baseName + ".png");
        var jsonPath = path.join(outDir, baseName + ".json");

        var base64Prefix = "data:image/png;base64,";
        var base64Payload = dataUrl.indexOf(base64Prefix) === 0
            ? dataUrl.slice(base64Prefix.length)
            : dataUrl;
        fs.writeFileSync(pngPath, decodeBase64Buffer(base64Payload));

        var metadata = cloneMetadataWithScreenshot(context, baseName + ".png");
        fs.writeFileSync(jsonPath, JSON.stringify(metadata, null, 2), "utf8");
        return { pngPath: pngPath, jsonPath: jsonPath };
    }

    function triggerBrowserDownload(dataUrl, filename) {
        if (typeof document === "undefined" || !document.createElement) {
            return;
        }
        var link = document.createElement("a");
        link.href = dataUrl;
        link.download = filename;
        link.rel = "noopener";
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
    }

    function buildTextOnlyIssueUrl(repoUrl, context, filename) {
        var mapLabel = context.mapName || "Unnamed";
        var title = "[QA] Map " + context.mapId + " (" + mapLabel + ") Event " + context.eventId;
        var dialogueLines = context.texts.length ? context.texts : ["(no active text)"];
        var lines = [
            "### QA Report Context",
            "- Engine: " + context.engine,
            "- Timestamp: " + context.timestamp,
            "- Map: " + context.mapId + " (" + mapLabel + ")",
            "- Event ID: " + context.eventId,
            "- Speaker: " + (context.speaker || "(none)"),
            "",
            "### Active Dialogue"
        ].concat(dialogueLines, [
            "",
            "### Screenshot",
            "Attach downloaded local screenshot: " + filename
        ]);
        var query =
            "title=" + encodeURIComponent(title) +
            "&body=" + encodeURIComponent(lines.join("\n"));
        return repoUrl + "/issues/new?" + query;
    }

    function runCapture() {
        try {
            var params = loadParams();
            var context = collectActiveContext();
            var dataUrl = capturePngDataUrl();
            if (!dataUrl) {
                return;
            }

            if (typeof Utils !== "undefined" && typeof Utils.isNwjs === "function" && Utils.isNwjs()) {
                saveViaNwjs(dataUrl, context);
                return;
            }

            var filename = "qa_" + timestampSlug() + ".png";
            triggerBrowserDownload(dataUrl, filename);
            var issueUrl = buildTextOnlyIssueUrl(params.repoUrl, context, filename);
            if (typeof window !== "undefined" && typeof window.open === "function") {
                window.open(issueUrl, "_blank", "noopener,noreferrer");
            }
        } catch (err) {
            if (typeof console !== "undefined" && console.error) {
                console.error("[" + PLUGIN_NAME + "] Failed to capture QA report:", err);
            }
        }
    }

    function onKeyDown(event) {
        if (!event || event.repeat) {
            return;
        }
        var params = loadParams();
        var key = String(event.key ? event.key : "");
        var target = params.hotkey;
        var isDefaultF7 = target.toUpperCase() === "F7" && event.keyCode === 118;
        if (key.toUpperCase() === target.toUpperCase() || isDefaultF7) {
            runCapture();
        }
    }

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
        document.addEventListener("keydown", onKeyDown);
    }
})();
