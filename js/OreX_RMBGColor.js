import { app } from "../../scripts/app.js";

/**
 * Color picker for the `background_color` text field of the OreX RMBG nodes.
 * Палитра выбора цвета для текстового поля `background_color` узлов OreX RMBG.
 *
 * The field itself stays a plain STRING (#RRGGBB), so typing a color by hand always works.
 * This extension only adds a color-picker row under it and keeps both in sync.
 * If this file fails to load, the node still works through the text field.
 *
 * Поле остаётся обычной строкой (#RRGGBB), поэтому цвет всегда можно вписать руками.
 * Расширение только добавляет под ним строку с палитрой и синхронизирует их.
 * Если файл не загрузится, узел продолжит работать через текстовое поле.
 *
 * It also grays out the widgets that the current mode does not use:
 *  - fg_radius / fg_iterations / fg_confidence follow `refine_foreground`
 *    (Off, Multiply: none; Blur-Fusion: all three; Multi-scale: only fg_confidence);
 *  - background_color and its color picker are active only when `background` is Color.
 * The values of grayed-out widgets are kept and saved, the node simply ignores them.
 *
 * Также расширение делает неактивными (серыми) виджеты, которые не используются в текущем режиме:
 *  - fg_radius / fg_iterations / fg_confidence зависят от `refine_foreground`
 *    (Off, Multiply: ни один; Blur-Fusion: все три; Multi-scale: только fg_confidence);
 *  - background_color и его палитра активны только при `background` = Color.
 * Значения неактивных виджетов сохраняются, узел их просто игнорирует.
 */

// Nodes with a `background_color` text field / узлы с полем `background_color`
const NODE_CLASSES = new Set([
    "OreX RMBG 3.0", "OreX RMBG Int8", "orex Remove Background", "OreX Remove Background Unified",
]);
const WIDGET_NAME = "background_color";

// Dependent widgets / зависимые виджеты
const REFINE_WIDGET = "refine_foreground";
const BACKGROUND_WIDGET = "background";
const FG_WIDGETS = ["fg_radius", "fg_iterations", "fg_confidence"];
// refine_foreground value -> which fg_* widgets are active (others, e.g. Off/Multiply: none)
// значение refine_foreground -> какие fg_* активны (остальные, например Off/Multiply: ни один)
const FG_ACTIVE = {
    "Blur-Fusion": ["fg_radius", "fg_iterations", "fg_confidence"],
    "Multi-scale": ["fg_confidence"],
};
const POLL_MS = 300; // как часто сверять поле и палитру (подхватывает загрузку workflow)
const HEX = /^#?([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/i;

// "#RGB", "#RGBA", "#RRGGBB", "#RRGGBBAA" -> "#rrggbb" (alpha is dropped) or null
function toPickerValue(text) {
    const match = HEX.exec(String(text ?? "").trim());
    if (!match) return null;
    let digits = match[1];
    if (digits.length === 3 || digits.length === 4) {
        digits = [...digits].map((ch) => ch + ch).join("");
    }
    return `#${digits.slice(0, 6).toLowerCase()}`;
}

function markChanged(node) {
    node.setDirtyCanvas?.(true, true);
    app.canvas?.setDirty?.(true, true);
    try {
        app.extensionManager?.workflow?.activeWorkflow?.changeTracker?.checkState?.();
    } catch (error) {
        // not critical: only affects the undo history
    }
}

