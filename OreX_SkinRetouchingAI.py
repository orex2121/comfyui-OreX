import os
import shutil
import sys
import time
from contextlib import contextmanager

import numpy as np
import torch
from PIL import Image, ImageFilter

# Where model weights are cached: a shared ComfyUI/models/modelscope/
# folder (mirroring ModelScope's own damo/<model> layout), not inside
# this package and not the global ModelScope cache
# (~/.cache/modelscope). This way the node isn't tied to this specific
# package's location, and clearing the global ModelScope cache
# won't force a re-download for this node either.
_MODEL_ID = "damo/cv_unet_skin_retouching_torch"
_MODEL_REVISION = "v1.0.2"

# Helper models that the main model's own code (ms_wrapper.py) loads
# internally through modelscope's pipeline(). They are downloaded into
# the same shared folder by this node, so everything ends up in one place.
_HELPER_MODELS = (
    "damo/cv_resnet50_face-detection_retinaface",
)

# If a model is not in ComfyUI/models/modelscope/ but is found in the
# global ModelScope cache (~/.cache/modelscope), copy it into
# ComfyUI/models/modelscope/ once, so that folder becomes self-contained
# (and can be handed to someone else as is). Set to False to use the
# global cache copy in place without copying.
_COPY_FROM_GLOBAL_CACHE = True

# Print a per-stage timing breakdown of the ModelScope pipeline after
# every image (face detection, ONNX skin mask, local retouch, etc.).
# Set to False to silence it (the one-line summary is still printed).
_PROFILE = True

# With torch.backends.cudnn.benchmark = True, cuDNN re-tests convolution
# algorithms (with huge workspace buffers) every time it sees a NEW input
# shape. The face detector receives the whole image, so every new image
# size triggers ~20+ s of benchmarking. While the pipeline runs, the flag
# is switched off and then restored to its previous value, so other nodes
# are not affected. Set to False to leave the flag untouched.
_DISABLE_CUDNN_BENCHMARK = True

try:
    import folder_paths
    _MODELS_DIR = os.path.join(folder_paths.models_dir, "modelscope")
except ImportError:
    # Fallback for standalone testing outside a running ComfyUI
    _MODELS_DIR = os.path.join(os.path.dirname(__file__), "models")


def _global_modelscope_hub_dir():
    """Global ModelScope cache (hub folder), used as a secondary source."""
    root = os.environ.get("MODELSCOPE_CACHE") or os.path.join(
        os.path.expanduser("~"), ".cache", "modelscope"
    )
    return os.path.join(root, "hub")


def _is_valid_model_dir(path):
    """
    A model folder counts as fully downloaded if it has
    configuration.json and at least one reasonably large file
    (weights) somewhere inside it.
    """
    if not os.path.isfile(os.path.join(path, "configuration.json")):
        return False
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                if os.path.getsize(os.path.join(root, name)) > 1024 * 1024:
                    return True
            except OSError:
                continue
    return False


def _find_in_base(base_dir, model_id):
    """
    Look for a downloaded copy of model_id ("org/name") under base_dir,
    regardless of the sub-layout modelscope used
    (<base>/org/name, <base>/models/org/name, <base>/hub/org/name, ...).
    """
    if not os.path.isdir(base_dir):
        return None
    org, _, name = model_id.rpartition("/")

    # Fast path: the most common layouts
    candidates = [
        os.path.join(base_dir, org, name),
        os.path.join(base_dir, "models", org, name),
        os.path.join(base_dir, "hub", org, name),
        os.path.join(base_dir, "hub", "models", org, name),
    ]
    for c in candidates:
        if _is_valid_model_dir(c):
            return c

    # Slow path: walk the tree looking for a folder with the model's name
    for root, dirs, _files in os.walk(base_dir):
        for d in dirs:
            if d == name:
                full = os.path.join(root, d)
                if _is_valid_model_dir(full):
                    return full
    return None


def _find_local_model_dir(model_id):
    """
    Find a local copy of model_id: first in ComfyUI/models/modelscope/,
    then in the global ModelScope cache. Returns a folder or None.
    """
    for base in (_MODELS_DIR, _global_modelscope_hub_dir()):
        found = _find_in_base(base, model_id)
        if found is not None:
            return found
    return None


