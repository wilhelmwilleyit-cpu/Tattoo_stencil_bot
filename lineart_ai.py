"""
AI-лайнарт через LineartDetector (lllyasviel/Annotators).
Превращает цветной рисунок в чистый чёрно-белый контур.

Требует:
  pip install controlnet-aux
  HF_TOKEN в .env (опционально, но ускоряет загрузку)
"""

# Убираем варнинги от torch / timm / controlnet_aux
import warnings
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning, module="timm")
warnings.filterwarnings("ignore", message=".*mediapipe.*")
warnings.filterwarnings("ignore", message=".*Overwriting.*")
warnings.filterwarnings("ignore", message=".*torch.jit.script.*")

import io
import os
import logging
import numpy as np
from pathlib import Path
from PIL import Image, ImageFilter

try:
    from dotenv import load_dotenv
    BASE_DIR = Path(__file__).resolve().parent
    load_dotenv(BASE_DIR / ".env")
except ImportError:
    pass


logger = logging.getLogger(__name__)

# HF-токен — устанавливаем ДО импорта controlnet_aux,
# чтобы huggingface_hub автоматически его подхватил.

HF_TOKEN = os.getenv("HF_TOKEN", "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")
if HF_TOKEN:
    os.environ["HF_TOKEN"] = HF_TOKEN
    os.environ["HUGGING_FACE_HUB_TOKEN"] = HF_TOKEN

LOCAL_WEIGHTS = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "weights", "sk_model.pth")

_detector = None
AVAILABLE = False


def _load():
    """Ленивая загрузка модели — при первом использовании."""
    global _detector, AVAILABLE
    if _detector is not None:
        return _detector

    try:
        from controlnet_aux import LineartDetector

        logger.info("Загружаю LineartDetector (первый раз может занять ~30 сек)...")

        # Просто вызываем from_pretrained — токен подхватится из env.
        _detector = LineartDetector.from_pretrained("lllyasviel/Annotators")

        AVAILABLE = True
        logger.info("LineartDetector загружен ✅")
        return _detector
    except Exception as e:
        logger.exception(f"Не удалось загрузить LineartDetector: {e}")
        AVAILABLE = False
        return None


def is_available() -> bool:
    """Проверяет, что библиотека установлена и модель готова."""
    if _detector is not None:
        return True
    try:
        _load()
        return AVAILABLE
    except Exception:
        return False


def _preprocess(img: Image.Image) -> Image.Image:
    """Подготовка: убираем прозрачность, ограничиваем размер."""
    if img.mode in ('RGBA', 'LA', 'P'):
        bg = Image.new('RGB', img.size, (255, 255, 255))
        try:
            bg.paste(img, mask=img.split()[-1])
        except Exception:
            bg.paste(img.convert('RGB'))
        img = bg
    else:
        img = img.convert('RGB')

    max_side = 1400
    if max(img.size) > max_side:
        scale = max_side / max(img.size)
        img = img.resize(
            (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
            Image.Resampling.LANCZOS
        )

    return img


def _postprocess(result: Image.Image, sensitivity: int = 0) -> Image.Image:
    """
    Пост-обработка: бинаризация + чистка мусора.
    sensitivity: -40…+40. Положительное — больше линий.
    """
    gray = result.convert('L')
    gray = gray.filter(ImageFilter.MedianFilter(3))

    threshold = 128 - sensitivity * 2
    threshold = max(30, min(230, threshold))

    bw = gray.point(lambda x: 255 if x > threshold else 0, '1')
    return bw


def photo_to_lineart(image_bytes: bytes, sensitivity: int = 0) -> bytes:
    """
    Принимает фото/картинку (bytes), возвращает PNG с чистым контуром.
    """
    model = _load()
    if model is None:
        raise RuntimeError("LineartDetector не загружен")

    original = Image.open(io.BytesIO(image_bytes))
    preprocessed = _preprocess(original)

    logger.info(f"LineartDetector: inference {preprocessed.size}...")
    result = model(preprocessed, detect_resolution=1024, image_resolution=1024)
    logger.info("LineartDetector: ✅")

    final = _postprocess(result, sensitivity)

    buf = io.BytesIO()
    final.save(buf, format="PNG")
    return buf.getvalue()