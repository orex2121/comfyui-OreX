import { app } from "../../scripts/app.js";

/*
 * Pad Image for Outpainting (OreX)
 *
 * 1) Поле color: образец цвета + палитра + пипетка (клик по образцу) и числовой ввод (клик по значению):
 *    #RRGGBB, #RGB, R,G,B (0-255, или 0-1 с точкой), одно число = серый, название цвета.
 * 2) Неактивные параметры показываются серыми (штатное свойство widget.disabled):
 *      mode = Percentages / Pixels -> серые aspect_ratio, custom_ratio, anchor
 *      mode = Aspect ratio         -> серые left/top/right/bottom; custom_ratio активен только при aspect_ratio = custom
 *      fill_mode = Color           -> серый fill_blur
 *      fill_mode = Edge            -> серые color и fill_blur
 *      fill_mode = Edge blur       -> серый color
 *    Значения серых параметров сохраняются.
 */

const NODE_NAME = "OreXPadImageForOutpainting";

const presets = {
    Red: "#ff0000", "Red Orange": "#ff5500", "Orange Red": "#ffaa00",
    Yellow: "#ffff00", "Yellow Green": "#aaff00", "Green Yellow": "#55ff00",
    Green: "#00ff00", "Green Cyan": "#00ff55", "Cyan Green": "#00ffaa",
    Cyan: "#00ffff", "Cyan Blue": "#00aaff", "Blue Cyan": "#0055ff",
    Blue: "#0000ff", "Blue Violet": "#5500ff", "Violet Blue": "#aa00ff",
    Violet: "#ff00ff", "Violet Red": "#ff00aa", "Red Violet": "#ff0055",
    White: "#ffffff", Gray: "#808080", Black: "#000000",
};

const HEX6 = /^[0-9a-f]{6}$/i;

function toHex(r, g, b) {
    return "#" + [r, g, b]
        .map((v) => Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, "0"))
        .join("");
}

/** Любая из допустимых записей цвета -> "#rrggbb", либо null, если не распознано. */
function parseColor(value) {
    const text = String(value ?? "").trim();
    if (!text) return null;

    const name = Object.keys(presets).find((item) => item.toLowerCase() === text.toLowerCase());
    if (name) return presets[name];

    if (text.startsWith("#")) {
        let h = text.slice(1);
        if (/^[0-9a-f]{3}$/i.test(h)) h = h.split("").map((c) => c + c).join("");
        return HEX6.test(h) ? "#" + h.toLowerCase() : null;
    }

    const parts = text.split(/[,\s;]+/).filter(Boolean);
    if (parts.length === 3) {
        let nums = parts.map(Number);
        if (nums.some((n) => !Number.isFinite(n))) return null;
        if (nums.every((n) => n <= 1) && parts.some((p) => p.includes("."))) nums = nums.map((n) => n * 255);
        return toHex(nums[0], nums[1], nums[2]);
    }
    if (parts.length === 1) {
        const p = parts[0];
        if (HEX6.test(p)) return "#" + p.toLowerCase();       // совместимость: hex без '#'
        let n = Number(p);
        if (!Number.isFinite(n)) return null;
        if (n <= 1 && p.includes(".")) n *= 255;
        return toHex(n, n, n);
    }
    return null;
}

function normalizeColor(value) {
    return parseColor(value) || "#808080";
}