def _manual_install_hint(model_id):
    """Text explaining how to put a model on disk by hand."""
    org, _, name = model_id.rpartition("/")
    target = os.path.join(_MODELS_DIR, org, name)
    return (
        f"If this is a ModelScope rate limit (403 / '操作过于频繁') or an "
        f"'Authentication token does not exist' error, wait 15-30 minutes "
        f"and try again, or turn off VPN/proxy. You can also download the "
        f"model by hand and put it into:\n    {target}\n"
        f"The folder needs configuration.json and the weights "
        f"(e.g. pytorch_model.pt). Model page: "
        f"https://modelscope.cn/models/{model_id} (the model may also be "
        f"published as iic/{name}). Direct file links of the form "
        f"https://modelscope.cn/models/{model_id}/resolve/master/<file> "
        f"are reported to download without a token even when the API "
        f"endpoints return 403."
    )


def _copy_into_models_dir(src, model_id):
    """
    Copy a model folder into ComfyUI/models/modelscope/<org>/<name>.
    Copies into a temporary folder first, so a failed or interrupted copy
    never leaves a half-copied model behind. Returns the new path, or
    None if copying failed.
    """
    org, _, name = model_id.rpartition("/")
    dst = os.path.join(_MODELS_DIR, org, name)
    tmp = dst + ".copying"
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.isdir(tmp):
            shutil.rmtree(tmp)
        shutil.copytree(src, tmp)
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        os.replace(tmp, dst)
        print(f"[OreX_SkinRetouchingAI] Copied {model_id} from the global "
              f"ModelScope cache into {dst}")
        return dst
    except Exception as e:
        print(f"[OreX_SkinRetouchingAI] Could not copy {model_id} into "
              f"{_MODELS_DIR} ({e}); using the cached copy in place.")
        try:
            if os.path.isdir(tmp):
                shutil.rmtree(tmp)
        except Exception:
            pass
        return None


def _ensure_local_model(model_id, revision=None):
    """
    Make sure model_id is available on disk and return its folder.
    Order: ComfyUI/models/modelscope/ -> global ModelScope cache
    (copied into models/modelscope/) -> download into models/modelscope/.
    """
    os.makedirs(_MODELS_DIR, exist_ok=True)

    local = _find_in_base(_MODELS_DIR, model_id)
    if local is not None:
        return local

    cached = _find_in_base(_global_modelscope_hub_dir(), model_id)
    if cached is not None:
        if _COPY_FROM_GLOBAL_CACHE:
            copied = _copy_into_models_dir(cached, model_id)
            if copied is not None and _is_valid_model_dir(copied):
                return copied
        return cached

    # Not on disk anywhere: download into the shared folder. The model
    # may be published under the old (damo/...) or new (iic/...) namespace.
    from modelscope.hub.snapshot_download import snapshot_download

    candidates = [model_id]
    if model_id.startswith("damo/"):
        candidates.append("iic/" + model_id[len("damo/"):])

    errors = []
    for candidate in candidates:
        try:
            print(f"[OreX_SkinRetouchingAI] Model {candidate} not found "
                  f"locally, downloading into {_MODELS_DIR} ...")
            kwargs = {"cache_dir": _MODELS_DIR}
            if revision:
                kwargs["revision"] = revision
            return snapshot_download(candidate, **kwargs)
        except Exception as e:
            errors.append(f"{candidate}: {e}")

    raise RuntimeError(
        f"[OreX_SkinRetouchingAI] Could not download model {model_id}:\n  "
        + "\n  ".join(errors) + "\n" + _manual_install_hint(model_id)
    )


