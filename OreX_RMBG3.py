"""RMBG-3.0 background removal using ComfyUI's native Fibo2 pipeline.

refine_foreground is a dropdown: Off, Multiply (RGB x matte), Blur-Fusion and Multi-scale
(real foreground color estimation on semi-transparent edges).

RMBG-3.0: удаление фона через нативный пайплайн Fibo2 в ComfyUI.

refine_foreground — выпадающий список: Off, Multiply (RGB x маска), Blur-Fusion и Multi-scale
(настоящая оценка цвета переднего плана на полупрозрачных краях).
"""

import gc
import json
import math
import os
import shutil
from functools import lru_cache

import torch
import torch.nn.functional as F

import comfy.model_management
import comfy.samplers
import comfy.sd
import comfy.text_encoders.fibo2
import comfy.utils
import folder_paths
import node_helpers
import nodes


MODEL_NAME = "rmbg_3.0_int8_convrot.safetensors"
MODEL_FOLDER = "diffusion_models"  # default location and download target
FALLBACK_FOLDER = "background_removal"  # also searched, but never downloaded into
MODEL_EXTENSIONS = (".safetensors", ".sft", ".ckpt", ".pt", ".pth", ".bin")
DOWNLOAD_LABEL = "Download rmbg_3.0_int8_convrot"
MODEL_REPO = "OreX/Models2"
MODEL_REPO_FILE = "RMBG/rmbg_3.0_int8_convrot.safetensors"
MODEL_RESOURCE = f"https://huggingface.co/{MODEL_REPO}/blob/main/{MODEL_REPO_FILE}"
INSTRUCTION = (
    "Generate a detailed grayscale alpha matte. Map the opaque foreground to white and the "
    "background to black. Produce soft, anti-aliased grayscale gradients at the edges of the "
    "subject to represent fine details and transparency."
)
LOG_PREFIX = "[OreX RMBG 3.0]"
SEED_MASK = 0xFFFFFFFFFFFFFFFF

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

_cache = {"key": None, "model": None}


def _models_root(folder):
    """Always <ComfyUI>/models/<folder> (works through a symlinked models folder)."""
    return os.path.join(folder_paths.models_dir, folder)


def _list_models(folder):
    """Model files under <ComfyUI>/models/<folder>, relative paths with forward slashes."""
    base = _models_root(folder)
    names = []
    for root, _dirs, files in os.walk(base, followlinks=True):
        for file_name in files:
            if file_name.lower().endswith(MODEL_EXTENSIONS):
                relative = os.path.relpath(os.path.join(root, file_name), base)
                names.append(relative.replace(os.sep, "/"))
    return sorted(names)


def _download(destination):
    """Download via huggingface_hub: resumable, safe on redirects, honors HF_ENDPOINT and the saved token."""
    from huggingface_hub import hf_hub_download

    directory = os.path.dirname(destination)
    os.makedirs(directory, exist_ok=True)
    temp_dir = os.path.join(directory, ".orex_rmbg_download")
    # temp_dir is kept on failure, so the next attempt resumes the partial download.
    downloaded = hf_hub_download(repo_id=MODEL_REPO, filename=MODEL_REPO_FILE, local_dir=temp_dir)
    os.replace(downloaded, destination)
    shutil.rmtree(temp_dir, ignore_errors=True)


def _find_local_model():
    for folder in (MODEL_FOLDER, FALLBACK_FOLDER):
        for root, _dirs, files in os.walk(_models_root(folder), followlinks=True):
            if MODEL_NAME in files:
                return os.path.join(root, MODEL_NAME)
    return None


def _model_path(model_name):
    if model_name == DOWNLOAD_LABEL:
        local = _find_local_model()
        if local:
            return local
        path = os.path.join(_models_root(MODEL_FOLDER), MODEL_NAME)
        try:
            print(f"{LOG_PREFIX} Model not found. Downloading: {MODEL_RESOURCE}")
            _download(path)
        except Exception as error:
            raise RuntimeError(
                f"{LOG_PREFIX} Ресурс для скачивания модели недоступен. "
                f"Скачайте модель вручную:\n{MODEL_RESOURCE}\n"
                f"и поместите файл сюда:\n{path}\n\n"
                f"The model download resource is unavailable. Download it manually from:\n"
                f"{MODEL_RESOURCE}\nError: {error}"
            ) from error
        return path

    path = os.path.join(_models_root("diffusion_models"), model_name)
    if os.path.isfile(path):
        return path
    raise RuntimeError(f"{LOG_PREFIX} Model not found / Модель не найдена:\n{path}")


