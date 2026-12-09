"""
OreX Remove Background RMBG 2.0 Int8 (universal)

Универсальный узел удаления фона: RMBG-2.0 (компактный INT8), BiRefNet, lucida и любые другие
совместимые модели из ComfyUI/models/background_removal/.
Universal background removal node: RMBG-2.0 (compact INT8), BiRefNet, lucida and any other
compatible model from ComfyUI/models/background_removal/.

Author: Pavel Korzhov (PaBoKor)

Что делает / What it does
    - Вход: IMAGE. Выход: IMAGE (RGBA или цветной фон), MASK (белое = объект) и MASK IMAGE
      (та же маска как трёхканальное изображение для предпросмотра).
    - Модель выбирается в списке model. RMBG-2.0 — это rmbg-2.0-int8.safetensors (так узел
      называл её и раньше, поэтому старые workflow открываются без изменений). Известные модели
      (RMBG-2.0, birefnet, lucida) при отсутствии файла один раз скачиваются с Hugging Face
      в ComfyUI/models/background_removal. Любой другой файл из этой папки (с учётом
      extra_model_paths.yaml) тоже можно выбрать.
    - Сжатые INT8-чекпойнты (в файле есть тензоры *.__orex_int8_scale) определяются автоматически
      и распаковываются при загрузке; обычные модели грузятся как есть.
    - Инференс берётся из ядра ComfyUI (comfy.bg_removal_model).
    - Настройки: sensitivity, process_res, mask_blur, mask_offset, invert_output,
      refine_foreground (Off / Multiply / Blur-Fusion / Multi-scale) с параметрами fg_*,
      unload_model, background (Alpha / Color) и background_color.
      Неиспользуемые в текущем режиме виджеты делает неактивными OreX_RMBGColor.js.
    - Input: IMAGE. Output: IMAGE (RGBA or solid-color background), MASK (white = subject) and
      MASK IMAGE (the same mask as a three-channel image for preview).
    - The model is chosen in the model list. RMBG-2.0 is rmbg-2.0-int8.safetensors (the node has
      always called it that, so old workflows open unchanged). Known models
      (RMBG-2.0, birefnet, lucida) are downloaded once from Hugging Face into
      ComfyUI/models/background_removal if the file is missing. Any other file from that folder
      (extra_model_paths.yaml is respected) can be selected too.
    - Compact INT8 checkpoints (the file contains *.__orex_int8_scale tensors) are detected
      automatically and dequantized on load; regular models are loaded as is.
    - Inference comes from the ComfyUI core (comfy.bg_removal_model).
    - Settings: sensitivity, process_res, mask_blur, mask_offset, invert_output,
      refine_foreground (Off / Multiply / Blur-Fusion / Multi-scale) with the fg_* parameters,
      unload_model, background (Alpha / Color) and background_color.
      Widgets the current mode does not use are grayed out by OreX_RMBGColor.js.
"""

import gc
import math
import os
import urllib.error
import urllib.request

import torch
import torch.nn.functional as F
import folder_paths

try:
    import comfy.model_management
    import comfy.utils
    from comfy.bg_removal_model import load_background_removal_model as _load_bg_model
    _IMPORT_ERROR = None
except Exception as e:  # старая версия ComfyUI без background removal / old ComfyUI build
    _load_bg_model = None
    _IMPORT_ERROR = e


# --------------------------------------------------------------------------- #
#  Настройки / Settings
# --------------------------------------------------------------------------- #
MODEL_FOLDER = "background_removal"
MODEL_LABEL = "RMBG-2.0"  # метка в списке; файл = MODEL_NAME / list label; file = MODEL_NAME
MODEL_NAME = "rmbg-2.0-int8.safetensors"
SCALE_SUFFIX = ".__orex_int8_scale"  # маркер INT8-тензоров масштаба / marker of INT8 scale tensors