@contextmanager
def _offline_first_snapshot_download():
    """
    While active, modelscope resolves models that are already on disk
    without any network request:
      * snapshot_download() returns the local folder right away;
      * read_config() (which newer modelscope versions call BEFORE
        snapshot_download(), and which can fail with 403
        "Authentication token does not exist" even for public models)
        is redirected to the local folder as well.
    Models that are not found locally fall through to the original
    functions and behave as usual.

    This is needed because the skin-retouching model's own wrapper
    (ms_wrapper.py) loads extra sub-models, e.g. the face detector
    damo/cv_resnet50_face-detection_retinaface, through the regular
    pipeline() path.
    """
    import modelscope.pipelines.builder as ms_builder
    import modelscope.hub.snapshot_download as ms_snapshot

    originals = []

    def make_patched(original):
        def patched(model_id, *args, **kwargs):
            try:
                if isinstance(model_id, str):
                    if os.path.isdir(model_id):
                        return model_id
                    local = _find_local_model_dir(model_id)
                    if local is not None:
                        print(f"[OreX_SkinRetouchingAI] Using local model "
                              f"for {model_id}: {local}")
                        return local
            except Exception as e:  # never break loading because of the lookup
                print(f"[OreX_SkinRetouchingAI] Local lookup failed for "
                      f"{model_id}: {e}")
            return original(model_id, *args, **kwargs)
        return patched

    for module in (ms_builder, ms_snapshot):
        if hasattr(module, "snapshot_download"):
            original = module.snapshot_download
            originals.append(("snapshot_download", module, original))
            module.snapshot_download = make_patched(original)

    if hasattr(ms_builder, "read_config"):
        original_read_config = ms_builder.read_config

        def patched_read_config(model_id_or_path, *args, **kwargs):
            try:
                if isinstance(model_id_or_path, str) \
                        and not os.path.exists(model_id_or_path):
                    local = _find_local_model_dir(model_id_or_path)
                    if local is not None:
                        print(f"[OreX_SkinRetouchingAI] Using local "
                              f"config for {model_id_or_path}: {local}")
                        model_id_or_path = local
            except Exception as e:  # never break loading because of it
                print(f"[OreX_SkinRetouchingAI] Local config lookup "
                      f"failed for {model_id_or_path}: {e}")
            return original_read_config(model_id_or_path, *args, **kwargs)

        originals.append(("read_config", ms_builder, original_read_config))
        ms_builder.read_config = patched_read_config

    try:
        yield
    finally:
        for attr, module, original in originals:
            setattr(module, attr, original)


# ---------------------------------------------------------------------
# Per-stage profiling of the ModelScope pipeline (diagnostics only).
# The pipeline's internal steps are wrapped with timers on the live
# pipeline object; ms_wrapper.py itself is not modified on disk.
# ---------------------------------------------------------------------
_STAGE_STATS = {}            # stage name -> [calls, seconds, peak VRAM growth MB]
_RUN = {"peak_abs": 0}       # running max of torch VRAM peak within one image


def _note_peak():
    if torch.cuda.is_available():
        _RUN["peak_abs"] = max(_RUN["peak_abs"], torch.cuda.max_memory_allocated())


def _timed(name, fn):
    """Wrap fn so its wall time (GPU-synchronized) and VRAM peak are recorded."""
    def wrapper(*args, **kwargs):
        use_cuda = torch.cuda.is_available()
        base = 0
        if use_cuda:
            torch.cuda.synchronize()
            _note_peak()                      # keep the peak seen so far
            base = torch.cuda.memory_allocated()
            torch.cuda.reset_peak_memory_stats()
        t0 = time.perf_counter()
        try:
            return fn(*args, **kwargs)
        finally:
            peak_mb = 0.0
            if use_cuda:
                torch.cuda.synchronize()
                peak_mb = (torch.cuda.max_memory_allocated() - base) / (1024 ** 2)
                _note_peak()
            dt = time.perf_counter() - t0
            s = _STAGE_STATS.setdefault(name, [0, 0.0, 0.0])
            s[0] += 1
            s[1] += dt
            s[2] = max(s[2], peak_mb)
    return wrapper


