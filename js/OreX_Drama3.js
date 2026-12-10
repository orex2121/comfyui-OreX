import { app } from "../../scripts/app.js";

// Each line pairs the literal inserted into the script with its Russian tooltip.
const groups = [
    ["Спикеры", "#82e6a2", `<|speaker:0|>~Первый говорящий
<|speaker:1|>~Второй говорящий`],
    ["Фрагмент", "#83ceff", `<whisper>~Произнести выделенные слова шёпотом
<slow>~Замедлить выделенный фрагмент
<emphasis>~Интонационно выделить слова`],
    ["Действия и паузы", "#ffcb81", `pause~Пауза
long pause~Долгая пауза
long pause, calmer~Долгая пауза, затем спокойнее
sighs~Вздыхает
laughs~Смеётся
laughing~Со смехом
laughs bitterly~Горько смеётся
chuckles~Тихо усмехается
small laugh~Коротко смеётся
hysterical laughter~Истерический смех
gasps~Резко вдыхает
clears throat~Прочищает горло
hesitates~Медлит, запинается
paper rustling~Шелест бумаги`],
    ["Манера речи", "#b3b0ff", `whispering~Шёпотом
whispers~Переходит на шёпот
softly~Мягко
quieter~Тише
slowly~Медленно
screaming~Кричит
mumbling~Бормочет
flat~Бесстрастно
dry~Сухо
sharp~Резко
measured, careful~Размеренно, осторожно
quiet, honest~Тихо и искренне
quietly, with concern~Тихо, с беспокойством
lowering his voice, confidential~Понизив голос, доверительно
voice shaking~Дрожащим голосом
excited whisper~Взволнованным шёпотом
hushed, tense, carefully controlled~Приглушённо, напряжённо, сдерживаясь
softer and warmer versus previous~Мягче и теплее, чем в предыдущем дубле`],
    ["Эмоции", "#ffaacb", `amused~С усмешкой
amused, teasing~С улыбкой, поддразнивая
delighted, smiling~В восторге, с улыбкой
smiling, teasing~С улыбкой, поддразнивая
tight, controlled~Напряжённо, сдержанно
defensive~Защищаясь
rising, hurt~С нарастающей обидой
with heavy, deflated sadness~С тяжёлой, безысходной грустью
with bright eager excitement~С радостным нетерпением
icy calm, as if you already accepted it~Ледяное спокойствие, будто уже смирился
annoyed~С раздражением
suspicious, flat~Подозрительно и бесстрастно
triumphant~Торжествующе
bitter~С горечью
warmly~Тепло
tense~Напряжённо
disappointed~Разочарованно`],
    ["Роли и голоса", "#d0adff", `curious female interviewer~Любопытная ведущая интервью
male engineer, conversational~Инженер, мужской голос, разговорная подача
1940s newsreel announcer, brisk and triumphant~Диктор кинохроники 1940-х, бодро и торжествующе
bored airport gate agent on a crackly speaker, monotone~Скучающий сотрудник аэропорта, монотонно по потрескивающей громкой связи
hard-boiled 1940s private eye, weary, low and slow~Усталый частный сыщик из нуара 1940-х, низко и медленно
warm audiobook narrator~Тёплый голос рассказчика аудиокниги
deep, rumbling dragon voice~Глубокий рокочущий голос дракона
young knight, voice cracking~Молодой рыцарь, срывающийся голос
narrator, amused~Рассказчик с улыбкой
dragon voice, gently~Мягким голосом дракона
hushed nature documentary narrator, barely above a whisper~Рассказчик фильма о природе, едва громче шёпота
gentle storyteller reading aloud to children, unhurried~Добрый рассказчик неспешно читает детям`],
    ["Подсказки", "#87dadd", `language: ru~Основной язык — русский
language: en~Основной язык — английский
audio tokens: 65~Ориентир длительности — около трёх секунд
Direction:~Режиссёрская заметка
Line:~Текст реплики после заметки`],
    ["Служебные форматы", "#b9c5cf", `Reference 1~Начало блока аудиореференса
<|audio_separator|>~Разделитель реплик
<|fim_suffix|>~Аудио после редактируемого места
<|fim_prefix|>~Аудио перед редактируемым местом
<|endofturn|>~Граница фрагмента при потоковом синтезе
<|im_start|>~Начало сообщения в шаблоне движка
<|im_end|>~Конец сообщения в шаблоне движка
<|voice|>~Начало генерации аудио в шаблоне движка`]
];

