import re

import torch
import torch.nn.functional as F

_SEP = "────────"
_MAX_SIDE = 16384


def _tip(en: str, ru: str) -> str:
    """Подсказка: English first, then Russian, разделены линией."""
    return f"{en}\n{_SEP}\n{ru}"


class CropData(tuple):
    """
    Совместим с WAS CROP_DATA и с CropData из Crop (OreX):
        ((w, h), (left, top, right, bottom))  + атрибут orig_size = (canvas_w, canvas_h).
    Здесь рамка - это положение ИСХОДНОГО изображения внутри расширенного холста,
    а orig_size - размер расширенного холста. Благодаря этому Paste Crop (OreX) вклеивает
    исходник в результат аутпейнта, даже если модель вернула другой размер.
    (Копия класса из OreX_Crop.py: узлы остаются самодостаточными, без общего модуля.)
    """

    def __new__(cls, size, box, orig_size):
        obj = super().__new__(cls, (size, box))
        obj.orig_size = orig_size
        return obj

    def __getnewargs__(self):
        return (self[0], self[1], self.orig_size)


COLORS = {
    "Red": (255, 0, 0),
    "Red Orange": (255, 85, 0),
    "Orange Red": (255, 170, 0),
    "Yellow": (255, 255, 0),
    "Yellow Green": (170, 255, 0),
    "Green Yellow": (85, 255, 0),
    "Green": (0, 255, 0),
    "Green Cyan": (0, 255, 85),
    "Cyan Green": (0, 255, 170),
    "Cyan": (0, 255, 255),
    "Cyan Blue": (0, 170, 255),
    "Blue Cyan": (0, 85, 255),
    "Blue": (0, 0, 255),
    "Blue Violet": (85, 0, 255),
    "Violet Blue": (170, 0, 255),
    "Violet": (255, 0, 255),
    "Violet Red": (255, 0, 170),
    "Red Violet": (255, 0, 85),
    "White": (255, 255, 255),
    "Gray": (128, 128, 128),
    "Black": (0, 0, 0),
}

MODES = ["Percentages", "Pixels", "Aspect ratio"]
FILL_MODES = ["Color", "Edge", "Edge blur"]
ASPECT_PRESETS = ["1:1", "5:4", "4:3", "3:2", "16:9", "21:9",
                  "4:5", "3:4", "2:3", "9:16", "9:21", "custom"]
ANCHORS = ["center", "left", "right", "top", "bottom",
           "top-left", "top-right", "bottom-left", "bottom-right"]


