import torch
import torch.nn.functional as F

_SEP = "────────"


def _tip(en: str, ru: str) -> str:
    """Подсказка: English first, then Russian, разделены линией."""
    return f"{en}\n{_SEP}\n{ru}"


class OreXPasteCrop:
    """
    Вклеивает обработанный кроп обратно в изображение по crop_data из Crop (OreX)
    (или из WAS Image Crop Location / Crop Face - формат тот же).

    Главное отличие от WAS Image Paste Crop:
      * базовое изображение может быть ДРУГОГО размера, чем то, с которого делался кроп
        (например, апскейленный оригинал): рамка пересчитывается автоматически
        по crop_data.orig_size. Если orig_size нет (данные от WAS), масштаб = 1;
      * мягкий край (feather) в пикселях базового изображения; края, лежащие на границе
        кадра, не растушёвываются - там шва нет;
      * учитывается альфа-канал кропа (RGBA) и необязательная маска paste_mask;
      * батчи: 1 кроп -> N оригиналов, N кропов -> 1 оригинал, N -> N.

    Входы:
      base_image   - базовое изображение, В КОТОРОЕ вклеивают (RGB или RGBA; альфа базы не меняется)
      paste_image  - КУСОК, который вклеивают: обработанный кроп (RGB или RGBA). Пропорции должны совпадать с рамкой;
                     размер может быть любой - кроп будет приведён к размеру рамки.
      crop_data    - рамка кропа
      feather      - ширина мягкого края в пикселях базового изображения (0 = жёсткий край)
      paste_mask   - (опц.) маска в пространстве кропа, 1 = вклеивать, 0 = оставить базу
      resize_method- метод приведения кропа к размеру рамки

    Выходы:
      image - результат
      mask  - итоговый вес вклейки в размере базового изображения (1 = взят кроп)
    """

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "base_image": ("IMAGE", {"tooltip": _tip(
                    "BASE image: the bigger picture the piece is pasted INTO (RGB or RGBA). Crop scheme: the (upscaled) original. Outpaint scheme: the result of the outpainting model (or IMAGE from Pad Image for Outpainting). It may have a different size than the image the crop was taken from: the box is rescaled automatically.",
                    "БАЗА: большое изображение, В КОТОРОЕ вклеивается кусок (RGB или RGBA). Схема с кропом: (апскейленный) оригинал. Схема с аутпейнтом: результат модели аутпейнта (или IMAGE из Pad Image for Outpainting). Размер может отличаться от того, с которого делался кроп: рамка пересчитается автоматически.")}),
                "paste_image": ("IMAGE", {"tooltip": _tip(
                    "The PIECE that is pasted into base_image (RGB or RGBA, alpha is used as opacity). Crop scheme: the processed crop (after upscale, SUPIR, etc.). Outpaint scheme: the ORIGINAL image you fed into Pad. Any size is fine, but the proportions must match the box and the geometry must not be changed (no cropping, rotating or flipping).",
                    "КУСОК, который вклеивается в base_image (RGB или RGBA, альфа работает как прозрачность). Схема с кропом: обработанный кроп (после апскейла, SUPIR и т.д.). Схема с аутпейнтом: ИСХОДНОЕ изображение, которое подавалось в Pad. Размер любой, но пропорции должны совпадать с рамкой, а геометрия не должна меняться (без обрезки, поворота и отражения).")}),
                "crop_data": ("CROP_DATA", {"tooltip": _tip(
                    "Where the piece sits inside the base image. Crop scheme: from Crop (OreX) (or WAS crop nodes). Outpaint scheme: from Pad Image for Outpainting. Holds the position and size of the area and the size of the image it refers to.",
                    "Где кусок стоит внутри базового изображения. Схема с кропом: из Crop (OreX) (или узлов кропа WAS). Схема с аутпейнтом: из Pad Image for Outpainting. Содержит положение и размер области и размер изображения, к которому она относится.")}),
                "feather": ("INT", {"default": 32, "min": 0, "max": 4096, "step": 1, "tooltip": _tip(
                    "Width of the soft edge in pixels of the base image (0 = hard edge). The transition goes inside the crop; sides lying on the image border are not feathered. Bigger values hide seams better.",
                    "Ширина мягкого края в пикселях базового изображения (0 = жёсткий край). Переход идёт внутрь кропа; стороны, лежащие на границе кадра, не растушёвываются. Чем больше значение, тем лучше скрывается шов.")}),
            },
            "optional": {
                "paste_mask": ("MASK", {"tooltip": _tip(
                    "Optional mask in the crop's space: 1 = paste the crop, 0 = keep the base image. Combined with the alpha channel and feather.",
                    "Необязательная маска в пространстве кропа: 1 = вклеивать кроп, 0 = оставить базовое изображение. Объединяется с альфа-каналом и feather.")}),
                "resize_method": (["bicubic", "bilinear", "area", "nearest-exact"], {"default": "bicubic", "tooltip": _tip(
                    "How the crop is fitted to the box size. bicubic: best general choice (antialiased when shrinking); area: very clean for strong shrinking; bilinear: softer; nearest-exact: no smoothing, only for masks and pixel art.",
                    "Как кроп приводится к размеру рамки. bicubic: лучший универсальный вариант (при уменьшении со сглаживанием); area: очень чистый при сильном уменьшении; bilinear: мягче; nearest-exact: без сглаживания, только для масок и пиксель-арта.")}),
            }
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("image", "mask")
    RETURN_TOOLTIPS = (
        _tip("Result image with the crop pasted in.",
             "Результат: изображение с вклеенным кропом."),
        _tip("Final paste weight in the size of the base image (1 = crop is used, 0 = base is kept). Useful for further masking.",
             "Итоговый вес вклейки в размере базового изображения (1 = взят кроп, 0 = оставлена база). Удобно для дальнейшей работы с масками."),
    )
    DESCRIPTION = _tip(
        "Pastes a piece back into a bigger image using crop_data. The base image can be a different size (e.g. an upscaled original): the box is rescaled automatically. Soft feathered edges, alpha and mask support, batches (1 to N, N to 1, N to N).\nHow to connect: base_image = BASE (the bigger picture), paste_image = the PIECE to paste, crop_data = from Crop (OreX) or Pad Image for Outpainting.\nCrop scheme: base_image = upscaled original, paste_image = processed crop.\nOutpaint scheme: base_image = outpainted result, paste_image = the ORIGINAL image that went into Pad.",
        "Вклеивает кусок обратно в большее изображение по crop_data. Базовое изображение может быть другого размера (например, апскейленный оригинал): рамка пересчитывается автоматически. Мягкий край, поддержка альфы и маски, батчи (1 к N, N к 1, N к N).\nКак подключать: base_image = БАЗА (большое изображение), paste_image = КУСОК для вклейки, crop_data = из Crop (OreX) или Pad Image for Outpainting.\nСхема с кропом: base_image = апскейленный оригинал, paste_image = обработанный кроп.\nСхема с аутпейнтом: base_image = результат аутпейнта, paste_image = ИСХОДНОЕ изображение, которое подавалось в Pad.")
    FUNCTION = "paste"
    CATEGORY = "OreX/Image"

    @staticmethod
    def _resize_nhwc(t: torch.Tensor, w: int, h: int, method: str) -> torch.Tensor:
        """Ресайз [B, H, W, C] до (h, w). Для сжатия включается antialias."""
        if t.shape[1] == h and t.shape[2] == w:
            return t
        mode = {"bicubic": "bicubic", "bilinear": "bilinear",
                "area": "area", "nearest-exact": "nearest"}.get(method, "bicubic")
        x = t.permute(0, 3, 1, 2)
        if mode in ("bicubic", "bilinear"):
            shrinking = (w < t.shape[2]) or (h < t.shape[1])
            x = F.interpolate(x, size=(h, w), mode=mode, align_corners=False, antialias=shrinking)
        else:
            x = F.interpolate(x, size=(h, w), mode=mode)
        return x.permute(0, 2, 3, 1).clamp(0.0, 1.0)

    @staticmethod
    def _ramp(n: int, f: int, fade_start: bool, fade_end: bool, device) -> torch.Tensor:
        """Одномерная кривая веса длиной n с плавными краями (smoothstep)."""
        ramp = torch.ones(n, dtype=torch.float32, device=device)
        f = min(int(f), n // 2)
        if f <= 0:
            return ramp
        idx = torch.arange(n, dtype=torch.float32, device=device) + 0.5

        def smooth(x):
            x = x.clamp(0.0, 1.0)
            return x * x * (3.0 - 2.0 * x)

        if fade_start:
            ramp = ramp * smooth(idx / f)
        if fade_end:
            ramp = ramp * smooth((n - idx) / f)
        return ramp

    def paste(self, base_image: torch.Tensor, paste_image: torch.Tensor, crop_data, feather: int,
              paste_mask=None, resize_method: str = "bicubic"):

        try:
            box = crop_data[1]
            left, top, right, bottom = [float(v) for v in box]
        except Exception:
            raise ValueError("Paste Crop (OreX): неверный формат crop_data, ожидается "
                             "((w, h), (left, top, right, bottom))")

        b_base, H, W, c_base = base_image.shape
        b_crop = paste_image.shape[0]
        device = base_image.device

        # 1. Масштаб рамки под размер базового изображения
        orig = getattr(crop_data, "orig_size", None)
        if orig and orig[0] > 0 and orig[1] > 0:
            sx, sy = W / float(orig[0]), H / float(orig[1])
        else:
            sx = sy = 1.0

        L = max(0, min(W - 1, int(round(left * sx))))
        T = max(0, min(H - 1, int(round(top * sy))))
        R = max(L + 1, min(W, int(round(right * sx))))
        B = max(T + 1, min(H, int(round(bottom * sy))))
        bw, bh = R - L, B - T

        # 2. Кроп -> размер рамки; отделяем альфу
        crop = paste_image.to(device=device, dtype=base_image.dtype)
        crop_rgb = crop[..., :3]
        crop_rgb = self._resize_nhwc(crop_rgb, bw, bh, resize_method)

        weight = torch.ones((b_crop, bh, bw), dtype=base_image.dtype, device=device)
        if crop.shape[-1] >= 4:
            alpha = self._resize_nhwc(crop[..., 3:4], bw, bh, resize_method)[..., 0]
            weight = weight * alpha

        # 3. Пользовательская маска (в пространстве кропа, 1 = вклеивать)
        if paste_mask is not None:
            m = paste_mask.to(device=device, dtype=base_image.dtype)
            if m.dim() == 2:
                m = m.unsqueeze(0)
            m = self._resize_nhwc(m.unsqueeze(-1), bw, bh, "bilinear")[..., 0]
            if m.shape[0] != b_crop:
                m = m[torch.arange(b_crop, device=device) % m.shape[0]]
            weight = weight * m

        # 4. Feather: растушёвываем только края, не лежащие на границе кадра
        if feather > 0:
            ry = self._ramp(bh, feather, T > 0, B < H, device).to(base_image.dtype)
            rx = self._ramp(bw, feather, L > 0, R < W, device).to(base_image.dtype)
            weight = weight * (ry[:, None] * rx[None, :]).unsqueeze(0)

        # 5. Батчи: размножаем по большему
        b_out = max(b_base, b_crop)
        idx_base = torch.arange(b_out, device=device) % b_base
        idx_crop = torch.arange(b_out, device=device) % b_crop

        out = base_image[idx_base].clone()
        w_sel = weight[idx_crop].unsqueeze(-1)            # [B, bh, bw, 1]
        region = out[:, T:B, L:R, :3]
        out[:, T:B, L:R, :3] = region * (1.0 - w_sel) + crop_rgb[idx_crop] * w_sel
        out = out.clamp(0.0, 1.0)

        full_mask = torch.zeros((b_out, H, W), dtype=base_image.dtype, device=device)
        full_mask[:, T:B, L:R] = w_sel[..., 0]

        return (out, full_mask)


NODE_CLASS_MAPPINGS = {"orex Paste Crop": OreXPasteCrop}
NODE_DISPLAY_NAME_MAPPINGS = {"orex Paste Crop": "📌Paste Crop (OreX)"}