const palette = groups.map(([label, color, rows]) => ({
    label, color, entries: rows.split("\n").map(row => {
        const [name, hint] = row.split("~");
        const tag = name.startsWith("<") || name.endsWith(":") ? name : "[" + name + "]";
        return { tag, hint };
    })
}));
const colors = new Map(palette.flatMap(group => group.entries.map(({tag}) => [tag, group.color])));
const tokenPattern = /<\|[\w:]+\|>|<\/?[a-z][\w -]*>|\[[^\[\]\n]+\]|^(?:Direction|Line):/gm;
const styles = `
:host {display:block;min-width:0;height:100%;color:#e7edf5;font:13px/1.35 system-ui}
* {box-sizing:border-box}
.frame {height:100%;display:flex;flex-direction:column;gap:6px;padding:5px;background:#191e26;overflow:hidden}
.tools {display:flex;justify-content:flex-end}
button {border:1px solid currentColor;border-radius:5px;background:#242a33;color:#dce7f1;font:inherit;cursor:pointer;padding:3px 8px;max-width:100%;overflow-wrap:anywhere}
button:hover,button:focus-visible {background:#384456}
.edit {position:relative;flex:1 1 45%;min-height:60px;border:1px solid #639dd0;border-radius:5px;background:#10161d;overflow:hidden}
.edit textarea,.edit pre {position:absolute;inset:0;width:100%;height:100%;margin:0;border:0;padding:8px;font:14px/1.5 Consolas,monospace;letter-spacing:normal;tab-size:4;white-space:pre-wrap;overflow-wrap:break-word;word-break:normal;overflow:scroll;scrollbar-width:thin}
.edit pre {pointer-events:none;color:#edf2f7}
.edit textarea {resize:none;background:transparent;color:transparent;caret-color:white;-webkit-text-fill-color:transparent}
textarea::selection {background:#5e90c066}
.palette {min-height:0;flex:1 1 55%;overflow:auto;overscroll-behavior:contain}
[hidden] {display:none!important}
h4 {margin:8px 0 4px;color:#cad2dc;font-size:12px}
.row {display:flex;flex-wrap:wrap;gap:4px}
.row button {font:12px/1.4 Consolas,monospace;text-align:left}
dialog {width:min(480px,90vw);max-height:85vh;overflow:auto;background:#202733;color:#eef3fa;border:1px solid #748598;border-radius:10px;padding:20px;font:15px/1.5 system-ui}
dialog::backdrop {background:#0008}
`;
const helpText = [
    "Введите текст и подключите выход text к строковому входу узла синтеза Drama 3. Редактор передаёт текст вместе с разметкой.",
    "Поставьте курсор и нажмите тег. Для смены голоса начните реплику с <|speaker:0|> или <|speaker:1|>. Для других персонажей измените номер вручную (0–15).",
    "Укажите манеру в начале реплики: [warmly] Я рад тебя видеть. Событие ставьте в нужной точке: Подожди. [pause] Теперь можно.",
    "Выделите слова и нажмите <whisper>, <slow> или <emphasis>, чтобы обернуть их парой тегов. Без выделения курсор окажется между открывающим и закрывающим тегами.",
    "Короткие ремарки можно писать своими словами. Круглые скобки могут произноситься вслух. Проверьте подачу на слух. Относительные указания требуют предыдущего дубля в контексте.",
    "Языковые и временные подсказки ставят после текста. Служебные маркеры предназначены для специальных режимов движка. Доступность зависит от вашего TTS-узла."
];