def _install_profiling(pipe):
    """Wrap the pipeline's internal stages with timers (once per pipeline)."""
    if getattr(pipe, "_orex_profiled", False):
        return

    def wrap_attr(obj, attr, stage_name):
        try:
            setattr(obj, attr, _timed(stage_name, getattr(obj, attr)))
        except Exception as e:
            print(f"[OreX_SkinRetouchingAI] Profiling: can't wrap "
                  f"{stage_name}: {e}")

    wrap_attr(pipe, "detector", "face_detect")
    wrap_attr(pipe, "retouch_local", "retouch_local")
    wrap_attr(pipe, "predict_roi", "predict_roi (per face)")
    if hasattr(pipe, "sess"):
        wrap_attr(pipe.sess, "run", "onnx_skin_mask")
    try:
        mod = sys.modules.get(type(pipe).__module__)
        if mod is not None and hasattr(mod, "whiten_img"):
            mod.whiten_img = _timed("whiten_img", mod.whiten_img)
    except Exception as e:
        print(f"[OreX_SkinRetouchingAI] Profiling: can't wrap whiten_img: {e}")
    pipe._orex_profiled = True


def _format_stages(model_sec):
    parts = []
    accounted = 0.0
    for name, (calls, sec, peak) in _STAGE_STATS.items():
        accounted += sec
        parts.append(f"{name} {sec:.1f} s x{calls} (peak +{peak:.0f} MB)")
    parts.append(f"other {max(model_sec - accounted, 0.0):.1f} s")
    return "; ".join(parts)


