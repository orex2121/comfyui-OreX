import torch
import numpy as np
from PIL import Image
import folder_paths
import os
import random
import string
import torch.nn.functional as F


class CropData(tuple):
    """
    Совместим с WAS CROP_DATA: ведёт себя как обычный кортеж
        ((crop_w, crop_h), (left, top, right, bottom))
    но дополнительно несёт атрибут orig_size = (orig_w, orig_h) - размер изображения,
    с которого делался кроп. Благодаря ему Paste Crop (OreX) может вклеивать кроп
    в изображение ДРУГОГО размера (например, в апскейленный оригинал).
    """

    def __new__(cls, size, box, orig_size):
        obj = super().__new__(cls, (size, box))
        obj.orig_size = orig_size
        return obj

    def __getnewargs__(self):
        return (self[0], self[1], self.orig_size)


class OreXCrop:
    """
    A professional ComfyUI node for interactive high-precision cropping.
    Provides a canvas-based interface for visual selection.
    Inputs are now percentages (0-100).

    Выходы:
      image      - RGB изображение (3 канала), как раньше
      mask       - маска (конвенция ComfyUI: 1 = прозрачно)
      width/height
      image_rgba - RGBA изображение с сохранённой прозрачностью
      crop_data  - данные рамки для обратной вклейки (формат совместим с WAS CROP_DATA):
                   ((crop_w, crop_h), (left, top, right, bottom))
                   crop_w/crop_h и left/top/right/bottom - в пикселях ИСХОДНОГО изображения
                   (right/bottom - абсолютные координаты правого/нижнего края, не отступы).
                   Дополнительно несёт .orig_size = (w, h) исходного изображения.
    """

    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "image": ("IMAGE",),
                "crop_left": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 100.0, "step": 0.1}),
                "crop_right": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 100.0, "step": 0.1}),
                "crop_top": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 100.0, "step": 0.1}),
                "crop_bottom": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 100.0, "step": 0.1}),
            },
            "optional": {
                "width": ("INT", {"default": 512, "min": 0, "max": 16384, "step": 1}),
                "height": ("INT", {"default": 512, "min": 0, "max": 16384, "step": 1}),
                "multiplicity": ("INT", {"default": 16, "min": 1, "max": 64, "step": 1}),
                "resolution (MP)": ("FLOAT", {"default": 0.0, "min": 0.0, "max": 100.0, "step": 0.01}),
                "upscale_method": (["nearest-exact", "bilinear", "area", "bicubic", "lanczos"], {"default": "bicubic"}),
                "aspect_ratio": ("STRING", {"default": "Custom"}),
                "ratio_lock": ("BOOLEAN", {"default": False, "label_on": "🟢 ENABLED", "label_off": "🔴 DISABLED"}),
                "mask": ("MASK",),
            }
        }

    RETURN_TYPES = ("IMAGE", "MASK", "INT", "INT", "IMAGE", "CROP_DATA")
    RETURN_NAMES = ("image", "mask", "width", "height", "image_rgba", "crop_data")
    RETURN_TOOLTIPS = (
        "Cropped RGB image resized to the target size.\n────────\nОбрезанное RGB-изображение, приведённое к целевому размеру.",
        "Mask of the crop (1 = transparent, ComfyUI convention). Combines the input mask and the image's own alpha.\n────────\nМаска кропа (1 = прозрачно, конвенция ComfyUI). Объединяет входную маску и собственную альфу изображения.",
        "Output width in pixels.\n────────\nШирина результата в пикселях.",
        "Output height in pixels.\n────────\nВысота результата в пикселях.",
        "RGBA version of the crop with transparency preserved.\n────────\nRGBA-версия кропа с сохранённой прозрачностью.",
        "Crop box for pasting the processed crop back. Paste Crop (OreX): base_image = the (upscaled) original, paste_image = the processed crop, crop_data = this output. WAS Image Paste Crop works the same way.\n────────\nРамка кропа для обратной вклейки. Paste Crop (OreX): base_image = (апскейленный) оригинал, paste_image = обработанный кроп, crop_data = этот выход. WAS Image Paste Crop подключается так же.",
    )
    DESCRIPTION = (
        "Interactive crop of any image area with a visual selection frame. Outputs the cropped image, mask, size, RGBA version and crop_data for pasting the processed crop back with Paste Crop (OreX).\n"
        "────────\n"
        "Интерактивный кроп любого участка изображения с визуальной рамкой выделения. Выдаёт обрезанное изображение, маску, размер, RGBA-версию и crop_data для обратной вклейки обработанного кропа через Paste Crop (OreX)."
    )
    FUNCTION = "execute_crop"
    CATEGORY = "OreX/Image"
    OUTPUT_NODE = True

    @staticmethod
    def _resize_nhwc(tensor: torch.Tensor, final_width: int, final_height: int, upscale_method: str) -> torch.Tensor:
        """Ресайз тензора [B, H, W, C] (любое число каналов) выбранным методом."""
        cur_h, cur_w = tensor.shape[1], tensor.shape[2]
        if cur_h == final_height and cur_w == final_width:
            return tensor

        mode_map = {
            "nearest-exact": "nearest",
            "bilinear": "bilinear",
            "bicubic": "bicubic",
            "area": "area"
        }
        pt_mode = mode_map.get(upscale_method, "bilinear")

        if upscale_method == "lanczos":
            resized_images = []
            tensor_cpu = tensor.cpu()
            for i in range(tensor_cpu.shape[0]):
                img_np = np.clip(tensor_cpu[i].numpy() * 255.0, 0, 255).astype(np.uint8)
                pil_img = Image.fromarray(img_np)  # RGB или RGBA
                resized_pil = pil_img.resize((final_width, final_height), Image.Resampling.LANCZOS)
                resized_np = np.array(resized_pil).astype(np.float32) / 255.0
                resized_images.append(torch.from_numpy(resized_np))
            return torch.stack(resized_images, dim=0).to(tensor.device)

        nchw = tensor.permute(0, 3, 1, 2)
        align_corners = None if pt_mode in ("area", "nearest") else False
        resized_nchw = F.interpolate(nchw, size=(final_height, final_width), mode=pt_mode, align_corners=align_corners)
        # bicubic может давать небольшие выбросы за пределы 0..1
        return resized_nchw.permute(0, 2, 3, 1).clamp(0.0, 1.0)

    def execute_crop(self, image: torch.Tensor, crop_left: float, crop_right: float, crop_top: float, crop_bottom: float,
                     width: int = 512, height: int = 512, multiplicity: int = 16, **kwargs):

        upscale_method = kwargs.get("upscale_method", "bicubic")
        mask = kwargs.get("mask", None)

        batch_size, h, w, channels = image.shape

        # 1. Convert percentages to pixels
        left_px = int(crop_left / 100.0 * w)
        right_px_from_edge = int(crop_right / 100.0 * w)
        top_px = int(crop_top / 100.0 * h)
        bottom_px_from_edge = int(crop_bottom / 100.0 * h)

        left = max(0, min(w - 1, left_px))
        right = max(left + 1, w - right_px_from_edge)
        top = max(0, min(h - 1, top_px))
        bottom = max(top + 1, h - bottom_px_from_edge)

        # 2. Slice image tensor
        cropped_image = image[:, top:bottom, left:right, :]
        current_h, current_w = cropped_image.shape[1], cropped_image.shape[2]

        # --- ИНТЕЛЛЕКТУАЛЬНЫЙ РАСЧЕТ ИТОГОВОГО РАЗРЕШЕНИЯ ---
        mult = max(1, int(multiplicity))
        res = kwargs.get("resolution (MP)", 0.0)

        if res > 0 and current_h > 0:
            # Если заданы мегапиксели, пересчитываем строго по ним с сохранением пропорций
            target_area = res * 1000000.0
            ratio = current_w / current_h
            target_w = (target_area * ratio) ** 0.5
            target_h = (target_area / ratio) ** 0.5
        else:
            # Используем виджеты из UI
            target_w = float(width)
            target_h = float(height)

            # ЗАЩИТА ОТ ДЕФОРМАЦИИ ПРИ ПЕРВОМ ЗАПУСКЕ
            # Сравниваем реальные пропорции вырезанного куска с тем, что пришло от устаревших виджетов
            if current_h > 0 and target_h > 0:
                actual_ratio = current_w / current_h
                widget_ratio = target_w / target_h

                # Если разница пропорций больше 2%, значит UI прислал старые данные от прошлого изображения
                if abs(actual_ratio - widget_ratio) > 0.02:
                    target_w = float(current_w)
                    target_h = float(current_h)

        # Применяем кратность (multiplicity)
        final_width = max(mult, round(target_w / mult) * mult)
        final_height = max(mult, round(target_h / mult) * mult)

        # 3. Разделяем RGB и родной альфа-канал (если изображение пришло как RGBA)
        if channels >= 4:
            cropped_rgb = cropped_image[..., :3]
            native_alpha = cropped_image[..., 3]  # [B, H, W], 1 = непрозрачно
        else:
            cropped_rgb = cropped_image
            native_alpha = None

        # 4. Handle Mask (конвенция ComfyUI: 1 = прозрачно)
        user_mask = None
        if mask is not None:
            if mask.dim() == 2:
                mask = mask.unsqueeze(0)
            if mask.shape[0] == 1 and batch_size > 1:
                mask = mask.expand(batch_size, -1, -1)
            user_mask = mask[:, top:bottom, left:right]

        # Итоговая "прозрачность" в виде маски (1 = прозрачно) до ресайза
        if user_mask is not None and native_alpha is not None:
            combined_mask = 1.0 - (native_alpha * (1.0 - user_mask))
        elif user_mask is not None:
            combined_mask = user_mask
        elif native_alpha is not None:
            combined_mask = 1.0 - native_alpha
        else:
            combined_mask = None

        if combined_mask is not None:
            if combined_mask.shape[1] != final_height or combined_mask.shape[2] != final_width:
                mask_nchw = combined_mask.unsqueeze(1)
                resized_mask_nchw = F.interpolate(mask_nchw, size=(final_height, final_width), mode='bilinear', align_corners=False)
                cropped_mask = resized_mask_nchw.squeeze(1).clamp(0.0, 1.0)
            else:
                cropped_mask = combined_mask
            has_transparency = True
        else:
            # Как и раньше: если маски нет, выдаём "единичную" маску
            cropped_mask = torch.ones((batch_size, final_height, final_width), dtype=torch.float32, device=image.device)
            has_transparency = False

        # 5. Resize Image to Target Dimensions (только RGB)
        out_rgb = self._resize_nhwc(cropped_rgb, final_width, final_height, upscale_method)

        # 6. Собираем RGBA: альфа = 1 - mask
        if has_transparency:
            out_alpha = (1.0 - cropped_mask).unsqueeze(-1).to(out_rgb.dtype)
        else:
            out_alpha = torch.ones((batch_size, final_height, final_width, 1), dtype=out_rgb.dtype, device=out_rgb.device)
        image_rgba = torch.cat([out_rgb, out_alpha], dim=-1)

        # 6.1. crop_data для обратной вклейки (формат WAS CROP_DATA):
        # ((размер рамки), (left, top, right, bottom)) - всё в пикселях ИСХОДНОГО изображения.
        # Размер НЕ равен final_width/final_height: ресайз вклеивающий узел вернёт сам.
        crop_data = CropData((int(right - left), int(bottom - top)),
                             (int(left), int(top), int(right), int(bottom)),
                             (int(w), int(h)))

        # 7. Generate Preview Image (RGB или RGBA, как у исходника)
        preview_results = []
        preview_tensor = image[0]
        preview_array = 255. * preview_tensor.cpu().numpy()
        preview_img = Image.fromarray(np.clip(preview_array, 0, 255).astype(np.uint8))

        MAX_PREVIEW_SIZE = 1024
        preview_scale = 1.0
        if preview_img.width > MAX_PREVIEW_SIZE or preview_img.height > MAX_PREVIEW_SIZE:
            preview_scale = MAX_PREVIEW_SIZE / max(preview_img.width, preview_img.height)
            new_size = (int(preview_img.width * preview_scale), int(preview_img.height * preview_scale))
            preview_img = preview_img.resize(new_size, Image.Resampling.BILINEAR)

        # 8. Save temp preview
        full_output_folder, filename, counter, subfolder, _ = folder_paths.get_save_image_path(
            "orex_crop_preview", folder_paths.get_temp_directory()
        )

        random_suffix = ''.join(random.choices(string.ascii_lowercase + string.digits, k=5))
        preview_filename = f"{filename}_{counter:05}_{random_suffix}.png"
        preview_path = os.path.join(full_output_folder, preview_filename)

        preview_img.save(preview_path)
        preview_results.append({
            "filename": preview_filename,
            "subfolder": subfolder,
            "type": "temp"
        })

        return {
            "ui": {
                "images": preview_results,
                "preview_scale": [preview_scale],
                "orig_size": [int(w), int(h)]
            },
            "result": (out_rgb, cropped_mask, final_width, final_height, image_rgba, crop_data)
        }


NODE_CLASS_MAPPINGS = {"orex Crop": OreXCrop}
NODE_DISPLAY_NAME_MAPPINGS = {"orex Crop": "🔳Crop (OreX)"}