class OreXPadImageForOutpainting:
    """
    Расширяет холст изображения для аутпейнта и готовит всё для обратной вклейки оригинала.

    mode:
      Percentages  - отступы left/top/right/bottom в процентах от размера изображения;
      Pixels       - отступы в пикселях;
      Aspect ratio - расширить холст до нужных пропорций (изображение только дополняется,
                     никогда не обрезается); положение оригинала задаёт anchor.

    feathering - единственное смягчение маски: градиент ВНУТРЬ оригинала вдоль расширенных сторон
                 (Percentages: % от меньшей стороны; Pixels и Aspect ratio: пиксели).

    Заливка новой области (fill_mode): Color (цвет color: #RRGGBB, #RGB, R,G,B, число = серый,
    название цвета), Edge (растянутый край), Edge blur (растянутый и размытый край).

    Выходы: IMAGE (RGB или RGBA, как у входа), MASK (1 = область для дорисовки),
    crop_data (положение оригинала в холсте для Paste Crop (OreX)), width/height холста.
    """

    @classmethod
    def INPUT_TYPES(cls):
        number = {"default": 0, "min": 0, "max": _MAX_SIDE, "step": 1}
        return {
            "required": {
                "mode": (MODES, {"default": "Percentages", "tooltip": _tip(
                    "Percentages / Pixels: padding set by left, top, right, bottom. Aspect ratio: extend the canvas to the chosen proportions (the image is only extended, never cropped); anchor sets where the original sits.",
                    "Percentages / Pixels: отступы задаются left, top, right, bottom. Aspect ratio: расширить холст до выбранных пропорций (изображение только дополняется, не обрезается); anchor задаёт положение оригинала.")}),
                "image": ("IMAGE", {"tooltip": _tip(
                    "Source image to extend (RGB or RGBA).",
                    "Исходное изображение для расширения (RGB или RGBA).")}),
                "left": ("INT", {**number, "tooltip": _tip(
                    "Padding on the left (mode = Percentages: % of the width; Pixels: pixels). Not used in Aspect ratio mode.",
                    "Отступ слева (режим Percentages: % от ширины; Pixels: пиксели). В режиме Aspect ratio не используется.")}),
                "top": ("INT", {**number, "tooltip": _tip(
                    "Padding on the top (mode = Percentages: % of the height; Pixels: pixels). Not used in Aspect ratio mode.",
                    "Отступ сверху (режим Percentages: % от высоты; Pixels: пиксели). В режиме Aspect ratio не используется.")}),
                "right": ("INT", {**number, "tooltip": _tip(
                    "Padding on the right (mode = Percentages: % of the width; Pixels: pixels). Not used in Aspect ratio mode.",
                    "Отступ справа (режим Percentages: % от ширины; Pixels: пиксели). В режиме Aspect ratio не используется.")}),
                "bottom": ("INT", {**number, "tooltip": _tip(
                    "Padding on the bottom (mode = Percentages: % of the height; Pixels: pixels). Not used in Aspect ratio mode.",
                    "Отступ снизу (режим Percentages: % от высоты; Pixels: пиксели). В режиме Aspect ratio не используется.")}),
                "feathering": ("INT", {**number, "tooltip": _tip(
                    "Soft edge of the mask INSIDE the original along the padded sides: the model repaints this strip, so the seam blends better. Percentages: % of the shorter side; Pixels and Aspect ratio: pixels. 0 = hard mask edge.",
                    "Мягкий край маски ВНУТРЬ оригинала вдоль расширенных сторон: модель перерисовывает эту полосу, поэтому шов сливается лучше. Percentages: % от меньшей стороны; Pixels и Aspect ratio: пиксели. 0 = жёсткий край маски.")}),
                "color": ("STRING", {"default": "#808080", "tooltip": _tip(
                    "Fill color (fill_mode = Color). Click the swatch for the palette and eyedropper, click the value to type: #RRGGBB, #RGB, R,G,B (0-255, e.g. 34,34,34), a single number = gray (e.g. 128), or a color name.",
                    "Цвет заливки (fill_mode = Color). Клик по образцу открывает палитру и пипетку, клик по значению вводит число: #RRGGBB, #RGB, R,G,B (0-255, например 34,34,34), одно число = серый (например 128) или название цвета.")}),
                "fill_mode": (FILL_MODES, {"default": "Color", "tooltip": _tip(
                    "How the new area is pre-filled before outpainting. Color: solid color; Edge: stretch the border pixels; Edge blur: stretched border, blurred (often the best start for the model).",
                    "Чем предварительно заливается новая область перед аутпейнтом. Color: сплошной цвет; Edge: растянутые крайние пиксели; Edge blur: растянутый и размытый край (часто лучший старт для модели).")}),
                "fill_blur": ("INT", {"default": 32, "min": 1, "max": 512, "step": 1, "tooltip": _tip(
                    "Blur size in pixels for Edge blur; bigger = smoother, more uniform fill. 1 = no blur.",
                    "Размер размытия в пикселях для Edge blur; больше = глаже и однороднее заливка. 1 = без размытия.")}),
                "aspect_ratio": (ASPECT_PRESETS, {"default": "16:9", "tooltip": _tip(
                    "Target proportions width:height (mode = Aspect ratio). Choose custom to use the custom_ratio field.",
                    "Целевые пропорции ширина:высота (режим Aspect ratio). Выбери custom, чтобы использовать поле custom_ratio.")}),
                "custom_ratio": ("STRING", {"default": "16:9", "tooltip": _tip(
                    "Own proportions as W:H, e.g. 5:7 (used when aspect_ratio = custom).",
                    "Свои пропорции в виде W:H, например 5:7 (используется при aspect_ratio = custom).")}),
                "anchor": (ANCHORS, {"default": "center", "tooltip": _tip(
                    "Where the original sits in the new canvas (mode = Aspect ratio). left = original at the left, padding is added on the right; top-left = original in the top-left corner, etc.",
                    "Где оригинал стоит в новом холсте (режим Aspect ratio). left = оригинал слева, поля добавляются справа; top-left = оригинал в левом верхнем углу и т.д.")}),
                "multiplicity": ("INT", {"default": 1, "min": 1, "max": 64, "step": 1, "tooltip": _tip(
                    "Round the final canvas size UP to a multiple of this value (8, 16, 32, 64 depending on the model). 1 = no rounding. Extra pixels go to the sides that already have padding.",
                    "Округлять итоговый размер холста ВВЕРХ до числа, кратного этому значению (8, 16, 32, 64 в зависимости от модели). 1 = без округления. Лишние пиксели уходят на стороны, где уже есть отступ.")}),
            }
        }

    RETURN_TYPES = ("IMAGE", "MASK", "CROP_DATA", "INT", "INT")
    RETURN_NAMES = ("IMAGE", "MASK", "crop_data", "width", "height")
    RETURN_TOOLTIPS = (
        _tip("Extended image with the new area pre-filled (feed it to the outpainting model). The outpainted result then goes to Paste Crop (OreX) -> base_image.",
             "Расширенное изображение с предзаполненной новой областью (подаётся в модель для аутпейнта). Результат аутпейнта затем идёт в Paste Crop (OreX) -> base_image."),
        _tip("Mask of the area to paint (1 = paint, 0 = keep) with the feathering gradient inside the original. For models that use a mask (Flux Fill, SDXL inpaint, etc.).",
             "Маска области для дорисовки (1 = рисовать, 0 = оставить) с градиентом feathering внутри оригинала. Для моделей, которые работают с маской (Flux Fill, SDXL inpaint и т.п.)."),
        _tip("Position of the original inside the extended canvas. To paste the original back over the outpainted result, connect Paste Crop (OreX): base_image = outpainted result, paste_image = the ORIGINAL image (the one fed into this node), crop_data = this output.",
             "Положение оригинала внутри расширенного холста. Чтобы вклеить оригинал обратно поверх результата аутпейнта, подключи Paste Crop (OreX): base_image = результат аутпейнта, paste_image = ИСХОДНОЕ изображение (то, что подавалось в этот узел), crop_data = этот выход."),
        _tip("Width of the extended canvas in pixels.", "Ширина расширенного холста в пикселях."),
        _tip("Height of the extended canvas in pixels.", "Высота расширенного холста в пикселях."),
    )
    DESCRIPTION = _tip(
        "Extends the canvas for outpainting: by percentages, pixels or to a chosen aspect ratio. Gives the extended image (pre-filled with a color, stretched edge or blurred edge), the mask of the area to paint and crop_data to paste the original back with Paste Crop (OreX) (base_image = outpainted result, paste_image = the original). Not tied to a model: use the mask with inpaint models, or just the filled image with edit models.",
        "Расширяет холст для аутпейнта: в процентах, в пикселях или до выбранных пропорций. Выдаёт расширенное изображение (с заливкой цветом, растянутым или размытым краем), маску области для дорисовки и crop_data для обратной вклейки оригинала через Paste Crop (OreX) (base_image = результат аутпейнта, paste_image = исходник). Не привязан к модели: маска нужна inpaint-моделям, а моделям-редакторам достаточно изображения с заливкой.")
    FUNCTION = "expand_image"
    CATEGORY = "OreX/Image"

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _amount(value, dimension, mode):
        return round(dimension * value / 100) if mode == "Percentages" else int(value)

    @staticmethod
    def _round_up(n: int, m: int) -> int:
        return ((int(n) + m - 1) // m) * m

    @staticmethod
    def _parse_ratio(preset: str, custom: str):
        s = str(custom if preset == "custom" else preset).strip().replace("/", ":").replace(";", ":")
        try:
            a, b = s.split(":")[:2]
            rw, rh = float(a), float(b)
            if rw <= 0 or rh <= 0:
                raise ValueError
            return rw, rh
        except Exception:
            raise ValueError(f"Pad (OreX): неверные пропорции '{s}', ожидается W:H, например 16:9 / "
                             f"invalid ratio '{s}', expected W:H, e.g. 16:9")

    @staticmethod
    def _parse_color(text):
        """Название цвета, #RRGGBB, #RGB, R,G,B (0-255 или 0-1 с точкой), одно число = серый."""
        s = str(text).strip()
        low = s.lower()
        for name, rgb in COLORS.items():
            if name.lower() == low:
                return rgb

        def clamp(v):
            return max(0, min(255, int(round(v))))

        hexdigits = "0123456789abcdefABCDEF"
        try:
            if s.startswith("#"):
                h = s[1:]
                if len(h) == 3 and all(c in hexdigits for c in h):
                    h = "".join(ch * 2 for ch in h)
                if len(h) == 6 and all(c in hexdigits for c in h):
                    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
                raise ValueError
            parts = [p for p in re.split(r"[,\s;]+", s) if p]
            if len(parts) == 3:
                vals = [float(p) for p in parts]
                if all(v <= 1.0 for v in vals) and any("." in p for p in parts):
                    vals = [v * 255.0 for v in vals]
                return tuple(clamp(v) for v in vals)
            if len(parts) == 1:
                p = parts[0]
                if len(p) == 6 and all(c in hexdigits for c in p):   # совместимость: hex без '#'
                    return tuple(int(p[i:i + 2], 16) for i in (0, 2, 4))
                v = float(p)
                if v <= 1.0 and "." in p:
                    v *= 255.0
                return (clamp(v),) * 3
        except ValueError:
            pass
        return COLORS["Gray"]

    def _layout_pixels(self, W, H, l, t, r, b, mult):
        """Отступы заданы руками; размер холста доводится вверх до кратности."""
        def fix(size, a, c):
            total = size + a + c
            extra = self._round_up(total, mult) - total
            if extra:
                if a > 0 and c > 0:
                    a += extra // 2
                    c += extra - extra // 2
                elif a > 0:
                    a += extra
                else:
                    c += extra
            return a, c

        l, r = fix(W, l, r)
        t, b = fix(H, t, b)
        return l, t, r, b

    def _layout_aspect(self, W, H, rw, rh, anchor, mult):
        """Холст расширяется до пропорций rw:rh (только вширь/ввысь), положение оригинала по anchor."""
        target = rw / rh
        cur = W / H
        if target >= cur:
            new_h = H
            new_w = int(-(-H * target // 1))   # ceil
        else:
            new_w = W
            new_h = int(-(-W / target // 1))   # ceil
        new_w = self._round_up(max(new_w, W), mult)
        new_h = self._round_up(max(new_h, H), mult)
        pad_x, pad_y = new_w - W, new_h - H

        if "left" in anchor:        # оригинал слева -> поля справа
            l, r = 0, pad_x
        elif "right" in anchor:
            l, r = pad_x, 0
        else:
            l = pad_x // 2
            r = pad_x - l

        if "top" in anchor:         # оригинал сверху -> поля снизу
            t, b = 0, pad_y
        elif "bottom" in anchor:
            t, b = pad_y, 0
        else:
            t = pad_y // 2
            b = pad_y - t
        return l, t, r, b

    # --------------------------------------------------------------------- main

    def expand_image(self, mode, image, left, top, right, bottom, feathering, color,
                     fill_mode="Color", fill_blur=32, aspect_ratio="16:9", custom_ratio="16:9",
                     anchor="center", multiplicity=1):
        batch, height, width, channels = image.shape
        mult = max(1, int(multiplicity))

        # 1. Отступы
        if mode == "Aspect ratio":
            rw, rh = self._parse_ratio(aspect_ratio, custom_ratio)
            l, t, r, b = self._layout_aspect(width, height, rw, rh, anchor, mult)
            feather_px = int(feathering)
        else:
            l = self._amount(left, width, mode)
            r = self._amount(right, width, mode)
            t = self._amount(top, height, mode)
            b = self._amount(bottom, height, mode)
            l, t, r, b = self._layout_pixels(width, height, l, t, r, b, mult)
            feather_px = self._amount(feathering, min(width, height), mode)

        new_w, new_h = width + l + r, height + t + b
        if new_w > _MAX_SIDE or new_h > _MAX_SIDE:
            raise ValueError(f"Pad (OreX): размер холста {new_w}x{new_h} превышает {_MAX_SIDE} пикселей / "
                             f"canvas size {new_w}x{new_h} exceeds {_MAX_SIDE} pixels")

        # 2. Холст с предзаливкой. Цветные каналы (до 3) заливаются выбранным способом,
        #    остальные (альфа) в новой области = 1 (непрозрачно), в оригинале сохраняются.
        nc = min(channels, 3)
        color_part = image[..., :nc].permute(0, 3, 1, 2)
        use_color = fill_mode == "Color" or nc < 3

        if use_color:
            rgb_value = self._parse_color(color)
            rgb = torch.tensor(rgb_value, dtype=image.dtype, device=image.device) / 255.0
            canvas = rgb[:nc].view(1, nc, 1, 1).expand(batch, nc, new_h, new_w).clone()
            canvas[:, :, t:t + height, l:l + width] = color_part
        else:
            canvas = F.pad(color_part, (l, r, t, b), mode="replicate")
            if fill_mode == "Edge blur":
                f = max(1, int(fill_blur))
                if f > 1:
                    small = F.interpolate(canvas, size=(max(1, new_h // f), max(1, new_w // f)), mode="area")
                    canvas = F.interpolate(small, size=(new_h, new_w), mode="bilinear", align_corners=False)
                    canvas[:, :, t:t + height, l:l + width] = color_part

        if channels > nc:
            extra = image[..., nc:].permute(0, 3, 1, 2)
            extra_canvas = torch.ones((batch, channels - nc, new_h, new_w), dtype=image.dtype, device=image.device)
            extra_canvas[:, :, t:t + height, l:l + width] = extra
            canvas = torch.cat((canvas, extra_canvas), dim=1)

        new_image = canvas.permute(0, 2, 3, 1).clamp(0.0, 1.0).contiguous()

        # 3. Маска: 1 = рисовать; внутри оригинала градиент feathering вдоль расширенных сторон
        mask = image.new_ones((new_h, new_w), dtype=torch.float32)
        inner = image.new_zeros((height, width), dtype=torch.float32)

        # Расстояние до расширенной стороны считается одинаково для всех четырёх сторон:
        # крайний пиксель оригинала (у верхней/левой: индекс 0, у нижней/правой: height-1 / width-1) = 0.
        if feather_px > 0 and feather_px * 2 < height and feather_px * 2 < width:
            y = torch.arange(height, device=image.device)
            x = torch.arange(width, device=image.device)
            distances = []
            if t:
                distances.append(y[:, None].expand(height, width))
            if b:
                distances.append((height - 1 - y)[:, None].expand(height, width))
            if l:
                distances.append(x[None, :].expand(height, width))
            if r:
                distances.append((width - 1 - x)[None, :].expand(height, width))
            if distances:
                distance = torch.stack(distances).amin(0)
                inner = ((feather_px - distance).clamp(min=0) / feather_px).square()

        mask[t:t + height, l:l + width] = inner

        # 4. crop_data: положение оригинала в холсте; orig_size = размер холста
        crop_data = CropData((int(width), int(height)),
                             (int(l), int(t), int(l + width), int(t + height)),
                             (int(new_w), int(new_h)))

        return (new_image, mask.unsqueeze(0), crop_data, int(new_w), int(new_h))


NODE_CLASS_MAPPINGS = {"OreXPadImageForOutpainting": OreXPadImageForOutpainting}
NODE_DISPLAY_NAME_MAPPINGS = {"OreXPadImageForOutpainting": "Pad Image for Outpainting (OreX)"}