function openPalette(widget, node, event) {
    document.querySelector(".orex-outpaint-palette")?.remove();

    const panel = document.createElement("div");
    panel.className = "orex-outpaint-palette";
    Object.assign(panel.style, {
        position: "fixed", zIndex: 100000, width: "292px", padding: "14px",
        color: "#f5f5f5", background: "#292929", border: "1px solid #555",
        borderRadius: "8px", boxShadow: "0 12px 32px #000b",
        font: "13px 'Segoe UI', sans-serif", boxSizing: "border-box",
    });

    const title = document.createElement("div");
    title.textContent = "Choose a color";
    Object.assign(title.style, { fontSize: "15px", fontWeight: "600", marginBottom: "12px" });
    panel.append(title);

    const grid = document.createElement("div");
    Object.assign(grid.style, {
        display: "grid", gridTemplateColumns: "repeat(7, 30px)", gap: "7px",
        paddingBottom: "13px", borderBottom: "1px solid #484848",
    });
    panel.append(grid);

    const setColor = (color) => {
        widget.value = normalizeColor(color);
        app.graph.setDirtyCanvas(true, true);
    };

    for (const [name, color] of Object.entries(presets)) {
        const swatch = document.createElement("button");
        swatch.type = "button";
        swatch.title = name;
        Object.assign(swatch.style, {
            width: "30px", height: "30px", padding: "0", cursor: "pointer",
            background: color, border: color === widget.value ? "3px solid #60cdff" : "1px solid #888",
            borderRadius: "4px", boxSizing: "border-box",
        });
        swatch.onclick = () => { setColor(color); panel.remove(); };
        grid.append(swatch);
    }

    const controls = document.createElement("div");
    Object.assign(controls.style, { display: "flex", gap: "8px", marginTop: "13px" });

    const picker = document.createElement("input");
    picker.type = "color";
    picker.value = normalizeColor(widget.value);
    picker.title = "Open the Windows color picker";
    Object.assign(picker.style, {
        flex: "1", height: "36px", padding: "2px", cursor: "pointer",
        border: "1px solid #686868", borderRadius: "4px", background: "#333",
    });
    picker.oninput = () => setColor(picker.value);
    controls.append(picker);

    if (window.EyeDropper) {
        const eyedropper = document.createElement("button");
        eyedropper.type = "button";
        eyedropper.textContent = "⌾  Eyedropper";
        eyedropper.title = "Pick a color anywhere on the screen";
        Object.assign(eyedropper.style, {
            height: "36px", padding: "0 12px", cursor: "pointer", color: "#fff",
            background: "#3b3b3b", border: "1px solid #686868", borderRadius: "4px",
            font: "13px 'Segoe UI', sans-serif",
        });
        eyedropper.onclick = async () => {
            try {
                setColor((await new window.EyeDropper().open()).sRGBHex);
                panel.remove();
            } catch (_) { /* Cancelled by the user. */ }
        };
        controls.append(eyedropper);
    }
    panel.append(controls);

    document.body.append(panel);
    const x = Math.min(event?.clientX ?? 20, innerWidth - panel.offsetWidth - 10);
    const y = Math.min(event?.clientY ?? 20, innerHeight - panel.offsetHeight - 10);
    panel.style.left = `${Math.max(10, x)}px`;
    panel.style.top = `${Math.max(10, y)}px`;

    const close = (e) => {
        if (!panel.contains(e.target)) {
            panel.remove();
            document.removeEventListener("pointerdown", close, true);
        }
    };
    setTimeout(() => document.addEventListener("pointerdown", close, true));
}

/** Числовой ввод цвета: диалог ввода ComfyUI (тот же, что у строковых виджетов). */
function askColor(widget, event) {
    const apply = (text) => {
        const color = parseColor(text);
        if (color) {
            widget.value = color;
            app.graph.setDirtyCanvas(true, true);
        }
    };
    const title = "Color: #RRGGBB, R,G,B (0-255), gray 0-255, name";
    if (typeof app.canvas?.prompt === "function") {
        app.canvas.prompt(title, widget.value, apply, event);
    } else {
        const text = window.prompt(title, widget.value);
        if (text !== null) apply(text);
    }
}

function getWidget(node, name) {
    return (node.widgets || []).find((w) => w && w.name === name);
}

function setDisabled(node, name, disabled) {
    const w = getWidget(node, name);
    if (w) w.disabled = !!disabled;
}

function updateWidgets(node) {
    if (!node || !node.widgets) return;

    const mode = getWidget(node, "mode")?.value;
    const ratio = getWidget(node, "aspect_ratio")?.value;
    const fill = getWidget(node, "fill_mode")?.value;
    const aspect = mode === "Aspect ratio";

    // Режим расширения
    for (const n of ["left", "top", "right", "bottom"]) setDisabled(node, n, aspect);
    setDisabled(node, "aspect_ratio", !aspect);
    setDisabled(node, "custom_ratio", !aspect || ratio !== "custom");
    setDisabled(node, "anchor", !aspect);

    // Заливка
    setDisabled(node, "color", fill !== "Color");
    setDisabled(node, "fill_blur", fill !== "Edge blur");

    node.setDirtyCanvas?.(true, true);
}