# Модели, которые узел умеет скачивать сам. Остальные берутся только с диска.
# Models the node can download by itself. Any other file is only loaded from disk.
MODEL_URLS = {
    MODEL_NAME: "https://huggingface.co/OreX/Models2/resolve/main/RMBG/rmbg-2.0-int8.safetensors",
    "birefnet.safetensors": (
        "https://huggingface.co/Comfy-Org/BiRefNet/resolve/main/"
        "background_removal/birefnet.safetensors"
    ),
    # Официальная копия lucida для ComfyUI в репозитории Comfy-Org (может отставать от релизов автора).
    # Official ComfyUI copy of lucida in the Comfy-Org repo (may lag behind the author's releases).
    "lucida.safetensors": (
        "https://huggingface.co/Comfy-Org/BiRefNet/resolve/main/"
        "background_removal/lucida.safetensors"
    ),
}

LOG_PREFIX = "[OreX RMBG Int8]"

# Foreground color estimation / оценка цвета переднего плана
REFINE_MODES = ["Off", "Multiply", "Blur-Fusion", "Multi-scale"]
FG_EPS = 1e-5
FG_WEIGHT_POWER = 8.0  # Multi-scale: weight = (alpha / confidence) ** power, trusts only near-opaque pixels
FG_KEEP_RAMP = 0.1  # original pixels are kept from (confidence - ramp) up to confidence, smoothly
FG_SMALL_DIVIDER = 15  # Blur-Fusion: small window = large window / 15 (90 and 6 in the original paper code)
FG_DOWNSCALE_FROM = 48  # Blur-Fusion: windows above this size are computed on a reduced image (speed)
FG_DOWNSCALE_TARGET = 24  # ...so that the window on the reduced image is about this size
FG_MAX_LEVELS = 16

_OOM_ERROR = getattr(torch, "OutOfMemoryError", torch.cuda.OutOfMemoryError)

# Кэш загруженной модели, чтобы не читать большой файл с диска при каждом запуске.
# Cache of the loaded model so the large file isn't re-read from disk on every run.
_cache = {"key": None, "model": None}


# --------------------------------------------------------------------------- #
#  Список моделей и пути / Model list and paths
# --------------------------------------------------------------------------- #
def _model_choices():
    """RMBG-2.0 first (default), then every file in models/background_removal and the other
    downloadable models. The RMBG-2.0 file itself is shown only as the RMBG-2.0 label."""
    try:
        files = list(folder_paths.get_filename_list(MODEL_FOLDER))
    except Exception:
        files = []
    names = {name for name in files if name != MODEL_NAME}
    names.update(name for name in MODEL_URLS if name != MODEL_NAME)
    return [MODEL_LABEL, *sorted(names)]


def _file_name(selection):
    return MODEL_NAME if selection == MODEL_LABEL else selection


# --------------------------------------------------------------------------- #
#  Загрузка модели / Model download
# --------------------------------------------------------------------------- #
def _open_url(url, token=None):
    headers = {"User-Agent": "comfyui-OreX"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)


def _download(url, destination):
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    partial = destination + ".part"
    try:
        # The repos are public: go without a token first. A token forwarded to the
        # signed CDN redirect can make the CDN reject the request.
        try:
            response = _open_url(url)
        except urllib.error.HTTPError as error:
            if error.code not in (401, 403):
                raise
            from huggingface_hub import get_token
            token = get_token()
            if not token:
                raise
            response = _open_url(url, token)

        with response, open(partial, "wb") as output:
            total = int(response.headers.get("Content-Length") or 0)
            progress = comfy.utils.ProgressBar(total) if total else None
            done = 0
            next_log = 10
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                output.write(chunk)
                done += len(chunk)
                if progress:
                    progress.update_absolute(done, total)
                if total and done * 100 // total >= next_log:
                    print(f"{LOG_PREFIX} {done * 100 // total}% "
                          f"({done // (1024 * 1024)} / {total // (1024 * 1024)} MB)")
                    next_log += 10
        if total and done != total:
            raise IOError(f"incomplete download: {done} of {total} bytes")
        os.replace(partial, destination)
        print(f"{LOG_PREFIX} Готово / Done: {destination}")
    except Exception:
        if os.path.exists(partial):
            os.remove(partial)
        raise