function createWidget(node, name) {
    const host = document.createElement("div");
    const root = host.attachShadow({mode:"open"});
    root.innerHTML = '<style>' + styles + '</style><div class="frame"><div class="tools"><button class="help" title="Как пользоваться Drama 3" aria-label="Справка Drama 3">?</button></div><div class="edit"><pre aria-hidden="true"></pre><textarea aria-label="Текст для Drama 3" spellcheck="false"></textarea></div><button class="toggle" aria-expanded="true">Hide</button><div class="palette"></div></div><dialog><h3>Как озвучить текст в Drama 3</h3><button>Закрыть</button></dialog>';
    const get = selector => root.querySelector(selector);
    const input = get("textarea"), mirror = get("pre"), panel = get(".palette");
    function syncScroll() {
        mirror.scrollTop = input.scrollTop;
        mirror.scrollLeft = input.scrollLeft;
    }
    function paint() {
        const value = input.value, parts = document.createDocumentFragment();
        let offset = 0;
        for (const match of value.matchAll(tokenPattern)) {
            const tag = match[0], span = document.createElement("span");
            parts.append(value.slice(offset, match.index));
            span.textContent = tag;
            span.style.color = tag.startsWith("<|speaker:") ? palette[0].color :
                colors.get(tag.replace("</", "<")) ?? (tag.startsWith("<") ? palette[1].color : palette[4].color);
            parts.append(span);
            offset = match.index + tag.length;
        }
        parts.append(value.slice(offset) + "\u200b");
        mirror.replaceChildren(parts);
        syncScroll();
    }
    function insert(tag) {
        const start = input.selectionStart, end = input.selectionEnd;
        const selected = input.value.slice(start, end);
        const paired = /^<(whisper|slow|emphasis)>$/.test(tag);
        const close = paired ? tag.replace("<", "</") : "";
        input.focus();
        input.setRangeText(tag + (paired ? selected : "") + close, start, end, "end");
        if (paired) input.setSelectionRange(start + tag.length, start + tag.length + selected.length);
        input.dispatchEvent(new Event("input", {bubbles:true}));
    }
    for (const group of palette) {
        const heading = document.createElement("h4"), row = document.createElement("div");
        heading.textContent = group.label;
        row.className = "row";
        for (const {tag,hint} of group.entries) {
            const button = document.createElement("button");
            button.textContent = tag;
            button.style.color = group.color;
            button.title = hint;
            button.onmousedown = e => e.preventDefault();
            button.onclick = () => insert(tag);
            row.append(button);
        }
        panel.append(heading, row);
    }
    const dialog = get("dialog");
    for (const paragraph of helpText) {
        const p = document.createElement("p");
        p.textContent = paragraph;
        dialog.insertBefore(p, dialog.lastElementChild);
    }
    get(".help").onclick = () => dialog.showModal();
    dialog.querySelector("button").onclick = () => dialog.close();
    const toggle = get(".toggle");
    toggle.onclick = () => {
        panel.hidden = !panel.hidden;
        toggle.textContent = panel.hidden ? "Show" : "Hide";
        toggle.setAttribute("aria-expanded", String(!panel.hidden));
    };
    root.addEventListener("keydown", event => event.stopPropagation());
    input.addEventListener("scroll", syncScroll);
    const widget = node.addDOMWidget(name, "OREX_DRAMA3_EDITOR", host, {
        getValue: () => input.value,
        setValue: value => { input.value = value ?? ""; paint(); },
        getMinHeight: () => 270,
        hideOnZoom: false
    });
    input.addEventListener("input", () => {
        paint();
        widget.callback?.(input.value);
        node.graph?.change?.();
    });
    paint();
    return {widget, minWidth:520, minHeight:470};
}

app.registerExtension({
    name:"OreX.Drama3TagEditor",
    getCustomWidgets() { return {OREX_DRAMA3_EDITOR:createWidget}; }
});