function makeColorWidget(oldWidget) {
    const rowHeight = () => (globalThis.LiteGraph?.NODE_WIDGET_HEIGHT ?? 20);
    return {
        name: "color",
        type: "custom",
        value: normalizeColor(oldWidget.value),
        options: oldWidget.options,
        tooltip: oldWidget.tooltip ?? oldWidget.options?.tooltip,
        serializeValue() { return this.value; },
        computeSize(width) { return [width, rowHeight() + 4]; },
        draw(ctx, node, width, y, height) {
            const L = globalThis.LiteGraph || {};
            const margin = 15;
            const w = width - margin * 2;
            const h = height || rowHeight();
            const disabled = !!(this.computedDisabled ?? this.disabled);

            ctx.save();
            // Подложка в стиле остальных виджетов узла
            ctx.fillStyle = L.WIDGET_BGCOLOR || "#222";
            ctx.strokeStyle = L.WIDGET_OUTLINE_COLOR || "#666";
            ctx.lineWidth = 1;
            ctx.beginPath();
            if (ctx.roundRect) ctx.roundRect(margin, y, w, h, h * 0.5);
            else ctx.rect(margin, y, w, h);
            ctx.fill();
            ctx.stroke();

            // Название поля
            ctx.font = "12px sans-serif";
            ctx.textBaseline = "middle";
            ctx.textAlign = "left";
            ctx.fillStyle = L.WIDGET_SECONDARY_TEXT_COLOR || "#999";
            ctx.fillText("color", margin + h * 0.5 + 2, y + h * 0.5);

            // Значение и образец (у неактивного виджета, как у остальных, только название)
            if (!disabled) {
                const swatchW = 28;
                const swatchX = width - margin - 10 - swatchW;
                ctx.textAlign = "right";
                ctx.fillStyle = L.WIDGET_TEXT_COLOR || "#ddd";
                ctx.fillText(String(this.value), swatchX - 8, y + h * 0.5);

                ctx.fillStyle = this.value;
                ctx.strokeStyle = "#b0b0b0";
                ctx.fillRect(swatchX, y + 4, swatchW, h - 8);
                ctx.strokeRect(swatchX, y + 4, swatchW, h - 8);
            }
            ctx.restore();
        },
        mouse(event, pos, node) {
            const isDown = event.type === "pointerdown" || event.type === "mousedown";
            if (!isDown || this.disabled) return true;

            event.preventDefault?.();
            event.stopPropagation?.();
            const overSwatch = pos[0] >= node.size[0] - 15 - 40;   // образец у правого края
            if (overSwatch) openPalette(this, node, event);
            else askColor(this, event);
            return true;
        },
    };
}

app.registerExtension({
    name: "OreX.PadImageForOutpainting",
    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== NODE_NAME) return;

        const onNodeCreated = nodeType.prototype.onNodeCreated;
        nodeType.prototype.onNodeCreated = function () {
            onNodeCreated?.apply(this, arguments);

            // 1. Поле color -> образец + палитра + числовой ввод
            const oldWidget = getWidget(this, "color");
            if (oldWidget) {
                const index = this.widgets.indexOf(oldWidget);
                this.widgets.splice(index, 1, makeColorWidget(oldWidget));
            }

            // 2. Серые неактивные виджеты: реакция на управляющие параметры
            for (const name of ["mode", "aspect_ratio", "fill_mode"]) {
                const w = getWidget(this, name);
                if (!w) continue;
                const original = w.callback;
                w.callback = (...args) => {
                    const result = original ? original.apply(w, args) : undefined;
                    updateWidgets(this);
                    return result;
                };
            }

            // Загрузка сохранённого воркфлоу: значения виджетов появляются в configure()
            const originalConfigure = this.onConfigure;
            this.onConfigure = function () {
                const result = originalConfigure ? originalConfigure.apply(this, arguments) : undefined;
                updateWidgets(this);
                return result;
            };

            updateWidgets(this);
            requestAnimationFrame(() => updateWidgets(this));
        };
    },
});