class OreX_SkinRetouchingAI:
    """
    Author: Pavel Korzhov (PaBoKor)

    AI skin retouching via the ModelScope skin-retouching model
    (damo/cv_unet_skin_retouching_torch), wrapped as a standalone node.

    Adds controls the raw model pipeline doesn't have on its own: dial
    the effect back with `strength`, compensate a slight brightness
    shift with `density`, and restrict it to a masked region with a
    feathered edge.

    Model weights live in a shared ComfyUI/models/modelscope/ folder,
    not inside this package and not the global ModelScope cache
    (~/.cache/modelscope). This includes the helper model used by the
    main model's code (the face detector). On first run the node makes
    sure every model is there: it uses what is already in that folder,
    otherwise copies it once from the global ModelScope cache if it is
    found there, otherwise downloads it into that folder. Afterwards no
    network requests are made at all, so ModelScope rate limits,
    authentication errors and being offline don't matter. The whole
    folder can be copied to another ComfyUI install as is.

    If no face is found in an image, the image is passed through
    unchanged (with a message in the console).

    For every processed image the node prints a timing line to the
    console (model time, total time, peak VRAM growth, GPU name,
    cudnn.benchmark state) and, when _PROFILE is True, a per-stage
    breakdown of the pipeline.

    REQUIRES: the `modelscope` Python package (pip library) installed in this environment.
    """

    _pipeline = None  # loaded lazily once, shared across calls/instances

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "Исходное изображение. / Source image."}),
                "strength": ("FLOAT", {
                    "default": 1.0, "min": 0.0, "max": 1.0, "step": 0.05,
                    "tooltip": "Сила эффекта: смешивание оригинала с "
                               "результатом нейросети. 1.0 = полный эффект "
                               "модели, ниже — мягче. / Effect strength: "
                               "blends the original with the neural "
                               "network's result. 1.0 = full model effect, "
                               "lower is softer."
                }),
                "density": ("FLOAT", {
                    "default": 0.0, "min": -0.2, "max": 0.2, "step": 0.01,
                    "tooltip": "Компенсация яркости результата (модель "
                               "иногда делает картинку чуть светлее "
                               "оригинала). Отрицательные значения "
                               "притемняют, применяется только в зоне "
                               "эффекта. / Brightness compensation for the "
                               "result (the model sometimes makes the image "
                               "slightly brighter than the original). "
                               "Negative values darken; only applied within "
                               "the affected area."
                }),
            },
            "optional": {
                "mask": ("MASK", {
                    "tooltip": "Ограничивает эффект областью маски. / "
                               "Restricts the effect to the mask's area."
                }),
                "mask_feather": ("INT", {
                    "default": 15, "min": 0, "max": 150, "step": 1,
                    "tooltip": "Растушёвка края маски. Модель сама "
                               "определяет лицо, поэтому при выделении "
                               "лица целиком маску можно выделять с "
                               "запасом — но при выделении только части "
                               "лица (граница маски проходит по коже), "
                               "растушёвка обязательна, иначе будет "
                               "заметен перепад. / Feathers the mask edge. "
                               "The model detects the face itself, so when "
                               "selecting the whole face the mask can be "
                               "drawn with margin — but when selecting "
                               "only part of the face (the mask border "
                               "crosses skin), feathering is essential, or "
                               "a visible seam will appear."
                }),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("result",)
    FUNCTION = "process"
    CATEGORY = "OreX/Filters"
    DESCRIPTION = ("AI-ретушь кожи через модель ModelScope, с регулировкой "
                   "силы эффекта и маской. / AI skin retouching via a "
                   "ModelScope model, with adjustable strength and mask.")

    @classmethod
    def _get_pipeline(cls):
        if cls._pipeline is None:
            from modelscope.pipelines import pipeline

            t_load = time.perf_counter()

            # Make sure the main model and its helper models are on disk,
            # in ComfyUI/models/modelscope/ (copy/download only if missing).
            local_dir = _ensure_local_model(_MODEL_ID, _MODEL_REVISION)
            for helper_id in _HELPER_MODELS:
                _ensure_local_model(helper_id)

            try:
                # Everything is on disk now: resolve models without any
                # network request while the pipeline is being built.
                with _offline_first_snapshot_download():
                    pipe = pipeline(
                        "skin-retouching-torch",
                        model=local_dir,
                        model_revision=_MODEL_REVISION,
                        trust_remote_code=True,
                    )
            except Exception as e:
                raise RuntimeError(
                    f"[OreX_SkinRetouchingAI] Failed to build the pipeline: "
                    f"{e}\n"
                    f"Models are expected in: {_MODELS_DIR}\n"
                    + "\n".join(_manual_install_hint(m)
                                for m in _HELPER_MODELS)
                ) from e
            if _PROFILE:
                _install_profiling(pipe)
            cls._pipeline = pipe
            print(f"[OreX_SkinRetouchingAI] Pipeline loaded in "
                  f"{time.perf_counter() - t_load:.1f} s")
        return cls._pipeline

    def process(self, image, strength, density=0.0, mask=None, mask_feather=15):
        from modelscope.outputs import OutputKeys

        pipe = self._get_pipeline()

        batch = image.shape[0]
        results = []
        use_cuda = torch.cuda.is_available()
        gpu_name = torch.cuda.get_device_name(0) if use_cuda else "no CUDA (CPU)"

        for i in range(batch):
            t_total = time.perf_counter()

            img_np = np.clip(image[i].cpu().numpy(), 0.0, 1.0)  # H,W,C RGB 0..1
            # The model and the blend below work with exactly 3 channels.
            # Images with an alpha channel (RGBA, e.g. the output of a
            # crop node) are reduced to RGB (alpha is dropped, the result
            # is always plain RGB); grayscale images are expanded to RGB.
            if img_np.ndim == 2:
                img_np = img_np[..., None]
            if img_np.shape[-1] == 1:
                img_np = np.repeat(img_np, 3, axis=-1)
            elif img_np.shape[-1] == 2:
                img_np = np.repeat(img_np[..., :1], 3, axis=-1)
            elif img_np.shape[-1] > 3:
                img_np = img_np[..., :3]
            pil_img = Image.fromarray((img_np * 255).astype(np.uint8)).convert("RGB")

            vram_base = 0
            if use_cuda:
                torch.cuda.synchronize()
                torch.cuda.reset_peak_memory_stats()
                vram_base = torch.cuda.memory_allocated()
            _RUN["peak_abs"] = 0
            _STAGE_STATS.clear()

            # cuDNN benchmark mode: remember the current value, switch it
            # off for the duration of the pipeline call, then restore it.
            prev_benchmark = torch.backends.cudnn.benchmark
            if _DISABLE_CUDNN_BENCHMARK:
                torch.backends.cudnn.benchmark = False

            t_model = time.perf_counter()
            try:
                out = pipe(pil_img)
            finally:
                torch.backends.cudnn.benchmark = prev_benchmark
            if use_cuda:
                torch.cuda.synchronize()
            model_sec = time.perf_counter() - t_model

            vram_peak_mb = 0.0
            if use_cuda:
                _note_peak()
                vram_peak_mb = (_RUN["peak_abs"] - vram_base) / (1024 ** 2)

            if OutputKeys.OUTPUT_IMG in out:
                out_bgr = np.asarray(out[OutputKeys.OUTPUT_IMG])
            elif "pred" in out:
                # The model's wrapper returns {'pred', 'face_num'} with
                # 'pred' being the untouched image when the face
                # detector found no faces at all. Pass it through
                # instead of crashing with a KeyError.
                print(f"[OreX_SkinRetouchingAI] No face detected in image "
                      f"{i + 1}/{batch}, passing it through unchanged.")
                out_bgr = np.asarray(out["pred"])
            else:
                raise RuntimeError(
                    f"[OreX_SkinRetouchingAI] Unexpected pipeline "
                    f"output keys: {list(out.keys())}")
            out_rgb = out_bgr[..., ::-1].astype(np.float32) / 255.0

            if out_rgb.shape[:2] != img_np.shape[:2]:
                out_img = Image.fromarray(
                    (np.clip(out_rgb, 0, 1) * 255).astype(np.uint8)
                ).resize((img_np.shape[1], img_np.shape[0]))
                out_rgb = np.asarray(out_img).astype(np.float32) / 255.0

            if density != 0.0:
                out_rgb = np.clip(out_rgb + density, 0.0, 1.0)

            amount = strength
            if mask is not None:
                m = self._normalize_mask(
                    mask[i].cpu().numpy(), img_np.shape[:2], mask_feather,
                    "OreX_SkinRetouchingAI"
                )
                if m is not None:
                    if m.max() < 1e-6:
                        # An entirely empty mask is treated the same as no
                        # mask at all (apply to the whole image) - a fully
                        # black mask virtually never means "edit nothing",
                        # it usually just means nothing was painted.
                        pass
                    else:
                        amount = strength * m[..., None]

            blended = img_np * (1 - amount) + out_rgb * amount
            results.append(torch.from_numpy(np.clip(blended, 0, 1).astype(np.float32)))

            bench_note = (f"cudnn.benchmark was {prev_benchmark}"
                          + (" -> off during run" if _DISABLE_CUDNN_BENCHMARK else ""))
            print(f"[OreX_SkinRetouchingAI] image {i + 1}/{batch} "
                  f"({img_np.shape[1]}x{img_np.shape[0]}): "
                  f"total {time.perf_counter() - t_total:.1f} s, "
                  f"model {model_sec:.1f} s, "
                  f"peak VRAM +{vram_peak_mb:.0f} MB, GPU: {gpu_name}, "
                  f"{bench_note}")
            if _PROFILE and _STAGE_STATS:
                print(f"[OreX_SkinRetouchingAI]   stages: "
                      f"{_format_stages(model_sec)}")

        return (torch.stack(results, dim=0),)

    @staticmethod
    def _normalize_mask(m, target_hw, mask_feather, node_name=""):
        """
        Defensively normalize an incoming MASK array to a clean 2D
        (H, W) float array in [0, 1], resized to target_hw and
        feathered. Some third-party nodes occasionally emit masks
        with extra singleton dimensions or unexpected shapes; rather
        than crash deep inside PIL, squeeze/validate here and fall
        back to "no mask" (returns None) with a console warning if
        the shape still doesn't make sense.
        """
        m = np.asarray(m)
        m = np.squeeze(m)
        if m.ndim != 2:
            print(f"[{node_name}] Warning: unexpected mask shape "
                  f"{np.asarray(m).shape}, ignoring mask for this image.")
            return None
        m = np.clip(m, 0.0, 1.0)
        if m.shape != target_hw:
            m_img = Image.fromarray((m * 255).astype(np.uint8)).resize(
                (target_hw[1], target_hw[0])
            )
            m = np.asarray(m_img).astype(np.float32) / 255.0
        if mask_feather > 0:
            m_img = Image.fromarray((np.clip(m, 0, 1) * 255).astype(np.uint8)).filter(
                ImageFilter.GaussianBlur(radius=mask_feather)
            )
            m = np.asarray(m_img).astype(np.float32) / 255.0
        return m


NODE_CLASS_MAPPINGS = {
    "orex Skin Retouching AI": OreX_SkinRetouchingAI,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "orex Skin Retouching AI": "✨ Skin Retouching AI (OreX)",
}