def _resolve_path(file_name):
    """Path of the model file; downloads a known model if it is missing."""
    path = folder_paths.get_full_path(MODEL_FOLDER, file_name)
    if path and os.path.isfile(path):
        return path

    destination = os.path.join(folder_paths.models_dir, MODEL_FOLDER, file_name)
    if os.path.isfile(destination):
        return destination

    url = MODEL_URLS.get(file_name)
    if url is None:
        raise RuntimeError(
            f"{LOG_PREFIX} Файл модели не найден / Model file not found: {destination}"
        )
    page = url.replace("/resolve/", "/blob/")
    try:
        print(f"{LOG_PREFIX} Модель не найдена, скачиваю / Model not found, downloading:\n"
              f"    {page}\n    -> {destination}")
        _download(url, destination)
    except Exception as error:
        raise RuntimeError(
            f"{LOG_PREFIX} Ресурс для скачивания модели недоступен. "
            f"Скачайте модель вручную:\n{page}\n"
            f"и поместите файл сюда:\n{destination}\n\n"
            f"The model download resource is unavailable. Download it manually from:\n"
            f"{page}\nError: {error}"
        ) from error
    return destination


# --------------------------------------------------------------------------- #
#  Загрузка / выгрузка модели / Model loading and unloading
# --------------------------------------------------------------------------- #
def _dequantize(state):
    """If the checkpoint is INT8 (has *.__orex_int8_scale tensors), multiply each weight by its
    per-output-channel scale in place and drop the scale tensors. Returns True if it did.
    Если чекпойнт INT8 (есть тензоры *.__orex_int8_scale), умножает каждый вес на масштаб по
    выходному каналу прямо в словаре и удаляет тензоры масштаба. Возвращает True, если распаковал."""
    scale_names = [key for key in state if key.endswith(SCALE_SUFFIX)]
    for scale_name in scale_names:
        name = scale_name[:-len(SCALE_SUFFIX)]
        scale = state.pop(scale_name).float()
        tensor = state.get(name)
        if tensor is None:
            continue
        view = scale.view(scale.shape[0], *([1] * (tensor.ndim - 1)))
        # Straight to fp32: the BiRefNet model in ComfyUI runs in fp32 (load_state_dict casts).
        state[name] = tensor.float() * view
    return bool(scale_names)


def _load_model(selection):
    if _load_bg_model is None:
        raise RuntimeError(
            f"{LOG_PREFIX} Эта версия ComfyUI не содержит модуль background removal "
            f"(comfy.bg_removal_model). Обнови ComfyUI. / "
            f"This ComfyUI build has no background removal support. Please update ComfyUI. "
            f"({_IMPORT_ERROR})"
        )

    path = _resolve_path(_file_name(selection))
    key = (path, os.path.getmtime(path))
    if _cache["key"] == key and _cache["model"] is not None:
        return _cache["model"]

    # Drop the old model first so two models are never held at once.
    _cache.update(key=None, model=None)
    state = comfy.utils.load_torch_file(path)
    if _dequantize(state):
        print(f"{LOG_PREFIX} INT8-чекпойнт распакован / INT8 checkpoint dequantized: {path}")
    model = _load_bg_model(state)
    if model is None:
        raise RuntimeError(
            f"{LOG_PREFIX} Файл не является поддерживаемой моделью удаления фона / "
            f"The file is not a supported background removal model: {path}\n"
            f"Если это скачанная модель, удалите файл, и он скачается заново / "
            f"If it is a downloaded model, delete the file to have it re-downloaded."
        )
    _cache.update(key=key, model=model)
    return model


def _unload_model(model):
    """Really free the model: dropping Python references is not enough, because
    ComfyUI's model management still holds the patcher in current_loaded_models.
    Реально выгружает модель: одних удалённых ссылок мало, патчер остаётся в current_loaded_models."""
    _cache.update(key=None, model=None)
    try:
        patcher = model.patcher
        for loaded in list(comfy.model_management.current_loaded_models):
            if loaded.model is patcher:
                loaded.model_unload()
        comfy.model_management.cleanup_models()
    except Exception as error:
        print(f"{LOG_PREFIX} Целевая выгрузка не удалась / Targeted unload failed ({error}); "
              f"выгружаю все модели / unloading all models.")
        comfy.model_management.unload_all_models()
    gc.collect()
    comfy.model_management.soft_empty_cache()


