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

(() => {
    "use strict";

    const PLUGIN_NAME = "LokaRPG_QAReporter";
    const DEFAULT_REPO_URL = "https://github.com/isyanpcr/LokaRPG";
    const DEFAULT_HOTKEY = "F7";

    function loadParams() {
        if (typeof PluginManager === "undefined" || typeof PluginManager.parameters !== "function") {
            return { repoUrl: DEFAULT_REPO_URL, hotkey: DEFAULT_HOTKEY };
        }
        const raw = PluginManager.parameters(PLUGIN_NAME) || {};
        const repoUrl = String(raw.repoUrl || DEFAULT_REPO_URL).replace(/\/+$/, "");
        const hotkey = String(raw.hotkey || DEFAULT_HOTKEY).trim() || DEFAULT_HOTKEY;
        return { repoUrl, hotkey };
    }

    function detectEngine() {
        if (typeof Utils !== "undefined" && Utils.RPGMAKER_NAME) {
            return String(Utils.RPGMAKER_NAME);
        }
        return "UNKNOWN";
    }

    function collectActiveContext() {
        const mapId = typeof $gameMap !== "undefined" && $gameMap ? $gameMap.mapId() : 0;
        let mapName = "";
        if (typeof $dataMapInfos !== "undefined" && $dataMapInfos && $dataMapInfos[mapId]) {
            mapName = String($dataMapInfos[mapId].name || "");
        }
        let eventId = 0;
        if (
            typeof $gameMap !== "undefined" &&
            $gameMap &&
            $gameMap._interpreter &&
            typeof $gameMap._interpreter.eventId === "function"
        ) {
            eventId = $gameMap._interpreter.eventId() || 0;
        }
        let speaker = "";
        let texts = [];
        if (typeof $gameMessage !== "undefined" && $gameMessage) {
            if (typeof $gameMessage.speakerName === "function") {
                speaker = String($gameMessage.speakerName() || "");
            }
            if (Array.isArray($gameMessage._texts)) {
                texts = $gameMessage._texts.map((line) => String(line));
            }
        }
        return {
            timestamp: new Date().toISOString(),
            engine: detectEngine(),
            mapId,
            mapName,
            eventId,
            speaker,
            texts,
        };
    }

    function capturePngDataUrl() {
        if (typeof SceneManager === "undefined" || typeof SceneManager.snap !== "function") {
            return null;
        }
        const snap = SceneManager.snap();
        if (!snap || !snap.canvas || typeof snap.canvas.toDataURL !== "function") {
            return null;
        }
        return snap.canvas.toDataURL("image/png");
    }

    function timestampSlug() {
        return new Date().toISOString().replace(/[:.]/g, "-");
    }

    function saveViaNwjs(dataUrl, context) {
        const fs = require("fs");
        const path = require("path");
        const outDir = path.join(process.cwd(), "qa_reports");
        fs.mkdirSync(outDir, { recursive: true });

        const slug = timestampSlug();
        const baseName = `qa_${slug}`;
        const pngPath = path.join(outDir, `${baseName}.png`);
        const jsonPath = path.join(outDir, `${baseName}.json`);

        const base64Prefix = "data:image/png;base64,";
        const base64Payload = dataUrl.startsWith(base64Prefix)
            ? dataUrl.slice(base64Prefix.length)
            : dataUrl;
        fs.writeFileSync(pngPath, Buffer.from(base64Payload, "base64"));

        const metadata = Object.assign({}, context, { screenshot: `${baseName}.png` });
        fs.writeFileSync(jsonPath, JSON.stringify(metadata, null, 2), "utf8");
        return { pngPath, jsonPath };
    }

    function triggerBrowserDownload(dataUrl, filename) {
        if (typeof document === "undefined" || !document.createElement) {
            return;
        }
        const link = document.createElement("a");
        link.href = dataUrl;
        link.download = filename;
        link.rel = "noopener";
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
    }

    function buildTextOnlyIssueUrl(repoUrl, context, filename) {
        const title = `[QA] Map ${context.mapId} (${context.mapName || "Unnamed"}) Event ${context.eventId}`;
        const lines = [
            "### QA Report Context",
            `- Engine: ${context.engine}`,
            `- Timestamp: ${context.timestamp}`,
            `- Map: ${context.mapId} (${context.mapName || "Unnamed"})`,
            `- Event ID: ${context.eventId}`,
            `- Speaker: ${context.speaker || "(none)"}`,
            "",
            "### Active Dialogue",
            ...(context.texts.length ? context.texts : ["(no active text)"]),
            "",
            "### Screenshot",
            `Attach downloaded local screenshot: ${filename}`,
        ];
        const query = `title=${encodeURIComponent(title)}&body=${encodeURIComponent(lines.join("\n"))}`;
        return `${repoUrl}/issues/new?${query}`;
    }

    function runCapture() {
        const params = loadParams();
        const context = collectActiveContext();
        const dataUrl = capturePngDataUrl();
        if (!dataUrl) {
            return;
        }

        if (typeof Utils !== "undefined" && typeof Utils.isNwjs === "function" && Utils.isNwjs()) {
            try {
                saveViaNwjs(dataUrl, context);
            } catch (err) {
                if (typeof console !== "undefined" && console.error) {
                    console.error(`[${PLUGIN_NAME}] Failed to save QA report:`, err);
                }
            }
            return;
        }

        const filename = `qa_${timestampSlug()}.png`;
        triggerBrowserDownload(dataUrl, filename);
        const issueUrl = buildTextOnlyIssueUrl(params.repoUrl, context, filename);
        if (typeof window !== "undefined" && typeof window.open === "function") {
            window.open(issueUrl, "_blank", "noopener,noreferrer");
        }
    }

    function onKeyDown(event) {
        const params = loadParams();
        const key = String(event && event.key ? event.key : "");
        const target = params.hotkey;
        const isDefaultF7 = target.toUpperCase() === "F7" && event && event.keyCode === 118;
        if (key.toUpperCase() === target.toUpperCase() || isDefaultF7) {
            runCapture();
        }
    }

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
        document.addEventListener("keydown", onKeyDown);
    }
})();