def _load_model(model_name):
    path = _model_path(model_name)
    key = (path, os.path.getmtime(path))
    if _cache["key"] != key or _cache["model"] is None:
        # Drop the old model first so two models are never held at once,
        # and never leave a key in the cache without a valid model.
        _cache.update(key=None, model=None)
        patcher = comfy.sd.load_diffusion_model(path, model_options={})
        if patcher is None:
            raise RuntimeError(f"{LOG_PREFIX} Не удалось загрузить модель: {path}")
        _cache.update(key=key, model=patcher)
    return _cache["model"]


@lru_cache(maxsize=128)
def _trained_size(aspect_ratio, processing_resolution):
    area = processing_resolution * processing_resolution
    sizes = (
        (w, h)
        for w in range(64, 2 * area // 64, 16)
        for h in range(
            max(64, 16 * math.ceil(0.9 * area / w / 16)),
            16 * math.floor(1.1 * area / w / 16) + 1,
            16,
        )
    )
    return min(
        sizes,
        key=lambda size: (
            round(1 - min(size[0] / size[1] / aspect_ratio, aspect_ratio * size[1] / size[0]), 9),
            abs(size[0] * size[1] - area),
            -size[0],
        ),
    )


def _filter_mask(mask, blur, offset):
    """Gaussian blur and square dilation/erosion in float (no 8-bit quantization), on GPU when available."""
    mask = mask.detach().clamp(0, 1).float()
    if not blur and not offset:
        return mask.cpu()

    device = comfy.model_management.get_torch_device()
    x = mask.to(device)[None, None]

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
        size = 2 * steps + 1  # one pooling pass == `steps` iterations of a 3x3 filter
        if offset > 0:
            x = F.max_pool2d(x, size, stride=1, padding=steps)
        else:
            x = -F.max_pool2d(-x, size, stride=1, padding=steps)

    return x[0, 0].clamp(0, 1).cpu()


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


def _make_conditioning(clip, vae, image, prompt, negative_base):
    tokens = clip.tokenize(json.dumps({"edit_instruction": prompt}), images=[image])
    positive = clip.encode_from_tokens_scheduled(tokens)
    reference_latent = vae.encode(image)
    values = {"reference_latents": [reference_latent]}
    positive = node_helpers.conditioning_set_values(positive, values, append=True)
    negative = node_helpers.conditioning_set_values(negative_base, values, append=True)
    return positive, negative


# ---------------------------------------------------------------------------
# Foreground color estimation. All tensors are [1, C, H, W] float32 in 0..1.
# Оценка цвета переднего плана. Все тензоры [1, C, H, W] float32 в диапазоне 0..1.
# ---------------------------------------------------------------------------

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


class OreX_RMBG3:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ([DOWNLOAD_LABEL, *_list_models("diffusion_models")], {
                    "default": DOWNLOAD_LABEL,
                    "tooltip": "Download rmbg_3.0_int8_convrot uses the local file from models/diffusion_models or models/background_removal if present; otherwise it downloads it from OreX/Models2 into models/diffusion_models. You can also select any other model from models/diffusion_models, including subfolders.\n────────\nDownload rmbg_3.0_int8_convrot использует локальный файл из models/diffusion_models или models/background_removal, если он есть; иначе скачивает его из OreX/Models2 в models/diffusion_models. Также можно выбрать любую другую модель из models/diffusion_models, включая подпапки.",
                }),
                "image": ("IMAGE", {"tooltip": "The image whose background will be removed.\n────────\nИзображение, у которого нужно удалить фон."}),
                "clip": ("CLIP", {"tooltip": "Fibo2 text and vision encoder. Connect qwen3vl_4b_int8_convrot.safetensors from a Load CLIP node.\n────────\nТекстовый и визуальный энкодер Fibo2. Подключите qwen3vl_4b_int8_convrot.safetensors из узла Load CLIP."}),
                "vae": ("VAE", {"tooltip": "Fibo2 VAE. Connect flux2-vae.safetensors from a Load VAE node.\n────────\nVAE модели Fibo2. Подключите flux2-vae.safetensors из узла Load VAE."}),
                "seed": ("INT", {"default": 0, "min": 0, "max": 0xFFFFFFFFFFFFFFFF, "control_after_generate": True, "tooltip": "The initial number used to generate the matte. The same seed produces a reproducible result.\n────────\nНачальное число генерации маски. Одинаковый seed даёт воспроизводимый результат."}),
                "steps": ("INT", {"default": 4, "min": 1, "max": 10000, "step": 1, "tooltip": "Number of diffusion sampling steps. RMBG-3.0 was distilled for 4 steps.\n────────\nКоличество шагов диффузионного сэмплирования. RMBG-3.0 дистиллирована для 4 шагов."}),
                "cfg": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 100.0, "step": 0.1, "round": 0.01, "tooltip": "Classifier-Free Guidance scale. The official RMBG-3.0 value is 1.0.\n────────\nСила Classifier-Free Guidance. Официальное значение RMBG-3.0 — 1.0."}),
                "sampler_name": (comfy.samplers.KSampler.SAMPLERS, {"default": "euler", "tooltip": "Sampling algorithm. The current official-compatible default is euler.\n────────\nАлгоритм сэмплирования. Текущее совместимое значение по умолчанию — euler."}),
                "scheduler": (comfy.samplers.KSampler.SCHEDULERS, {"default": "simple", "tooltip": "Noise sigma scheduler. The current official-compatible default is simple.\n────────\nПланировщик сигм шума. Текущее совместимое значение по умолчанию — simple."}),
                "prompt": ("STRING", {"default": INSTRUCTION, "multiline": True, "dynamicPrompts": False, "tooltip": "Alpha-matte instruction. The default is the exact fixed prompt used by RMBG-3.0 training; changing it may produce an incorrect or colored result.\n────────\nИнструкция для альфа-маски. По умолчанию используется точный фиксированный промпт обучения RMBG-3.0; его изменение может дать неправильный или цветной результат."}),
                "processing_resolution": ("INT", {"default": 1024, "min": 256, "max": 2048, "step": 64, "tooltip": "Target processing resolution. 1024 means approximately one megapixel; width and height are adapted to the source aspect ratio and multiples of 16.\n────────\nЦелевое разрешение обработки. 1024 означает примерно один мегапиксель; ширина и высота подбираются под пропорции исходника и кратность 16."}),
            },
            "optional": {
                "sensitivity": ("FLOAT", {"default": 1.0, "min": 0.0, "max": 1.0, "step": 0.01, "tooltip": "Matte sensitivity. A lower value expands bright and semi-transparent foreground areas.\n────────\nЧувствительность маски. Меньшее значение расширяет светлые и полупрозрачные области переднего плана."}),
                "mask_blur": ("INT", {"default": 0, "min": 0, "max": 64, "step": 1, "tooltip": "Matte blur radius in pixels, used to soften its edges.\n────────\nРадиус размытия маски в пикселях для смягчения её краёв."}),
                "mask_offset": ("INT", {"default": 0, "min": -64, "max": 64, "step": 1, "tooltip": "Expands or contracts the matte in pixels: positive values expand it, negative values contract it.\n────────\nРасширение или сжатие маски в пикселях: положительное значение расширяет, отрицательное сжимает."}),
                "invert_output": ("BOOLEAN", {"default": False, "tooltip": "Invert the matte so the background becomes the foreground and vice versa.\n────────\nИнвертировать маску: фон станет передним планом, а передний план — фоном."}),
                "refine_foreground": (REFINE_MODES, {"default": "Off", "tooltip": "Foreground color cleanup on semi-transparent edges.\nOff: the foreground color is left as is.\nMultiply: multiplies the foreground RGB by the matte (the previous refine_foreground behavior). Alpha mode only: in Color mode the composite already multiplies by the matte, so it gives the same result as Off.\nBlur-Fusion: estimates the real object color from blurred neighbors and corrects each pixel with the compositing equation. Better for veils, tulle, glass and other semi-transparent objects.\nMulti-scale: takes colors only from nearly opaque object pixels and spreads them outward through an image pyramid. Best for hair, fur and fine edges around an opaque object.\nBlur-Fusion and Multi-scale use the final matte (after sensitivity, blur, offset and invert). In Alpha mode their output RGB is straight (not premultiplied by alpha); in Color mode the result is foreground*alpha + color*(1-alpha). The fg_* parameters below work only with these two methods.\n────────\nОчистка цвета переднего плана на полупрозрачных краях.\nOff: цвет переднего плана не меняется.\nMultiply: умножает RGB переднего плана на маску (прежнее поведение refine_foreground). Только для режима Alpha: в режиме Color композит и так умножает на маску, поэтому результат такой же, как у Off.\nBlur-Fusion: оценивает настоящий цвет объекта по размытым соседям и корректирует каждый пиксель по уравнению композитинга. Лучше для вуалей, тюля, стекла и других полупрозрачных объектов.\nMulti-scale: берёт цвет только у почти непрозрачных пикселей объекта и распространяет его наружу через пирамиду изображений. Лучше всего для волос, шерсти и тонких краёв вокруг непрозрачного объекта.\nBlur-Fusion и Multi-scale используют итоговую маску (после sensitivity, blur, offset и invert). В режиме Alpha их RGB на выходе непремультиплицированный (без умножения на alpha); в режиме Color результат равен foreground*alpha + color*(1-alpha). Параметры fg_* ниже работают только с этими двумя методами."}),
                "fg_radius": ("FLOAT", {"default": 8.0, "min": 0.5, "max": 30.0, "step": 0.5, "tooltip": "Works only when refine_foreground is Blur-Fusion; ignored otherwise. Size of the large averaging window as a percentage of the longer image side (8 is about 90 px on a 1024 px image). Larger values take color from farther away; smaller values keep it more local. The small refinement window is derived from it automatically.\n────────\nРаботает только при refine_foreground = Blur-Fusion, иначе игнорируется. Размер большого окна усреднения в процентах от большей стороны изображения (8 — это примерно 90 px на изображении 1024 px). Большее значение берёт цвет издалека, меньшее — остаётся более локальным. Малое окно уточнения вычисляется из него автоматически."}),
                "fg_iterations": ("INT", {"default": 2, "min": 1, "max": 6, "step": 1, "tooltip": "Works only when refine_foreground is Blur-Fusion; ignored otherwise. Number of passes: 1 is the large-window pass only; each further pass refines the result with the small window. 2 matches the original method.\n────────\nРаботает только при refine_foreground = Blur-Fusion, иначе игнорируется. Количество проходов: 1 — только проход большим окном; каждый следующий проход уточняет результат малым окном. 2 соответствует исходному методу."}),
                "fg_confidence": ("FLOAT", {"default": 0.95, "min": 0.5, "max": 1.0, "step": 0.01, "tooltip": "Works only when refine_foreground is Blur-Fusion or Multi-scale; ignored otherwise. Matte value from which a pixel is considered solid object and keeps its original color (with a smooth 0.1 transition below it). In Multi-scale it is also the level above which pixels are fully trusted as a color source. Lower it for objects that are semi-transparent as a whole (veils).\n────────\nРаботает только при refine_foreground = Blur-Fusion или Multi-scale, иначе игнорируется. Значение маски, начиная с которого пиксель считается плотным объектом и сохраняет исходный цвет (с плавным переходом в 0.1 ниже этого значения). В Multi-scale это также уровень, выше которого пиксели полностью считаются источником цвета. Уменьшайте для объектов, полупрозрачных целиком (вуали)."}),
                "unload_model": ("BOOLEAN", {"default": False, "tooltip": "Remove RMBG‑3.0 from the cache after processing to free memory. The next run will load it again.\n────────\nВыгрузить RMBG‑3.0 из кэша после обработки, чтобы освободить память. Следующий запуск потребует повторной загрузки."}),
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
        "RMBG-3.0 Int8 ConvRot: generative alpha matting with configurable Fibo2 sampling settings "
        "and optional foreground color cleanup on semi-transparent edges (Multiply, Blur-Fusion or Multi-scale)."
        "\n────────\n"
        "RMBG-3.0 Int8 ConvRot: генеративный альфа-маттинг с настраиваемыми параметрами сэмплирования Fibo2 "
        "и необязательной очисткой цвета переднего плана на полупрозрачных краях (Multiply, Blur-Fusion или Multi-scale)."
    )

    def remove_background(
        self, model, image, clip, vae, seed, steps, cfg, sampler_name, scheduler,
        prompt, processing_resolution, sensitivity=1.0, mask_blur=0,
        mask_offset=0, invert_output=False, refine_foreground="Off",
        fg_radius=8.0, fg_iterations=2, fg_confidence=0.95,
        unload_model=False, background="Alpha", background_color="#222222",
    ):
        # Validate the color before the (expensive) generation, not after it.
        color_rgb = _parse_color(background_color)[:3] if background == "Color" else None

        patcher = _load_model(model)
        masks = []
        with torch.inference_mode():
            # The empty negative prompt does not depend on the image: encode it once per batch.
            negative_base = clip.encode_from_tokens_scheduled(clip.tokenize(""))

            for index, source in enumerate(image[..., :3]):
                source = source.unsqueeze(0)
                original_height, original_width = source.shape[1:3]
                width, height = _trained_size(
                    original_width / original_height, processing_resolution
                )
                # "disabled" = plain stretch (no center crop). The size already matches the aspect
                # ratio to within one 16 px step, and the matte is stretched back the same way,
                # so the mask stays geometrically aligned with the source.
                prepared = comfy.utils.common_upscale(
                    source.movedim(-1, 1), width, height, "lanczos", "disabled"
                ).movedim(1, -1)
                positive, negative = _make_conditioning(
                    clip, vae, prepared, prompt, negative_base
                )
                latent = {
                    "samples": torch.zeros(
                        [1, 128, height // 16, width // 16],
                        device=comfy.model_management.intermediate_device(),
                    )
                }
                sampled = nodes.common_ksampler(
                    patcher, (seed + index) & SEED_MASK, steps, cfg, sampler_name, scheduler,
                    positive, negative, latent, denoise=1.0,
                )[0]
                matte_rgb = vae.decode(sampled["samples"])[..., :3].clamp(0, 1)
                matte = (
                    matte_rgb[..., 0] * 0.299
                    + matte_rgb[..., 1] * 0.587
                    + matte_rgb[..., 2] * 0.114
                )
                # Float resize of a single channel (common_upscale/lanczos goes through 8-bit PIL
                # images and expects 3 channels).
                matte = F.interpolate(
                    matte.unsqueeze(1).float(),
                    size=(original_height, original_width),
                    mode="bicubic",
                    align_corners=False,
                    antialias=True,
                ).clamp(0, 1)[0, 0]
                masks.append(_filter_mask(
                    (matte * (2.0 - sensitivity)).clamp(0, 1), mask_blur, mask_offset
                ))

        masks = torch.stack(masks)
        if invert_output:
            masks = 1.0 - masks

        rgb = image[..., :3].cpu()
        alpha = masks.unsqueeze(-1)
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
            _cache.update(key=None, model=None)
            del patcher
            gc.collect()
            cleanup = getattr(comfy.model_management, "cleanup_models", None)
            if cleanup:
                cleanup()
            comfy.model_management.soft_empty_cache()
        return output.to(image), masks.to(image), mask_image.to(image)


NODE_CLASS_MAPPINGS = {"OreX RMBG 3.0": OreX_RMBG3}
NODE_DISPLAY_NAME_MAPPINGS = {"OreX RMBG 3.0": "🪄 Remove Background RMBG 3.0 (OreX)"}