# --------------------------------------------------------------------------- #
#  Фильтры маски / Matte filters
#  Gaussian blur and square dilation/erosion, batched, in float (no 8-bit
#  quantization), on GPU when available.
# --------------------------------------------------------------------------- #
def _filter_masks(masks, blur, offset):
    """masks: (B, H, W) float32 in 0..1 on CPU -> same shape on CPU."""
    masks = masks.detach().clamp(0, 1).float()
    if not blur and not offset:
        return masks

    device = comfy.model_management.get_torch_device()
    x = masks.to(device).unsqueeze(1)

    if blur:
        sigma = float(blur)
        radius = max(1, math.ceil(3 * sigma))
        coords = torch.arange(-radius, radius + 1, device=device, dtype=x.dtype)
        kernel = torch.exp(-(coords ** 2) / (2 * sigma ** 2))
        kernel = kernel / kernel.sum()
        x = F.pad(x, (radius, radius, 0, 0), mode="replicate")
        x = F.conv2d(x, kernel.view(1, 1, 1, -1))
        x = F.pad(x, (0, 0, radius, radius), mode="replicate")
        x = F.conv2d(x, kernel.view(1, 1, -1, 1))

    if offset:
        steps = abs(offset)
        size = 2 * steps + 1  # one separable pass == `steps` iterations of a 3x3 filter
        if offset < 0:
            x = -x
        x = F.max_pool2d(x, (1, size), stride=1, padding=(0, steps))
        x = F.max_pool2d(x, (size, 1), stride=1, padding=(steps, 0))
        if offset < 0:
            x = -x

    return x.squeeze(1).clamp(0, 1).cpu()


def _parse_color(value):
    text = str(value).strip().lstrip("#")
    if len(text) in (3, 4):
        text = "".join(ch * 2 for ch in text)
    if len(text) not in (6, 8) or any(ch not in "0123456789abcdefABCDEF" for ch in text):
        raise ValueError(
            f"{LOG_PREFIX} background_color должен быть в формате #RRGGBB (получено: {value!r}).\n\n"
            f"background_color must be #RRGGBB (got: {value!r})."
        )
    rgba = [int(text[i:i + 2], 16) / 255.0 for i in range(0, len(text), 2)]
    return rgba if len(rgba) == 4 else rgba + [1.0]