// Returns true when the picker is set up (or already was).
function setup(node) {
    if (node.__orexColorPicker) return true;
    const textWidget = node.widgets?.find((widget) => widget.name === WIDGET_NAME && !widget.element);
    if (!textWidget || typeof node.addDOMWidget !== "function") return false;
    node.__orexColorPicker = true;

    const wrapper = document.createElement("div");
    Object.assign(wrapper.style, {
        display: "flex", alignItems: "center", width: "100%", height: "100%",
        boxSizing: "border-box", padding: "2px 0",
    });

    const picker = document.createElement("input");
    picker.type = "color";
    picker.title = "Pick the background color\n────────\nВыбрать цвет фона";
    Object.assign(picker.style, {
        width: "100%", height: "22px", padding: "0", cursor: "pointer",
        border: "1px solid #686868", borderRadius: "4px", background: "transparent",
    });
    wrapper.appendChild(picker);
    node.__orexColorRow = { picker, wrapper, off: false };

    // serialize: false -> the row is not saved in the workflow and not sent to the backend.
    const widget = node.addDOMWidget(`${WIDGET_NAME}_picker`, "custom", wrapper, {
        serialize: false,
        getValue: () => picker.value,
        setValue: () => {},
        getMinHeight: () => 26,
        getMaxHeight: () => 26,
        margin: 4,
    });
    widget.serialize = false;

    // Put the picker row right under the text field.
    const widgets = node.widgets;
    const from = widgets.indexOf(widget);
    const to = widgets.indexOf(textWidget) + 1;
    if (from > -1 && from !== to) {
        widgets.splice(from, 1);
        widgets.splice(to, 0, widget);
    }

    // text field -> picker
    const refreshPicker = () => {
        const value = toPickerValue(textWidget.value);
        if (value && picker.value !== value) picker.value = value;
    };

    // picker -> text field
    picker.addEventListener("input", () => {
        const next = picker.value.toUpperCase();
        if (String(textWidget.value ?? "").trim().toUpperCase() === next) return;
        textWidget.value = next;
        if (typeof textWidget.callback === "function") textWidget.callback(next);
        markChanged(node);
    });

    // Typing in the field (the edit dialog calls the widget callback).
    const originalCallback = textWidget.callback;
    textWidget.callback = function (...args) {
        const result = originalCallback ? originalCallback.apply(this, args) : undefined;
        refreshPicker();
        return result;
    };

    // Workflow loading and any other direct changes of the value do not call the callback,
    // so the field is also checked periodically (a plain string comparison, very cheap).
    refreshPicker();
    const timer = setInterval(refreshPicker, POLL_MS);
    const originalOnRemoved = node.onRemoved;
    node.onRemoved = function (...args) {
        clearInterval(timer);
        return originalOnRemoved ? originalOnRemoved.apply(this, args) : undefined;
    };

    return true;
}

function findWidget(node, name) {
    return node.widgets?.find((widget) => widget.name === name && !widget.element);
}

// Returns true when the state actually changed.
// A disabled canvas widget is drawn grayed out and ignores clicks.
function setDisabled(widget, disabled) {
    if (!widget || Boolean(widget.disabled) === disabled) return false;
    widget.disabled = disabled;
    return true;
}

// Gray out the widgets that the current mode does not use.
function applyDependencies(node) {
    let changed = false;

    const refine = findWidget(node, REFINE_WIDGET);
    // Older nodes still have a boolean refine_foreground (and no fg_* widgets): nothing to do there.
    if (refine && typeof refine.value === "string") {
        const active = FG_ACTIVE[refine.value] ?? [];
        for (const name of FG_WIDGETS) {
            changed = setDisabled(findWidget(node, name), !active.includes(name)) || changed;
        }
    }

    const background = findWidget(node, BACKGROUND_WIDGET);
    if (background && typeof background.value === "string") {
        const off = background.value !== "Color";
        changed = setDisabled(findWidget(node, WIDGET_NAME), off) || changed;
        // The picker row is a DOM widget, so it is dimmed by hand instead of using `disabled`.
        const row = node.__orexColorRow;
        if (row && row.off !== off) {
            row.off = off;
            row.picker.disabled = off;
            row.wrapper.style.opacity = off ? "0.4" : "";
            row.wrapper.style.pointerEvents = off ? "none" : "";
            changed = true;
        }
    }

    if (changed) {
        node.setDirtyCanvas?.(true, true);
        app.canvas?.setDirty?.(true, true);
    }
}

function watchDependencies(node) {
    if (node.__orexDependencies) return;
    node.__orexDependencies = true;

    // Instant reaction to the user changing refine_foreground / background.
    for (const name of [REFINE_WIDGET, BACKGROUND_WIDGET]) {
        const widget = findWidget(node, name);
        if (!widget) continue;
        const original = widget.callback;
        widget.callback = function (...args) {
            const result = original ? original.apply(this, args) : undefined;
            applyDependencies(node);
            return result;
        };
    }

    // Workflow loading sets values without calling callbacks, so the state is also checked
    // periodically (a few string comparisons, very cheap).
    applyDependencies(node);
    const timer = setInterval(() => applyDependencies(node), POLL_MS);
    const originalOnRemoved = node.onRemoved;
    node.onRemoved = function (...args) {
        clearInterval(timer);
        return originalOnRemoved ? originalOnRemoved.apply(this, args) : undefined;
    };
}

app.registerExtension({
    name: "OreX.RMBGColorPicker",
    async nodeCreated(node) {
        if (!NODE_CLASSES.has(node.comfyClass)) return;
        // Widgets normally exist already; otherwise retry on the next tick.
        if (!setup(node)) setTimeout(() => setup(node), 0);
        watchDependencies(node);
    },
});