# --------------------------------------------------------------------------- #
#  Оценка цвета переднего плана / Foreground color estimation
#  All tensors are [1, C, H, W] float32 in 0..1.
#  Все тензоры [1, C, H, W] float32 в диапазоне 0..1.
# --------------------------------------------------------------------------- #
def _box_blur(x, size):
    """Separable box blur with a window of `size` pixels (replicate borders).

    Large windows are computed on a reduced image and scaled back: for the smooth
    low-frequency estimates used here this is visually the same and much faster.
    """
    size = max(1, int(size))
    if size % 2 == 0:
        size += 1
    if size == 1:
        return x

    height, width = x.shape[-2:]
    factor = 1
    if size > FG_DOWNSCALE_FROM:
        factor = max(1, size // FG_DOWNSCALE_TARGET)
    if factor > 1:
        small_size = (max(1, math.ceil(height / factor)), max(1, math.ceil(width / factor)))
        x = F.interpolate(x, size=small_size, mode="area")
        size = max(1, size // factor)
        if size % 2 == 0:
            size += 1

    if size > 1:
        radius = size // 2
        x = F.pad(x, (radius, radius, 0, 0), mode="replicate")
        x = F.avg_pool2d(x, (1, size), stride=1)
        x = F.pad(x, (0, 0, radius, radius), mode="replicate")
        x = F.avg_pool2d(x, (size, 1), stride=1)

    if factor > 1:
        x = F.interpolate(x, size=(height, width), mode="bilinear", align_corners=False)
    return x


def _blur_fusion_pass(image, foreground, background, alpha, size):
    """One Blur-Fusion step (Forte & Pitie, 'Approximate Fast Foreground Colour Estimation')."""
    channels = foreground.shape[1]
    stacked = torch.cat((foreground * alpha, background * (1.0 - alpha), alpha), dim=1)
    blurred = _box_blur(stacked, size)
    blurred_fa = blurred[:, :channels]
    blurred_b1a = blurred[:, channels:2 * channels]
    blurred_alpha = blurred[:, 2 * channels:]

    blurred_f = blurred_fa / (blurred_alpha + FG_EPS)
    blurred_b = blurred_b1a / ((1.0 - blurred_alpha) + FG_EPS)
    result = blurred_f + alpha * (image - alpha * blurred_f - (1.0 - alpha) * blurred_b)
    return result.clamp(0, 1), blurred_b


def _blur_fusion(image, alpha, radius_percent, iterations):
    """Pass 1 uses the large window; every further pass refines with the small window."""
    longest = max(image.shape[-2:])
    big = max(3, round(longest * radius_percent / 100.0))
    small = max(3, round(big / FG_SMALL_DIVIDER))
    foreground, background = _blur_fusion_pass(image, image, image, alpha, big)
    for _ in range(max(0, iterations - 1)):
        foreground, background = _blur_fusion_pass(image, foreground, background, alpha, small)
    return foreground


def _pyramid_down(x):
    height, width = x.shape[-2:]
    pad_h, pad_w = height % 2, width % 2
    if pad_h or pad_w:
        x = F.pad(x, (0, pad_w, 0, pad_h), mode="replicate")
    return F.avg_pool2d(x, 2)


def _multi_scale(image, alpha, confidence):
    """Push-pull (normalized convolution on a pyramid): colors are taken only from near-opaque
    pixels and spread outward; the farther a pixel is from them, the coarser the level it uses."""
    weight = (alpha / confidence).clamp(0, 1) ** FG_WEIGHT_POWER
    if float(weight.max()) < 1e-6:
        return image  # nothing is opaque enough to take colors from

    colors = [image * weight]
    weights = [weight]
    while min(colors[-1].shape[-2:]) > 1 and len(colors) < FG_MAX_LEVELS:
        colors.append(_pyramid_down(colors[-1]))
        weights.append(_pyramid_down(weights[-1]))

    eps = 1e-12
    result = colors[-1] / (weights[-1] + eps)
    for level in range(len(colors) - 2, -1, -1):
        estimate = colors[level] / (weights[level] + eps)
        trust = weights[level].clamp(0, 1)
        upper = F.interpolate(
            result, size=colors[level].shape[-2:], mode="bilinear", align_corners=False
        )
        result = trust * estimate + (1.0 - trust) * upper
    return result.clamp(0, 1)


def _estimate_on(device, rgb, alpha, method, radius_percent, iterations, confidence):
    with torch.inference_mode():
        image = rgb.to(device=device, dtype=torch.float32).permute(2, 0, 1).unsqueeze(0).contiguous()
        matte = alpha.to(device=device, dtype=torch.float32)[None, None].clamp(0, 1)

        if method == "Multi-scale":
            estimated = _multi_scale(image, matte, confidence)
        else:
            estimated = _blur_fusion(image, matte, radius_percent, iterations)
        estimated = torch.nan_to_num(estimated, nan=0.0).clamp(0, 1)

        # Near-opaque pixels keep their original color (no loss of detail inside the object).
        low = confidence - FG_KEEP_RAMP
        keep = ((matte - low) / FG_KEEP_RAMP).clamp(0, 1)
        keep = keep * keep * (3.0 - 2.0 * keep)
        result = keep * image + (1.0 - keep) * estimated
        return result[0].permute(1, 2, 0).contiguous().cpu()


def _estimate_foreground(rgb, alpha, method, radius_percent, iterations, confidence):
    """rgb [H, W, 3], alpha [H, W] (both on CPU) -> estimated foreground color [H, W, 3] on CPU."""
    device = comfy.model_management.get_torch_device()
    try:
        return _estimate_on(device, rgb, alpha, method, radius_percent, iterations, confidence)
    except _OOM_ERROR:
        print(
            f"{LOG_PREFIX} Не хватило памяти GPU для оценки цвета, считаю на CPU.\n"
            f"{LOG_PREFIX} Out of GPU memory during color estimation, falling back to CPU."
        )
        comfy.model_management.soft_empty_cache()
        return _estimate_on(
            torch.device("cpu"), rgb, alpha, method, radius_percent, iterations, confidence
        )


# --------------------------------------------------------------------------- #
#  Узел / Node
# --------------------------------------------------------------------------- #
class OreX_RMBG:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "The image (or batch) whose background will be removed.\n────────\nИзображение (или батч), у которого нужно удалить фон."}),
                "model": (_model_choices(), {
                    "default": MODEL_LABEL,
                    "tooltip": "Background removal model. Known models are downloaded automatically on first run into models/background_removal; any other file from that folder can be selected too.\n• RMBG-2.0 — compact INT8 RMBG-2.0 (rmbg-2.0-int8.safetensors, OreX); dequantized on load, saves disk space but not VRAM or time.\n• birefnet — general-purpose BiRefNet (Comfy-Org): people, hair, fur, objects, animals.\n• lucida — fine-tuned BiRefNet_HR (egeorcun): per the author, stronger on transparent materials, text and logos, illustrations, camouflage; 885 MB file.\n────────\nМодель удаления фона. Известные модели скачиваются сами при первом запуске в models/background_removal; можно выбрать и любой другой файл из этой папки.\n• RMBG-2.0 — компактный INT8-вариант RMBG-2.0 (rmbg-2.0-int8.safetensors, OreX); распаковывается при загрузке, экономит место на диске, но не VRAM и не время.\n• birefnet — универсальная BiRefNet (Comfy-Org): люди, волосы, шерсть, предметы, животные.\n• lucida — дообученная BiRefNet_HR (egeorcun): по описанию автора, лучше справляется с прозрачными материалами, текстом и логотипами, иллюстрациями, камуфляжем; файл 885 МБ.",
                }),
            },
            "optional": {
                "sensitivity": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01, "tooltip": "Matte sensitivity. A lower value expands bright and semi-transparent foreground areas.\n────────\nЧувствительность маски. Меньшее значение расширяет светлые и полупрозрачные области переднего плана."}),
                "process_res": ("INT", {"default": 1024, "min": 256, "max": 2048, "step": 128, "tooltip": "Resolution the model processes the image at. 1024 is the stock ComfyUI value and gives the same result as the stock Remove Background node; other values are slower or faster and may change fine detail depending on the model. The matte is scaled back to the original image size.\n────────\nРазрешение, на котором модель обрабатывает изображение. 1024 — значение по умолчанию в ComfyUI, результат совпадает со стандартным узлом Remove Background; другие значения медленнее или быстрее и могут менять мелкие детали в зависимости от модели. Маска масштабируется обратно до размера исходного изображения."}),
                "mask_blur": ("INT", {"default": 0, "min": 0, "max": 64, "step": 1, "tooltip": "Matte blur radius in pixels, used to soften its edges.\n────────\nРадиус размытия маски в пикселях для смягчения её краёв."}),
                "mask_offset": ("INT", {"default": 0, "min": -64, "max": 64, "step": 1, "tooltip": "Expands or contracts the matte in pixels: positive values expand it, negative values contract it.\n────────\nРасширение или сжатие маски в пикселях: положительное значение расширяет, отрицательное сжимает."}),
                "invert_output": ("BOOLEAN", {"default": False, "tooltip": "Invert the matte so the background becomes the foreground and vice versa.\n────────\nИнвертировать маску: фон станет передним планом, а передний план — фоном."}),
                "refine_foreground": (REFINE_MODES, {"default": "Off", "tooltip": "Foreground color cleanup on semi-transparent edges.\nOff: the foreground color is left as is.\nMultiply: multiplies the foreground RGB by the matte. Alpha mode only: in Color mode the composite already multiplies by the matte, so it gives the same result as Off.\nBlur-Fusion: estimates the real object color from blurred neighbors and corrects each pixel with the compositing equation. Better for veils, tulle, glass and other semi-transparent objects.\nMulti-scale: takes colors only from nearly opaque object pixels and spreads them outward through an image pyramid. Best for hair, fur and fine edges around an opaque object.\nBlur-Fusion and Multi-scale use the final matte (after sensitivity, blur, offset and invert). In Alpha mode their output RGB is straight (not premultiplied by alpha); in Color mode the result is foreground*alpha + color*(1-alpha). The fg_* parameters below work only with these two methods.\n────────\nОчистка цвета переднего плана на полупрозрачных краях.\nOff: цвет переднего плана не меняется.\nMultiply: умножает RGB переднего плана на маску. Только для режима Alpha: в режиме Color композит и так умножает на маску, поэтому результат такой же, как у Off.\nBlur-Fusion: оценивает настоящий цвет объекта по размытым соседям и корректирует каждый пиксель по уравнению композитинга. Лучше для вуалей, тюля, стекла и других полупрозрачных объектов.\nMulti-scale: берёт цвет только у почти непрозрачных пикселей объекта и распространяет его наружу через пирамиду изображений. Лучше всего для волос, шерсти и тонких краёв вокруг непрозрачного объекта.\nBlur-Fusion и Multi-scale используют итоговую маску (после sensitivity, blur, offset и invert). В режиме Alpha их RGB на выходе непремультиплицированный (без умножения на alpha); в режиме Color результат равен foreground*alpha + color*(1-alpha). Параметры fg_* ниже работают только с этими двумя методами."}),
                "fg_radius": ("FLOAT", {"default": 8.0, "min": 0.5, "max": 30.0, "step": 0.5, "tooltip": "Works only when refine_foreground is Blur-Fusion; ignored otherwise. Size of the large averaging window as a percentage of the longer image side (8 is about 90 px on a 1024 px image). Larger values take color from farther away; smaller values keep it more local. The small refinement window is derived from it automatically.\n────────\nРаботает только при refine_foreground = Blur-Fusion, иначе игнорируется. Размер большого окна усреднения в процентах от большей стороны изображения (8 — это примерно 90 px на изображении 1024 px). Большее значение берёт цвет издалека, меньшее — остаётся более локальным. Малое окно уточнения вычисляется из него автоматически."}),
                "fg_iterations": ("INT", {"default": 2, "min": 1, "max": 6, "step": 1, "tooltip": "Works only when refine_foreground is Blur-Fusion; ignored otherwise. Number of passes: 1 is the large-window pass only; each further pass refines the result with the small window. 2 matches the original method.\n────────\nРаботает только при refine_foreground = Blur-Fusion, иначе игнорируется. Количество проходов: 1 — только проход большим окном; каждый следующий проход уточняет результат малым окном. 2 соответствует исходному методу."}),
                "fg_confidence": ("FLOAT", {"default": 0.95, "min": 0.5, "max": 1.0, "step": 0.01, "tooltip": "Works only when refine_foreground is Blur-Fusion or Multi-scale; ignored otherwise. Matte value from which a pixel is considered solid object and keeps its original color (with a smooth 0.1 transition below it). In Multi-scale it is also the level above which pixels are fully trusted as a color source. Lower it for objects that are semi-transparent as a whole (veils).\n────────\nРаботает только при refine_foreground = Blur-Fusion или Multi-scale, иначе игнорируется. Значение маски, начиная с которого пиксель считается плотным объектом и сохраняет исходный цвет (с плавным переходом в 0.1 ниже этого значения). В Multi-scale это также уровень, выше которого пиксели полностью считаются источником цвета. Уменьшайте для объектов, полупрозрачных целиком (вуали)."}),
                "unload_model": ("BOOLEAN", {"default": False, "tooltip": "Remove the model from the cache after processing to free memory. The next run will load it again.\n────────\nВыгрузить модель из кэша после обработки, чтобы освободить память. Следующий запуск потребует повторной загрузки."}),
                "background": (["Alpha", "Color"], {"default": "Alpha", "tooltip": "Alpha keeps the background transparent. Color replaces it with the solid background_color value.\n────────\nAlpha сохраняет прозрачный фон. Color заменяет фон сплошным цветом из background_color."}),
                "background_color": ("STRING", {"default": "#222222", "dynamicPrompts": False, "tooltip": "The replacement background color used in Color mode, as #RRGGBB. You can type it here or pick it with the color picker below the field. It is ignored in Alpha mode.\n────────\nЦвет нового фона в режиме Color в формате #RRGGBB. Его можно вписать здесь или выбрать палитрой под полем. В режиме Alpha не используется."}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK", "IMAGE")
    RETURN_NAMES = ("IMAGE", "MASK", "MASK IMAGE")
    OUTPUT_TOOLTIPS = (
        "Image with a transparent or solid-color background.\n────────\nИзображение с прозрачным или цветным фоном.",
        "Matte: white is kept and black is removed.\n────────\nМаска: белое сохраняется, чёрное удаляется.",
        "The same matte converted to a three-channel image for preview.\n────────\nТа же маска, преобразованная в трёхканальное изображение для предпросмотра.",
    )
    FUNCTION = "remove_background"
    CATEGORY = "OreX/Image"
    DESCRIPTION = (
        "Universal background removal: RMBG-2.0 (compact INT8), BiRefNet, lucida or any compatible "
        "model from ComfyUI/models/background_removal. Matte adjustments and optional foreground "
        "color cleanup on semi-transparent edges (Multiply, Blur-Fusion or Multi-scale)."
        "\n────────\n"
        "Универсальное удаление фона: RMBG-2.0 (компактный INT8), BiRefNet, lucida или любая "
        "совместимая модель из ComfyUI/models/background_removal. Настройка маски и необязательная "
        "очистка цвета переднего плана на полупрозрачных краях (Multiply, Blur-Fusion или Multi-scale)."
    )

    def remove_background(
        self, image, model, sensitivity=1.0, process_res=1024, mask_blur=0,
        mask_offset=0, invert_output=False, refine_foreground="Off",
        fg_radius=8.0, fg_iterations=2, fg_confidence=0.95,
        unload_model=False, background="Alpha", background_color="#222222",
    ):
        # Validate the color before the (expensive) inference, not after it.
        color_rgb = _parse_color(background_color)[:3] if background == "Color" else None

        rmbg = _load_model(model)
        with torch.inference_mode():
            masks = rmbg.encode_image(image, image_size=int(process_res)).float().cpu()

        masks = _filter_masks((masks * (2.0 - sensitivity)).clamp(0, 1), mask_blur, mask_offset)
        if invert_output:
            masks = 1.0 - masks

        rgb = image[..., :3].detach().cpu().float()
        alpha = masks.unsqueeze(-1)  # (B, H, W, 1)
        if refine_foreground == "Multiply":
            # In Color mode the composite below already multiplies by alpha: multiplying here
            # too would apply the matte twice (alpha squared) and darken the edges.
            foreground = rgb if background == "Color" else rgb * alpha
        elif refine_foreground in ("Blur-Fusion", "Multi-scale"):
            # Real foreground color estimation by the final matte.
            foreground = torch.stack([
                _estimate_foreground(
                    rgb[i], masks[i], refine_foreground, fg_radius, fg_iterations, fg_confidence
                )
                for i in range(rgb.shape[0])
            ]).to(rgb.dtype)
        else:
            foreground = rgb

        if background == "Color":
            color = torch.tensor(color_rgb, dtype=rgb.dtype)
            output = foreground * alpha + color * (1.0 - alpha)
        else:
            output = torch.cat((foreground, alpha.to(foreground.dtype)), dim=-1)
        # contiguous(): an expanded view (stride 0) breaks downstream in-place operations.
        mask_image = alpha.expand(-1, -1, -1, 3).contiguous()

        if unload_model:
            _unload_model(rmbg)
            del rmbg
        return output.to(image), masks.to(image), mask_image.to(image)


NODE_CLASS_MAPPINGS = {"OreX RMBG Int8": OreX_RMBG}
NODE_DISPLAY_NAME_MAPPINGS = {"OreX RMBG Int8": "🪄 Remove Background RMBG 2.0 Int8 (OreX)"}
