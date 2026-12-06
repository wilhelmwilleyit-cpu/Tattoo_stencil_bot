import asyncio
import logging
import io
import math
import sqlite3
import os
from datetime import datetime, timedelta
from pathlib import Path
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps
import replicate
import aiohttp
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.default import DefaultBotProperties
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton,
    LabeledPrice, PreCheckoutQuery, BotCommand,
    ReplyKeyboardMarkup, KeyboardButton, MenuButtonCommands
)

try:
    from rembg import remove as rembg_remove
    REMBG_AVAILABLE = True
except Exception as e:
    REMBG_AVAILABLE = False
    logging.warning(f"ОШИБКА ЗАГРУЗКИ REMBG: {e}")

try:
    import cv2
    import numpy as np
    CV2_AVAILABLE = True
except ImportError:
    CV2_AVAILABLE = False
    logging.warning("opencv не установлен.")

# ==========================================================
# НАСТРОЙКИ ИЗ .ENV
# ==========================================================
load_dotenv() 
os.environ["REPLICATE_API_TOKEN"] = "r8_ТВОЙ_НОВЫЙ_ТОКЕН"
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("В .env не найден BOT_TOKEN")

_admin_ids_str = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = [int(x.strip()) for x in _admin_ids_str.split(",") if x.strip().isdigit()]

_env_db_path = os.getenv("DB_PATH", "../data/common.db")
DB_PATH = str(Path(_env_db_path).resolve())

# --- КОНСТАНТЫ ---
DPI = 300
A4_WIDTH_CM = 21.0
A4_HEIGHT_CM = 29.7
PAGE_MARGIN_CM = 0.5
MAX_ALBUM_SIZE = 10

PREVIEW_MAX_PX = 500
PREVIEW_QUALITY = 70

REFERRAL_BONUS_DAYS = 15
REFERRAL_DAYS_FOR_FRIEND = 3

HISTORY_LIMIT = 10

PROXY_URL = None
BOT_USERNAME = "InkFlowStencil_bot"
CONTACT = "@MisfitTattoo"

STENCIL_DEFAULTS = {
    "stencil_payment_enabled": "1",
    "stencil_masters_free": "1",
    "stencil_trial_limit": "3",
    "stencil_price_month": "250",
    "stencil_price_6month": "1200",
    "stencil_price_year": "1990",
    "stencil_pkg_small_credits": "10",
    "stencil_pkg_small_price": "300",
    "stencil_pkg_medium_credits": "30",
    "stencil_pkg_medium_price": "700",
    "stencil_pkg_large_credits": "100",
    "stencil_pkg_large_price": "1800",
}

# ==========================================================
logging.basicConfig(level=logging.INFO)

if PROXY_URL:
    session = AiohttpSession(proxy=PROXY_URL)
    bot = Bot(token=TOKEN, session=session, default=DefaultBotProperties(parse_mode="HTML"))
else:
    bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="HTML"))

dp = Dispatcher(storage=MemoryStorage())

async def safe_edit(msg: types.Message, text: str, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup); return
    except Exception: pass
    try: await msg.delete()
    except Exception: pass
    try: await bot.send_message(msg.chat.id, text, reply_markup=markup)
    except Exception: pass


# ==========================================================
# БАЗА ДАННЫХ
# ==========================================================
def db_init():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS history (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, image_bytes BLOB NOT NULL, cleaned_bytes BLOB, height_cm INTEGER NOT NULL, rotation INTEGER DEFAULT 0, thickness INTEGER DEFAULT 0, threshold_offset INTEGER DEFAULT 0, mode TEXT DEFAULT 'thermal', use_rembg INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_history_user ON history(user_id)")
    for col, ddl in [
        ("credits", "ALTER TABLE users ADD COLUMN credits INTEGER DEFAULT 0"),
        ("sub_until", "ALTER TABLE users ADD COLUMN sub_until TEXT"),
        ("gifted_until", "ALTER TABLE users ADD COLUMN gifted_until TEXT"),
        ("trial_used", "ALTER TABLE users ADD COLUMN trial_used INTEGER DEFAULT 0"),
        ("banned", "ALTER TABLE users ADD COLUMN banned INTEGER DEFAULT 0"),
        ("referrer_id", "ALTER TABLE users ADD COLUMN referrer_id INTEGER"),
        ("ref_rewarded", "ALTER TABLE users ADD COLUMN ref_rewarded INTEGER DEFAULT 0"),
        ("total_generated", "ALTER TABLE users ADD COLUMN total_generated INTEGER DEFAULT 0"),
        ("height_cm", "ALTER TABLE history ADD COLUMN height_cm INTEGER DEFAULT 20"),
        ("mode", "ALTER TABLE history ADD COLUMN mode TEXT DEFAULT 'thermal'"),
    ]:
        try:
            conn.execute(ddl); conn.commit()
        except sqlite3.OperationalError: pass
    conn.commit(); conn.close()

def db_init_settings():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    for k, v in STENCIL_DEFAULTS.items():
        conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)", (k, v))
    conn.commit(); conn.close()

def db_get_setting(key: str, default: str = "") -> str:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        res = row[0] if row else default
    except sqlite3.OperationalError:
        res = default
    conn.close()
    return res

def db_set_setting(key: str, value):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit(); conn.close()

def get_price(key: str, fallback: str = "0") -> int:
    try: return int(db_get_setting(key, fallback))
    except: return int(fallback)

def get_trial_limit() -> int:
    return get_price("stencil_trial_limit", "3")

def get_pack(pack_name: str):
    return {
        "credits": get_price(f"stencil_pkg_{pack_name}_credits", "0"),
        "price": get_price(f"stencil_pkg_{pack_name}_price", "0"),
    }

def db_get_user(user_id: int):
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT user_id, username, first_name, trial_used, sub_until, gifted_until, credits, referrer_id, ref_rewarded, total_generated, banned FROM users WHERE user_id = ?", (user_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def db_get_user_by_username(username: str):
    if not username: return None
    uname = username.lstrip('@').lower()
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT user_id, username, first_name FROM users WHERE LOWER(username) = ?", (uname,)).fetchone()
    conn.close()
    return dict(row) if row else None

def db_get_master(user_id: int):
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM masters WHERE user_id = ?", (user_id,)).fetchone()
        res = dict(row) if row else None
    except sqlite3.OperationalError: res = None
    conn.close()
    return res

def db_create_or_update_user(user_id: int, username: str, first_name: str):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""INSERT INTO users (user_id, username, first_name) VALUES (?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET username = excluded.username, first_name = excluded.first_name""", (user_id, username or "", first_name or ""))
    conn.commit(); conn.close()

def db_update(user_id: int, **fields):
    if not fields: return
    keys = ", ".join(f"{k} = ?" for k in fields.keys())
    vals = list(fields.values()) + [user_id]
    conn = sqlite3.connect(DB_PATH)
    conn.execute(f"UPDATE users SET {keys} WHERE user_id = ?", vals)
    conn.commit(); conn.close()

def db_increment(user_id: int, field: str, amount: int = 1):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(f"UPDATE users SET {field} = {field} + ? WHERE user_id = ?", (amount, user_id))
    conn.commit(); conn.close()

def db_all_users():
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT user_id, username, first_name, trial_used, sub_until, gifted_until, credits, total_generated FROM users").fetchall()
    conn.close(); return rows

def db_referrals_count(user_id: int) -> int:
    conn = sqlite3.connect(DB_PATH)
    cnt = conn.execute("SELECT COUNT(*) FROM users WHERE referrer_id = ?", (user_id,)).fetchone()[0]
    conn.close(); return cnt

def db_save_history(user_id: int, image_bytes: bytes, cleaned_bytes, height_cm: int, rotation: int, thickness: int, threshold_offset: int, mode: str, use_rembg: bool):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""INSERT INTO history (user_id, image_bytes, cleaned_bytes, height_cm, rotation, thickness, threshold_offset, mode, use_rembg) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""", (user_id, image_bytes, cleaned_bytes, height_cm, rotation, thickness, threshold_offset, mode, int(use_rembg)))
    conn.execute("DELETE FROM history WHERE user_id = ? AND id NOT IN (SELECT id FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?)", (user_id, user_id, HISTORY_LIMIT))
    conn.commit(); conn.close()

def db_get_history(user_id: int, limit: int = HISTORY_LIMIT):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute("SELECT id, height_cm, rotation, mode, use_rembg, created_at FROM history WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
    conn.close()
    return [{"id": r[0], "height_cm": r[1], "rotation": r[2], "mode": r[3] or "thermal", "use_rembg": bool(r[4]), "created_at": r[5]} for r in rows]

def db_get_history_item(item_id: int, user_id: int):
    conn = sqlite3.connect(DB_PATH); conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT id, image_bytes, cleaned_bytes, height_cm, rotation, mode, use_rembg FROM history WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
    conn.close(); return dict(row) if row else None

def db_get_admin_stats():
    conn = sqlite3.connect(DB_PATH)
    try:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        subs = conn.execute("SELECT COUNT(*) FROM users WHERE sub_until > ?", (datetime.now().isoformat(),)).fetchone()[0]
        total_pdf = conn.execute("SELECT SUM(total_generated) FROM users").fetchone()[0] or 0
        masters = 0
        try: masters = conn.execute("SELECT COUNT(*) FROM masters WHERE is_active = 1").fetchone()[0]
        except: pass
    except: users, subs, total_pdf, masters = 0, 0, 0, 0
    conn.close()
    return {"users": users, "subs": subs, "total_pdf": total_pdf, "masters": masters}


# ==========================================================
# ДОСТУП
# ==========================================================
def parse_date(s):
    if not s: return None
    try: return datetime.fromisoformat(s)
    except: return None

def check_access(user_id: int):
    if user_id in ADMIN_IDS: return True, "admin", {"left": "∞"}
    user = db_get_user(user_id)
    if not user: return False, "no_user", {}
    if user.get("banned"): return False, "banned", {}
    if db_get_setting("stencil_payment_enabled", "1") == "0": return True, "free_mode", {}
    
    now = datetime.now()
    sub = parse_date(user.get("sub_until"))
    if sub and sub > now: return True, "sub", {"until": sub.strftime("%d.%m.%Y"), "days_left": (sub - now).days}
    gift = parse_date(user.get("gifted_until"))
    if gift and gift > now: return True, "gift", {"until": gift.strftime("%d.%m.%Y"), "days_left": (gift - now).days}
    if user.get("credits") and user["credits"] > 0: return True, "credits", {"left": user["credits"]}
    
    if db_get_setting("stencil_masters_free", "1") == "1":
        master = db_get_master(user_id)
        if master and master.get("is_active", 1): return True, "master_free", {"name": master.get("display_name") or ""}
        
    trial_limit = get_trial_limit()
    if trial_limit > 0 and user.get("trial_used", 0) < trial_limit:
        return True, "trial", {"left": trial_limit - user["trial_used"]}
    return False, "expired", {}

def can_use_rembg(user_id: int) -> bool:
    ok, reason, _ = check_access(user_id)
    if not ok: return False
    return reason in ("admin", "sub", "gift", "master_free", "free_mode")

def access_status_text(user_id: int) -> str:
    ok, reason, info = check_access(user_id)
    if reason == "admin": return "👑 <b>Админ</b>"
    if reason == "free_mode": return "🎁 <b>Бесплатный доступ</b> (всё включено)"
    if reason == "master_free": return "🎨 <b>Мастер InkFlow</b> · Безлимит"
    if reason == "sub": return f"⭐ <b>Подписка</b> до {info['until']} ({info['days_left']} дн.)"
    if reason == "gift": return f"🎁 <b>Подарок</b> до {info['until']} ({info['days_left']} дн.)"
    if reason == "credits": return f"💳 <b>Трафаретов:</b> {info['left']}"
    if reason == "trial": return f"🆓 <b>Триал:</b> осталось {info['left']} трафаретов"
    if reason == "expired": return "❌ <b>Доступ закончился</b>"
    if reason == "banned": return "🚫 <b>Заблокирован</b>"
    return "❓"

def payments_enabled() -> bool:
    return db_get_setting("stencil_payment_enabled", "1") == "1"

def is_admin(user_id: int) -> bool: return user_id in ADMIN_IDS


# ==========================================================
# СОСТОЯНИЯ
# ==========================================================
class TattooForm(StatesGroup):
    waiting_for_size = State()
    preview = State()

class AdminForm(StatesGroup):
    waiting_gift_username = State()
    waiting_gift_days = State()
    waiting_trial_limit = State()
    waiting_price = State()


# ==========================================================
# ОБРАБОТКА (CV)
# ==========================================================
def _clahe(gray_img):
    if not CV2_AVAILABLE: return gray_img
    arr = np.array(gray_img)
    cl = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    return Image.fromarray(cl.apply(arr))

def _edge_mask(gray_arr):
    gx = cv2.Sobel(gray_arr, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray_arr, cv2.CV_32F, 0, 1, ksize=3)
    mag = cv2.magnitude(gx, gy)
    if mag.max() == 0: return np.zeros_like(gray_arr)
    mag = cv2.normalize(mag, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    thr = int(np.percentile(mag, 82))
    edges = (mag > thr).astype(np.uint8) * 255
    return cv2.dilate(edges, np.ones((2, 2), np.uint8))

def atkinson_dither(img_gray):
    if not CV2_AVAILABLE: return img_gray.convert('1', dither=Image.Dither.FLOYDSTEINBERG)
    arr = np.array(img_gray).astype(np.float32)
    h, w = arr.shape
    out = np.zeros((h, w), dtype=np.uint8)
    for y in range(h):
        row = arr[y]; orow = out[y]
        for x in range(w):
            old = row[x]; new = 255.0 if old > 127 else 0.0
            orow[x] = int(new); err = (old - new) * 0.125
            if x + 1 < w: row[x + 1] += err
            if x + 2 < w: row[x + 2] += err
            if y + 1 < h:
                if x > 0: arr[y + 1, x - 1] += err
                arr[y + 1, x] += err
                if x + 1 < w: arr[y + 1, x + 1] += err
            if y + 2 < h: arr[y + 2, x] += err
    return Image.fromarray(out).convert('1')

def apply_thermal_mode(img_gray):
    """Умный алгоритм: четкие контуры + аккуратные точки (стиплинг)."""
    if not CV2_AVAILABLE: 
        return img_gray.convert('1', dither=Image.Dither.FLOYDSTEINBERG)

    arr = np.array(img_gray)
    
    # 1. Проверка на инверсию. Если картинка изначально темная (фон черный), делаем её светлой
    if np.mean(arr) < 127:
        arr = 255 - arr

    # 2. Сглаживание (убираем шум)
    arr = cv2.bilateralFilter(arr, 9, 75, 75)
    
    # 3. Выделяем контуры (Canny)
    edges = cv2.Canny(arr, 30, 100)
    
    # 4. Делаем точки для теней
    # Используем адаптивный порог, чтобы точки появлялись только в темных зонах
    # blockSize=9 (размер точки), C=10 (контраст)
    dots = cv2.adaptiveThreshold(arr, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 9, 10)
    
    # 5. Склеиваем: контуры делаем черными, а точки оставляем как есть
    # Инвертируем dots (чтобы точки были черными на белом)
    dots_inv = 255 - dots
    result = np.where(edges > 0, 0, dots_inv)
    
    # 6. Убираем одиночный мусор
    result = cv2.medianBlur(result.astype(np.uint8), 3)
    
    # 7. Легкая инверсия для красоты (если нужно, чтобы было как на твоих референсах - черное на белом)
    # На твоих картинках черные линии на белом фоне, так что инверсия не нужна.
    
    return Image.fromarray(result).convert('1')

async def generate_ai_stencil(image_bytes: bytes) -> bytes:
    """Отправляет картинку в нейросеть и получает чистый Line Art."""
    def _run():
        # Модель anime2sketch отлично вытаскивает контуры
        output = replicate.run(
            "lucataco/anime2sketch:4dbd1eb1f845e558641d752b9bc44b04c7d2ad00c62d11af31a1e2d0e3c7b057",
            input={"image": io.BytesIO(image_bytes)}
        )
        return output

    # Запускаем в фоне (чтобы бот не зависал)
    loop = asyncio.get_event_loop()
    result_url = await loop.run_in_executor(None, _run)
    
    # Скачиваем результат
    async with aiohttp.ClientSession() as session:
        async with session.get(result_url) as resp:
            return await resp.read()

def generate_pages(image_bytes: bytes, height_cm: int, rotation_angle: int = 0, inverted: bool = False):
    img = Image.open(io.BytesIO(image_bytes))
    if img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info):
        bg = Image.new('RGB', img.size, (255, 255, 255)); bg.paste(img, mask=img.split()[-1]); img = bg
    else: img = img.convert('RGB')

    if rotation_angle == 90: img = img.rotate(-90, expand=True)
    elif rotation_angle == 180: img = img.rotate(180, expand=True)
    elif rotation_angle == 270: img = img.rotate(90, expand=True)

    img_bw = apply_thermal_mode(img.convert('L'))
    if inverted: img_bw = ImageOps.invert(img_bw.convert('L'))

    bbox = ImageOps.invert(img_bw.convert('L')).getbbox()
    if bbox:
        pad = 5; w_o, h_o = img_bw.size
        nb = (max(0, bbox[0]-pad), max(0, bbox[1]-pad), min(w_o, bbox[2]+pad), min(h_o, bbox[3]+pad))
        if (nb[2]-nb[0]) > 10 and (nb[3]-nb[1]) > 10: img_bw = img_bw.crop(nb)

    target_h = int((height_cm / 2.54) * DPI)
    w_percent = target_h / float(img_bw.size[1])
    target_w = max(1, int(img_bw.size[0] * w_percent))

    img_res = img_bw.convert('L').resize((target_w, target_h), Image.Resampling.NEAREST).point(lambda x: 255 if x > 128 else 0, '1').convert('RGB')

    a4_w = int((A4_WIDTH_CM / 2.54) * DPI); a4_h = int((A4_HEIGHT_CM / 2.54) * DPI)
    marg = int((PAGE_MARGIN_CM / 2.54) * DPI)
    use_w = a4_w - 2 * marg; use_h = a4_h - 2 * marg

    cols = max(1, math.ceil(target_w / use_w)); rows = max(1, math.ceil(target_h / use_h))
    cell_w = target_w / cols; cell_h = target_h / rows

    try: font = ImageFont.truetype("arial.ttf", 32)
    except IOError: font = ImageFont.load_default()

    pages = []; total = rows * cols
    for r in range(rows):
        for c in range(cols):
            crop = img_res.crop((int(c*cell_w), int(r*cell_h), int((c+1)*cell_w), int((r+1)*cell_h)))
            page = Image.new('RGB', (a4_w, a4_h), (255, 255, 255))
            draw = ImageDraw.Draw(page)
            px, py = marg, marg
            page.paste(crop, (px, py))
            draw.rectangle([px, py, px+crop.width, py+crop.height], outline="red", width=2)
            cs, cw = 15, 4
            if r > 0:
                cx, cy = px + crop.width//2, py
                draw.line([(cx-cs, cy), (cx+cs, cy)], fill="blue", width=cw); draw.line([(cx, cy-cs), (cx, cy+cs)], fill="blue", width=cw)
            if r < rows - 1:
                cx, cy = px + crop.width//2, py + crop.height
                draw.line([(cx-cs, cy), (cx+cs, cy)], fill="blue", width=cw); draw.line([(cx, cy-cs), (cx, cy+cs)], fill="blue", width=cw)
            if c > 0:
                cx, cy = px, py + crop.height//2
                draw.line([(cx-cs, cy), (cx+cs, cy)], fill="blue", width=cw); draw.line([(cx, cy-cs), (cx, cy+cs)], fill="blue", width=cw)
            if c < cols - 1:
                cx, cy = px + crop.width, py + crop.height//2
                draw.line([(cx-cs, cy), (cx+cs, cy)], fill="blue", width=cw); draw.line([(cx, cy-cs), (cx, cy+cs)], fill="blue", width=cw)
            draw.text((px, min(py+crop.height+8, a4_h-40)), f"Лист {r*cols+c+1}/{total}  (ряд {r+1}, кол {c+1})  H {height_cm} см", fill="red", font=font)
            pages.append(page)
    return pages

def add_watermark(img: Image.Image) -> Image.Image:
    img = img.convert('RGBA')
    try: font = ImageFont.truetype("arial.ttf", max(18, img.width // 18))
    except IOError: font = ImageFont.load_default()
    text = "ПРЕДПРОСМОТР • НЕ ДЛЯ ПЕЧАТИ"
    tmp = Image.new('RGBA', (img.width * 2, img.height * 2), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(tmp)
    try:
        bbox = tdraw.textbbox((0, 0), text, font=font); tw, th = bbox[2]-bbox[0], bbox[3]-bbox[1]
    except AttributeError: tw, th = tdraw.textsize(text, font=font)
    for y in range(0, tmp.height, th + 100):
        for x in range(0, tmp.width, tw + 100): tdraw.text((x, y), text, fill=(0, 0, 0, 100), font=font)
    tmp = tmp.rotate(30, resample=Image.Resampling.BICUBIC, expand=False)
    left = (tmp.width - img.width) // 2; top = (tmp.height - img.height) // 2
    tmp = tmp.crop((left, top, left + img.width, top + img.height))
    return Image.alpha_composite(img, tmp).convert('RGB')

def page_to_jpeg_bytes(page: Image.Image, watermark: bool = True) -> bytes:
    preview = page.copy()
    preview.thumbnail((PREVIEW_MAX_PX, PREVIEW_MAX_PX), Image.Resampling.LANCZOS)
    if watermark: preview = add_watermark(preview)
    buf = io.BytesIO(); preview.save(buf, format="JPEG", quality=PREVIEW_QUALITY); buf.seek(0)
    return buf.read()


# ==========================================================
# КЛАВИАТУРЫ
# ==========================================================
def make_preview_keyboard(use_rembg: bool, can_rembg: bool, inverted: bool = False):
    r_lbl = "↩️ Вернуть фон" if use_rembg else ("🪄 Убрать фон" if can_rembg else "🔒 Убрать фон (PRO)")
    i_lbl = "◻️ Вернуть цвета" if inverted else "◼️ Инверсия"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="↺ Влево", callback_data="rot_left"), InlineKeyboardButton(text="↻ Вправо", callback_data="rot_right")],
        [InlineKeyboardButton(text=i_lbl, callback_data="toggle_invert")],
        [InlineKeyboardButton(text=r_lbl, callback_data="toggle_rembg")],
        [InlineKeyboardButton(text="✨ Сделать ИИ-эскиз", callback_data="ai_stencil")], # НОВАЯ КНОПКА
        [InlineKeyboardButton(text="✅ Скачать PDF", callback_data="dl_pdf")],
    ])

def make_main_menu_keyboard():
    rows = []
    if payments_enabled():
        rows.append([InlineKeyboardButton(text="⭐ Купить подписку", callback_data="show_pricing")])
        rows.append([InlineKeyboardButton(text="💳 Купить трафареты", callback_data="show_packages")])
    rows.append([InlineKeyboardButton(text="📜 История", callback_data="show_history"), InlineKeyboardButton(text="🎁 Пригласить друга", callback_data="show_referral")])
    rows.append([InlineKeyboardButton(text="❓ Помощь", callback_data="show_help")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def make_reply_keyboard(user_id: int = 0):
    kb = [
        [KeyboardButton(text="📋 Меню"), KeyboardButton(text="📊 Статус")],
        [KeyboardButton(text="📜 История"), KeyboardButton(text="❓ Помощь")]
    ]
    if is_admin(user_id):
        kb.append([KeyboardButton(text="👑 Админка")])
    return ReplyKeyboardMarkup(keyboard=kb, resize_keyboard=True, is_persistent=True, input_field_placeholder="Отправь картинку или выбери действие...")

def make_pricing_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📅 1 месяц — {get_price('stencil_price_month', '250')} ⭐", callback_data="buy_month")],
        [InlineKeyboardButton(text=f"📅 6 месяцев — {get_price('stencil_price_6month', '1200')} ⭐", callback_data="buy_6month")],
        [InlineKeyboardButton(text=f"📅 1 год — {get_price('stencil_price_year', '1990')} ⭐", callback_data="buy_year")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back_to_menu")],
    ])

def make_packages_keyboard():
    s, m, l = get_pack("small"), get_pack("medium"), get_pack("large")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💳 {s['credits']} шт — {s['price']} ⭐", callback_data="buy_pkg_small")],
        [InlineKeyboardButton(text=f"💳 {m['credits']} шт — {m['price']} ⭐", callback_data="buy_pkg_medium")],
        [InlineKeyboardButton(text=f"💳 {l['credits']} шт — {l['price']} ⭐", callback_data="buy_pkg_large")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back_to_menu")],
    ])

def make_admin_panel():
    pay = "✅ вкл" if payments_enabled() else "❌ выкл"
    mf = "✅ бесплатно" if db_get_setting("stencil_masters_free", "1") == "1" else "❌ платно"
    trial = get_trial_limit()
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"💰 Оплата: {pay}", callback_data="admin_toggle_payment")],
        [InlineKeyboardButton(text=f"🎨 Мастерам InkFlow: {mf}", callback_data="admin_toggle_masters_free")],
        [InlineKeyboardButton(text=f"🆓 Триал: {trial} шт.", callback_data="admin_set_trial")],
        [InlineKeyboardButton(text="💵 Настроить цены", callback_data="admin_prices")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats"), InlineKeyboardButton(text="👥 Юзеры", callback_data="admin_users")],
        [InlineKeyboardButton(text="🎁 Подарить подписку", callback_data="admin_gift")],
        [InlineKeyboardButton(text="⬅️ В меню", callback_data="back_to_menu")]
    ])

def make_admin_prices_panel():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📅 Месяц: {get_price('stencil_price_month', '250')} ⭐", callback_data="admin_price_month")],
        [InlineKeyboardButton(text=f"📅 6 мес: {get_price('stencil_price_6month', '1200')} ⭐", callback_data="admin_price_6month")],
        [InlineKeyboardButton(text=f"📅 Год: {get_price('stencil_price_year', '1990')} ⭐", callback_data="admin_price_year")],
        [InlineKeyboardButton(text=f"💳 Пакет {get_pack('small')['credits']} шт: {get_pack('small')['price']} ⭐", callback_data="admin_pkg_small")],
        [InlineKeyboardButton(text=f"💳 Пакет {get_pack('medium')['credits']} шт: {get_pack('medium')['price']} ⭐", callback_data="admin_pkg_medium")],
        [InlineKeyboardButton(text=f"💳 Пакет {get_pack('large')['credits']} шт: {get_pack('large')['price']} ⭐", callback_data="admin_pkg_large")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back")]
    ])


# ==========================================================
# АЛЬБОМ И ОБНОВЛЕНИЕ
# ==========================================================
async def send_album(chat_id, pages, height_cm, rotation, use_rembg=False, old_album_ids=None, old_control_id=None, can_rembg=True, state_data=None):
    if old_album_ids:
        for mid in old_album_ids:
            try: await bot.delete_message(chat_id, mid)
            except: pass
    if old_control_id:
        try: await bot.delete_message(chat_id, old_control_id)
        except: pass
    album_ids = []; total = len(pages)
    for start in range(0, total, MAX_ALBUM_SIZE):
        chunk = pages[start:start + MAX_ALBUM_SIZE]
        if len(chunk) == 1:
            buf = await asyncio.to_thread(page_to_jpeg_bytes, chunk[0])
            msg = await bot.send_photo(chat_id=chat_id, photo=types.BufferedInputFile(buf, filename=f"page_{start + 1}.jpg"), caption=f"📄 Лист {start + 1} из {total}")
            album_ids.append(msg.message_id)
        else:
            media = []
            for i, p in enumerate(chunk):
                buf = await asyncio.to_thread(page_to_jpeg_bytes, p)
                media.append(types.InputMediaPhoto(media=types.BufferedInputFile(buf, filename=f"page_{start+i+1}.jpg"), caption=(f"📄 Листы {start + 1}–{start + len(chunk)} из {total}" if i == 0 else None)))
            messages = await bot.send_media_group(chat_id=chat_id, media=media)
            album_ids.extend([m.message_id for m in messages])
    rembg_status = "✅ вкл" if use_rembg else "❌ выкл"
    inverted = state_data.get("inverted", False) if state_data else False
    caption = (
        f"✅ <b>Трафарет готов!</b>\n\n"
        f"📐 Высота: <b>{height_cm} см</b>\n"
        f"📄 Листов А4: <b>{total}</b>\n"
        f"🔄 Поворот: <b>{rotation}°</b>{'  ◼️ инверсия' if inverted else ''}\n"
        f"🖨 Режим: <b>Термопринтер</b>\n"
        f"🪄 Удаление фона: <b>{rembg_status}</b>"
    )
    control = await bot.send_message(chat_id=chat_id, text=caption, reply_markup=make_preview_keyboard(use_rembg, can_rembg, inverted))
    return album_ids, control.message_id

async def refresh_album(chat_id: int, state: FSMContext):
    data = await state.get_data()
    active = data.get('cleaned_bytes') if data.get('use_rembg') else data.get('image_bytes')
    pages = await asyncio.to_thread(generate_pages, active, data.get('height_cm'), data.get('rotation', 0), data.get('inverted', False))
    ids, cid = await send_album(chat_id, pages, data.get('height_cm'), data.get('rotation', 0), data.get('use_rembg', False), data.get('album_msg_ids', []), data.get('control_msg_id'), can_use_rembg(chat_id), data)
    await state.update_data(album_msg_ids=ids, control_msg_id=cid)
    return pages


# ==========================================================
# СТАРТ И МЕНЮ
# ==========================================================
@dp.message(Command("start"))
async def cmd_start(message: types.Message, command: CommandObject, state: FSMContext):
    await state.clear()
    user_id = message.from_user.id
    db_create_or_update_user(user_id, message.from_user.username, message.from_user.first_name)
    args = command.args or ""
    referrer_id = None
    if args.startswith("ref_"):
        try: referrer_id = int(args.replace("ref_", ""))
        except: pass
    if referrer_id and referrer_id != user_id:
        user = db_get_user(user_id)
        if not user.get("referrer_id"):
            db_update(user_id, referrer_id=referrer_id)
            now = datetime.now(); base = parse_date(user["gifted_until"]) or now
            if base < now: base = now
            db_update(user_id, gifted_until=(base + timedelta(days=REFERRAL_DAYS_FOR_FRIEND)).isoformat())
            try:
                if db_get_user(referrer_id):
                    await bot.send_message(referrer_id, f"🎉 <b>Новый пользователь по твоей ссылке!</b>\n+{REFERRAL_BONUS_DAYS} дней, если он оплатит подписку.")
            except: pass
            await message.answer(f"🎁 Тебе начислено <b>{REFERRAL_DAYS_FOR_FRIEND} дня</b> доступа!\n\nОтправь картинку эскиза.", reply_markup=make_reply_keyboard(user_id))
            return
    text = (
        f"👋 <b>Привет, {message.from_user.first_name or 'друг'}!</b>\n\n"
        f"Я — бот для создания трафаретов тату. Отправь картинку — я подготовлю её к печати.\n\n"
        f"📊 <b>Твой статус:</b>\n{access_status_text(user_id)}\n\n"
    )
    if not payments_enabled():
        text += "🎁 <i>Сейчас бот полностью бесплатный!</i>\n\n"
    text += "💡 <i>Используй кнопки ниже.</i>"
    await message.answer(text, reply_markup=make_reply_keyboard(user_id))

@dp.message(Command("menu"))
@dp.message(F.text == "📋 Меню")
async def cmd_menu(message: types.Message):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    text = f"📋 <b>Главное меню</b>\n\n📊 {access_status_text(message.from_user.id)}\n\n"
    if not payments_enabled():
        text += "🎁 <i>Бот полностью бесплатный</i>\n\n"
    text += "Выбери действие:"
    await message.answer(text, reply_markup=make_main_menu_keyboard())

@dp.message(Command("status"))
@dp.message(F.text == "📊 Статус")
async def cmd_status(message: types.Message):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer(f"📊 <b>Твой статус</b>\n\n{access_status_text(message.from_user.id)}\n\n<i>Отправь картинку, чтобы сделать трафарет.</i>", reply_markup=make_main_menu_keyboard())

HELP_TEXT = (
    "📖 <b>Как пользоваться</b>\n\n"
    "<b>1. Отправь картинку</b> эскиза.\n"
    "<b>2. Введи ВЫСОТУ</b> трафарета в см.\n"
    "<b>3. Настрой:</b>\n"
    "   ↺ ↻ — поворот\n"
    "   ◼️ — инверсия\n"
    "   🪄 — убрать фон (для мастеров и подписчиков)\n"
    "<b>4. Скачай PDF.</b>\n\n"
    "<i>Мастерам InkFlow — безлимит бесплатно.</i>"
)

@dp.message(Command("help"))
@dp.message(F.text == "❓ Помощь")
async def cmd_help(message: types.Message):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await message.answer(HELP_TEXT + f"\n\n💬 Вопросы? {CONTACT}", reply_markup=make_reply_keyboard(message.from_user.id))

@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=make_reply_keyboard(message.from_user.id))

async def send_history(chat_id: int, user_id: int):
    items = db_get_history(user_id, limit=HISTORY_LIMIT)
    if not items:
        await bot.send_message(chat_id, "📜 <b>История пуста</b>\n\nОтправь картинку, чтобы сделать первый трафарет.", reply_markup=make_reply_keyboard(user_id))
        return

    await bot.send_message(chat_id, f"📜 <b>Последние трафареты</b> ({len(items)})", reply_markup=make_reply_keyboard(user_id))
    for item in items:
        try:
            full = db_get_history_item(item["id"], user_id)
            if not full: continue
            src = full["cleaned_bytes"] if full["use_rembg"] and full["cleaned_bytes"] else full["image_bytes"]
            img = Image.open(io.BytesIO(src))
            img.thumbnail((300, 300))
            if img.mode != 'RGB': img = img.convert('RGB')
            buf = io.BytesIO(); img.save(buf, format="JPEG", quality=80); buf.seek(0)

            flags = []
            if item["use_rembg"]: flags.append("🪄")
            if item["rotation"]: flags.append(f"🔄{item['rotation']}°")
            flags_str = " ".join(flags) if flags else "—"
            
            kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="📥 Скачать PDF", callback_data=f"hist_dl_{item['id']}")]])
            await bot.send_photo(chat_id=chat_id, photo=types.BufferedInputFile(buf.read(), filename="hist.jpg"), caption=f"📐 <b>{item['height_cm']} см</b> · {flags_str}\n<i>{item['created_at'][:16]}</i>", reply_markup=kb)
        except Exception as e: 
            logging.exception(f"Ошибка истории: {e}")

@dp.message(Command("history"))
@dp.message(F.text == "📜 История")
async def cmd_history(message: types.Message):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    await send_history(message.chat.id, message.from_user.id)

# ============ МЕНЮ КОЛБЭКИ ============
@dp.callback_query(F.data == "back_to_menu")
async def cb_back(callback: types.CallbackQuery):
    text = f"📋 <b>Главное меню</b>\n\n📊 {access_status_text(callback.from_user.id)}\n\n"
    if not payments_enabled(): text += "🎁 <i>Бот полностью бесплатный</i>\n\n"
    text += "Выбери действие:"
    await safe_edit(callback.message, text, make_main_menu_keyboard())
    await callback.answer()

@dp.callback_query(F.data == "show_history")
async def menu_history(callback: types.CallbackQuery):
    await callback.message.delete()
    await send_history(callback.message.chat.id, callback.from_user.id)
    await callback.answer()

@dp.callback_query(F.data == "show_help")
async def menu_help(callback: types.CallbackQuery):
    await safe_edit(callback.message, HELP_TEXT + f"\n\n💬 {CONTACT}", make_main_menu_keyboard())
    await callback.answer()

@dp.callback_query(F.data == "show_referral")
async def show_referral(callback: types.CallbackQuery):
    ref_link = f"https://t.me/{BOT_USERNAME}?start=ref_{callback.from_user.id}"
    text = (f"🎁 <b>Пригласи друга</b>\n\nЗа каждого — <b>{REFERRAL_BONUS_DAYS} дней подписки</b>.\n\n"
            f"Твоя ссылка:\n<code>{ref_link}</code>\n\n👥 Приглашено: <b>{db_referrals_count(callback.from_user.id)}</b>")
    await safe_edit(callback.message, text, make_main_menu_keyboard())
    await callback.answer()

@dp.callback_query(F.data == "show_pricing")
async def show_pricing(callback: types.CallbackQuery):
    if not payments_enabled():
        await callback.answer("🎁 Сейчас всё бесплатно!", show_alert=True); return
    text = (f"⭐ <b>Подписка</b>\n\n• ♾ Безлимит\n• 🪄 Удаление фона\n• 📄 Нарезка А4\n\nВыбери тариф:")
    await safe_edit(callback.message, text, make_pricing_keyboard())
    await callback.answer()

@dp.callback_query(F.data == "show_packages")
async def show_packages(callback: types.CallbackQuery):
    if not payments_enabled():
        await callback.answer("🎁 Сейчас всё бесплатно!", show_alert=True); return
    text = "💳 <b>Пакеты трафаретов</b>\n\nПакеты не сгорают."
    await safe_edit(callback.message, text, make_packages_keyboard())
    await callback.answer()

# ============ ОПЛАТА ============
@dp.callback_query(F.data.in_(["buy_month", "buy_6month", "buy_year"]))
async def buy_subscription(callback: types.CallbackQuery):
    if not payments_enabled():
        await callback.answer("🎁 Всё бесплатно!", show_alert=True); return
    data = {
        "buy_month": ("sub_month", "Подписка 1 месяц", get_price('stencil_price_month', '250'), 30),
        "buy_6month": ("sub_6month", "Подписка 6 месяцев", get_price('stencil_price_6month', '1200'), 180),
        "buy_year": ("sub_year", "Подписка 1 год", get_price('stencil_price_year', '1990'), 365),
    }
    payload, title, price, days = data[callback.data]
    await bot.send_invoice(chat_id=callback.from_user.id, title=title, description=f"Доступ на {days} дней.", payload=payload, provider_token="", currency="XTR", prices=[LabeledPrice(label=title, amount=price)])
    await callback.answer()

@dp.callback_query(F.data.in_(["buy_pkg_small", "buy_pkg_medium", "buy_pkg_large"]))
async def buy_package(callback: types.CallbackQuery):
    if not payments_enabled():
        await callback.answer("🎁 Всё бесплатно!", show_alert=True); return
    data = {
        "buy_pkg_small": ("pkg_small", get_pack("small")),
        "buy_pkg_medium": ("pkg_medium", get_pack("medium")),
        "buy_pkg_large": ("pkg_large", get_pack("large")),
    }
    payload, pkg = data[callback.data]
    await bot.send_invoice(chat_id=callback.from_user.id, title=f"Пакет {pkg['credits']} трафаретов", description=f"{pkg['credits']} трафаретов. Не сгорают.", payload=payload, provider_token="", currency="XTR", prices=[LabeledPrice(label=f"Пакет", amount=pkg['price'])])
    await callback.answer()

@dp.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery): await q.answer(ok=True)

@dp.message(F.successful_payment)
async def on_payment(message: types.Message):
    user_id = message.from_user.id; payload = message.successful_payment.invoice_payload; user = db_get_user(user_id); now = datetime.now()
    if payload.startswith("sub_"):
        days = {"sub_month": 30, "sub_6month": 180, "sub_year": 365}.get(payload, 30)
        current = parse_date(user["sub_until"]); base = current if current and current > now else now
        new_until = base + timedelta(days=days)
        db_update(user_id, sub_until=new_until.isoformat())
        await message.answer(f"🎉 <b>Подписка активирована!</b>\n\nДо: <b>{new_until.strftime('%d.%m.%Y')}</b>", reply_markup=make_main_menu_keyboard())
        await reward_referrer(user_id)
    elif payload.startswith("pkg_"):
        pack_name = payload.replace("pkg_", "")
        pkg = get_pack(pack_name)
        if pkg["credits"] > 0:
            db_increment(user_id, "credits", pkg["credits"])
            new_credits = (user["credits"] or 0) + pkg["credits"]
            await message.answer(f"🎉 <b>Пакет куплен!</b>\n\n+{pkg['credits']} трафаретов. Всего: <b>{new_credits}</b>", reply_markup=make_main_menu_keyboard())

async def reward_referrer(user_id: int):
    user = db_get_user(user_id)
    if not user or not user.get("referrer_id") or user.get("ref_rewarded"): return
    referrer_id = user["referrer_id"]; referrer = db_get_user(referrer_id)
    if not referrer: return
    now = datetime.now(); base = parse_date(referrer["sub_until"]); base = base if base and base > now else now
    new_until = base + timedelta(days=REFERRAL_BONUS_DAYS)
    db_update(referrer_id, sub_until=new_until.isoformat()); db_update(user_id, ref_rewarded=1)
    try: await bot.send_message(referrer_id, f"🎉 +{REFERRAL_BONUS_DAYS} дней!\nДо: <b>{new_until.strftime('%d.%m.%Y')}</b>")
    except: pass

# ============ КАРТИНКИ ============
@dp.message(F.photo)
async def handle_photo(message: types.Message, state: FSMContext):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    ok, reason, _ = check_access(message.from_user.id)
    if not ok:
        await message.answer("❌ <b>Доступ закончился.</b>", reply_markup=make_main_menu_keyboard()); return
    photo = message.photo[-1]; file_info = await bot.get_file(photo.file_id); downloaded = await bot.download_file(file_info.file_path); img_bytes = downloaded.read()
    await state.update_data(image_bytes=img_bytes, cleaned_bytes=None, use_rembg=False, rotation=0, inverted=False, charged=False)
    await message.answer(f"📐 <b>Какая высота трафарета?</b>\n\nНапиши число в сантиметрах (например, 20):")
    await state.set_state(TattooForm.waiting_for_size)

@dp.message(F.document)
async def handle_document(message: types.Message, state: FSMContext):
    db_create_or_update_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    ok, reason, _ = check_access(message.from_user.id)
    if not ok:
        await message.answer("❌ <b>Доступ закончился.</b>", reply_markup=make_main_menu_keyboard()); return
    doc = message.document
    if not doc.mime_type or not doc.mime_type.startswith('image/'):
        await message.answer("⚠️ Пришли картинку (PNG/JPG) или фото."); return
    file_info = await bot.get_file(doc.file_id); downloaded = await bot.download_file(file_info.file_path); img_bytes = downloaded.read()
    await state.update_data(image_bytes=img_bytes, cleaned_bytes=None, use_rembg=False, rotation=0, inverted=False, charged=False)
    await message.answer(f"📐 <b>Какая высота трафарета?</b>\n\nНапиши число в сантиметрах (например, 20):")
    await state.set_state(TattooForm.waiting_for_size)

@dp.message(TattooForm.waiting_for_size)
async def handle_size(message: types.Message, state: FSMContext):
    text = (message.text or "").strip()
    if text in ["📋 Меню", "📊 Статус", "📜 История", "❓ Помощь", "👑 Админка"]:
        await state.clear()
        if text == "📋 Меню": await cmd_menu(message)
        elif text == "📊 Статус": await cmd_status(message)
        elif text == "📜 История": await cmd_history(message)
        elif text == "❓ Помощь": await cmd_help(message)
        elif text == "👑 Админка": await cmd_admin(message)
        return
    user_id = message.from_user.id; ok, reason, info = check_access(user_id)
    if not ok:
        await message.answer("❌ Доступ закончился.", reply_markup=make_main_menu_keyboard()); await state.clear(); return
    try:
        height_cm = int(text)
        if height_cm <= 0 or height_cm > 200: raise ValueError
    except:
        await message.answer("⚠️ Введи корректное число (1-200 см):"); return
    await state.update_data(height_cm=height_cm)
    status = await message.answer("⏳ <i>Генерирую предпросмотр...</i>")
    user = db_get_user(user_id); charged_ok = False
    try:
        if reason == "trial":
            db_update(user_id, trial_used=user["trial_used"] + 1); charged_ok = True
        elif reason == "credits":
            db_increment(user_id, "credits", -1); charged_ok = True

        await refresh_album(message.chat.id, state); await status.delete()
        await state.update_data(charged=True); await state.set_state(TattooForm.preview)

        if reason == "trial":
            left = get_trial_limit() - (user["trial_used"] + 1)
            if left <= 0: await message.answer("⚠️ Это был последний бесплатный. Дальше — купи подписку.", reply_markup=make_main_menu_keyboard() if payments_enabled() else None)
            else: await message.answer(f"🆓 Осталось бесплатных: <b>{left}</b>")
        elif reason == "credits":
            left = (user["credits"] or 0) - 1
            if left > 0: await message.answer(f"💳 Осталось: <b>{left}</b>")
            else: await message.answer("💳 Пакет израсходован.", reply_markup=make_main_menu_keyboard() if payments_enabled() else None)
        elif reason == "master_free":
            await message.answer("🎨 <b>Рад помочь, мастер! 🖤</b>")
        elif reason == "free_mode":
            await message.answer("🎁 <b>Готово!</b>")
    except Exception as e:
        logging.exception("Ошибка предпросмотра")
        if charged_ok:
            try:
                if reason == "trial": db_increment(user_id, "trial_used", -1)
                elif reason == "credits": db_increment(user_id, "credits", 1)
            except: pass
        try: await status.edit_text(f"❌ Ошибка: {e}")
        except: await message.answer(f"❌ Ошибка: {e}")
        await state.clear()

@dp.callback_query(lambda c: c.data in ["rot_left", "rot_right"], TattooForm.preview)
async def rotate_preview(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data(); cur = data.get('rotation', 0); new = (cur - 90) % 360 if callback.data == "rot_left" else (cur + 90) % 360
    await state.update_data(rotation=new)
    try: await refresh_album(callback.message.chat.id, state); await callback.answer(f"Поворот: {new}°")
    except Exception as e: await callback.answer(f"Ошибка: {e}", show_alert=True)

@dp.callback_query(lambda c: c.data == "toggle_invert", TattooForm.preview)
async def toggle_invert(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data(); inverted = data.get('inverted', False)
    await state.update_data(inverted=not inverted)
    try: await refresh_album(callback.message.chat.id, state); await callback.answer("◻️ Вернул" if inverted else "◼️ Инвертировано")
    except Exception as e: await callback.answer(f"Ошибка: {e}", show_alert=True)

@dp.callback_query(lambda c: c.data == "toggle_rembg", TattooForm.preview)
async def toggle_rembg(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id; ok, reason, _ = check_access(user_id)
    if not ok:
        await callback.message.answer("❌ Доступ закончился.", reply_markup=make_main_menu_keyboard()); await callback.answer(); return
    if not can_use_rembg(user_id):
        await callback.message.answer("🪄 <b>Удаление фона доступно мастерам и подписчикам.</b>", reply_markup=make_pricing_keyboard() if payments_enabled() else None); await callback.answer("Только по подписке", show_alert=True); return
    if not REMBG_AVAILABLE: await callback.answer("Недоступно", show_alert=True); return
    data = await state.get_data(); use_rembg = data.get('use_rembg', False); cleaned = data.get('cleaned_bytes')
    if use_rembg:
        await state.update_data(use_rembg=False); await refresh_album(callback.message.chat.id, state); await callback.answer("↩️ Вернул"); return
    if cleaned:
        await state.update_data(use_rembg=True); await refresh_album(callback.message.chat.id, state); await callback.answer("🪄 Убрал фон"); return
    status = await callback.message.answer("🪄 <i>Убираю фон...</i>"); await callback.answer()
    try:
        original = Image.open(io.BytesIO(data['image_bytes']))
        cleaned_img = await asyncio.to_thread(rembg_remove, original)
        buf = io.BytesIO(); cleaned_img.save(buf, format="PNG"); await state.update_data(cleaned_bytes=buf.getvalue(), use_rembg=True)
        await refresh_album(callback.message.chat.id, state); await status.delete()
    except Exception as e:
        logging.exception("rembg error")
        try: await status.edit_text(f"❌ Ошибка: {e}")
        except: pass
@dp.callback_query(lambda c: c.data == "ai_stencil", TattooForm.preview)
async def make_ai_stencil(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    ok, reason, _ = check_access(user_id)
    if not ok:
        await callback.message.answer("❌ Доступ закончился."); await callback.answer(); return

    data = await state.get_data()
    if data.get("ai_generated"):
        await callback.answer("ИИ-эскиз уже сгенерирован", show_alert=True)
        return

    status = await callback.message.answer("✨ <i>Нейросеть рисует эскиз (10-20 сек)...</i>")
    await callback.answer()

    try:
        image_bytes = data.get('image_bytes')
        
        # Отправляем в ИИ
        ai_image_bytes = await generate_ai_stencil(image_bytes)
        
        # Сохраняем результат
        await state.update_data(cleaned_bytes=ai_image_bytes, use_rembg=False, ai_generated=True)
        
        # Обновляем предпросмотр (теперь картинки будут на основе ИИ)
        await refresh_album(callback.message.chat.id, state)
        await status.delete()
        
    except Exception as e:
        logging.exception("AI error")
        try: await status.edit_text(f"❌ Ошибка ИИ: {e}")
        except: pass
@dp.callback_query(lambda c: c.data == "dl_pdf", TattooForm.preview)
async def download_pdf(callback: types.CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id; ok, reason, info = check_access(user_id)
    if not ok:
        await callback.message.answer("❌ Доступ закончился.", reply_markup=make_main_menu_keyboard()); await callback.answer(); return
    data = await state.get_data(); height_cm = data.get('height_cm'); rotation = data.get('rotation', 0); use_rembg = data.get('use_rembg', False); inverted = data.get('inverted', False)
    active = data.get('cleaned_bytes') if use_rembg else data.get('image_bytes')
    await callback.answer("Генерирую PDF...")
    try:
        pages = await asyncio.to_thread(generate_pages, active, height_cm, rotation, inverted)
        pdf_buffer = io.BytesIO()
        if pages: pages[0].save(pdf_buffer, format="PDF", resolution=DPI, save_all=True, append_images=pages[1:])
        pdf_buffer.seek(0)
        notes = []
        if use_rembg: notes.append("🪄 фон удалён")
        if inverted: notes.append("◼️ инверсия")
        notes_str = ("\n" + ", ".join(notes)) if notes else ""
        await callback.message.answer_document(types.BufferedInputFile(pdf_buffer.read(), filename=f"tattoo_{height_cm}cm.pdf"), caption=f"✅ <b>Готово!</b>\nВысота: <b>{height_cm} см</b>, листов: <b>{len(pages)}</b>.{notes_str}\n🖨 Печатай на А4 без масштабирования.")
        try: db_save_history(user_id=user_id, image_bytes=data.get('image_bytes'), cleaned_bytes=data.get('cleaned_bytes'), height_cm=height_cm, rotation=rotation, thickness=0, threshold_offset=0, mode="thermal", use_rembg=use_rembg)
        except Exception as e: logging.exception(f"История: {e}")
        try:
            user = db_get_user(user_id); db_update(user_id, total_generated=user["total_generated"] + 1)
        except: pass
    except Exception as e:
        logging.exception("PDF error"); await callback.answer(f"Ошибка: {e}", show_alert=True)

@dp.callback_query(lambda c: c.data.startswith("hist_dl_"))
async def history_download(callback: types.CallbackQuery):
    user_id = callback.from_user.id; ok, reason, _ = check_access(user_id)
    if not ok:
        await callback.message.answer("❌ Доступ закончился.", reply_markup=make_main_menu_keyboard()); await callback.answer(); return
    try: item_id = int(callback.data.replace("hist_dl_", ""))
    except ValueError: await callback.answer("Ошибка", show_alert=True); return
    item = db_get_history_item(item_id, user_id)
    if not item: await callback.answer("Не найдено", show_alert=True); return
    await callback.answer("Генерирую PDF...")
    try:
        active = item["cleaned_bytes"] if item["use_rembg"] and item["cleaned_bytes"] else item["image_bytes"]
        pages = await asyncio.to_thread(generate_pages, active, item["height_cm"], item["rotation"], False)
        pdf_buffer = io.BytesIO()
        if pages: pages[0].save(pdf_buffer, format="PDF", resolution=DPI, save_all=True, append_images=pages[1:])
        pdf_buffer.seek(0)
        await callback.message.answer_document(types.BufferedInputFile(pdf_buffer.read(), filename=f"history_{item_id}.pdf"), caption=f"✅ Из истории: высота <b>{item['height_cm']} см</b>, листов: <b>{len(pages)}</b>")
    except Exception as e:
        logging.exception("History PDF error"); await callback.answer(f"Ошибка: {e}", show_alert=True)

# ============ АДМИНКА ============
@dp.message(Command("admin"))
@dp.message(F.text == "👑 Админка")
async def cmd_admin(message: types.Message):
    if not is_admin(message.from_user.id): return
    await message.answer("👑 <b>Админ-панель</b>\n\nНастрой бота:", reply_markup=make_admin_panel())

@dp.callback_query(F.data == "admin_back")
async def admin_back(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    await safe_edit(callback.message, "👑 <b>Админ-панель</b>\n\nНастрой бота:", make_admin_panel())
    await callback.answer()

@dp.callback_query(F.data == "admin_toggle_payment")
async def admin_toggle_payment(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    current = db_get_setting("stencil_payment_enabled", "1")
    new = "0" if current == "1" else "1"
    db_set_setting("stencil_payment_enabled", new)
    status = "✅ включена" if new == "1" else "❌ отключена (всё бесплатно)"
    await callback.answer(f"Оплата {status}", show_alert=True)
    await safe_edit(callback.message, "👑 <b>Админ-панель</b>\n\nНастрой бота:", make_admin_panel())

@dp.callback_query(F.data == "admin_toggle_masters_free")
async def admin_toggle_masters_free(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    current = db_get_setting("stencil_masters_free", "1")
    new = "0" if current == "1" else "1"
    db_set_setting("stencil_masters_free", new)
    status = "✅ мастерам бесплатно" if new == "1" else "❌ мастера платят как все"
    await callback.answer(status, show_alert=True)
    await safe_edit(callback.message, "👑 <b>Админ-панель</b>\n\nНастрой бота:", make_admin_panel())

@dp.callback_query(F.data == "admin_set_trial")
async def admin_set_trial(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id): return
    current = get_trial_limit()
    await callback.message.answer(f"🆓 <b>Триал-лимит</b>\n\nСейчас: <b>{current}</b> трафаретов для новых юзеров.\n\nВведи новое число (0 — отключить):")
    await state.set_state(AdminForm.waiting_trial_limit)
    await callback.answer()

@dp.message(AdminForm.waiting_trial_limit)
async def admin_save_trial_limit(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    try:
        val = int(message.text.strip())
        if val < 0 or val > 1000: raise ValueError
    except:
        await message.answer("Число 0-1000:"); return
    db_set_setting("stencil_trial_limit", val)
    await state.clear()
    await message.answer(f"✅ Триал-лимит: <b>{val}</b>", reply_markup=make_admin_panel())

@dp.callback_query(F.data == "admin_prices")
async def admin_prices(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    await safe_edit(callback.message, "💵 <b>Настройка цен</b>\n\nНажми на пункт, чтобы изменить:", make_admin_prices_panel())
    await callback.answer()

PRICE_FIELDS = {
    "admin_price_month": ("stencil_price_month", "📅 Цена подписки 1 месяц (⭐):"),
    "admin_price_6month": ("stencil_price_6month", "📅 Цена подписки 6 месяцев (⭐):"),
    "admin_price_year": ("stencil_price_year", "📅 Цена подписки 1 год (⭐):"),
    "admin_pkg_small": ("stencil_pkg_small_price", "💳 Цена пакета 10 шт (⭐):"),
    "admin_pkg_medium": ("stencil_pkg_medium_price", "💳 Цена пакета 30 шт (⭐):"),
    "admin_pkg_large": ("stencil_pkg_large_price", "💳 Цена пакета 100 шт (⭐):"),
}

@dp.callback_query(F.data.in_(PRICE_FIELDS.keys()))
async def admin_edit_price(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id): return
    key, prompt = PRICE_FIELDS[callback.data]
    current = db_get_setting(key, "0")
    await callback.message.answer(f"{prompt}\n\nСейчас: <b>{current}</b>\n\nВведи новое значение:")
    await state.update_data(price_key=key)
    await state.set_state(AdminForm.waiting_price)
    await callback.answer()

@dp.message(AdminForm.waiting_price)
async def admin_save_price(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    try:
        val = int(message.text.strip())
        if val < 0 or val > 100000: raise ValueError
    except:
        await message.answer("Число 0-100000:"); return
    data = await state.get_data(); key = data.get("price_key")
    if not key: await state.clear(); return
    db_set_setting(key, val)
    await state.clear()
    await message.answer(f"✅ Обновлено", reply_markup=make_admin_prices_panel())

@dp.callback_query(F.data == "admin_stats")
async def admin_stats(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    s = db_get_admin_stats()
    pay_status = "✅ включена" if payments_enabled() else "❌ отключена (всё бесплатно)"
    mf_status = "✅ мастерам бесплатно" if db_get_setting("stencil_masters_free", "1") == "1" else "❌ мастера платят"
    text = (f"📊 <b>Статистика</b>\n\n"
            f"👥 Юзеров: <b>{s['users']}</b>\n"
            f"🎨 Мастеров: <b>{s['masters']}</b>\n"
            f"⭐ Подписок: <b>{s['subs']}</b>\n"
            f"🖼 PDF: <b>{s['total_pdf']}</b>\n\n"
            f"💰 Оплата: {pay_status}\n"
            f"🎁 Мастерам: {mf_status}\n"
            f"🆓 Триал: <b>{get_trial_limit()}</b>")
    await safe_edit(callback.message, text, InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back")]]))
    await callback.answer()

@dp.callback_query(F.data == "admin_users")
async def admin_users(callback: types.CallbackQuery):
    if not is_admin(callback.from_user.id): return
    users = db_all_users(); lines = []; now = datetime.now()
    for u in users[:30]:
        uid, uname, fname, trial, sub, gift, credits, gen = u
        s, g = parse_date(sub), parse_date(gift)
        st = "⭐" if s and s > now else "🎁" if g and g > now else "💳" if (credits or 0) > 0 else "🆓" if trial < get_trial_limit() else "❌"
        lines.append(f"{st} <code>{uid}</code> @{uname or '—'} — PDF: {gen}")
    text = "👥 <b>Последние юзеры:</b>\n\n" + ("\n".join(lines) if lines else "пусто")
    await safe_edit(callback.message, text, InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data="admin_back")]]))
    await callback.answer()

@dp.callback_query(F.data == "admin_gift")
async def admin_gift_start(callback: types.CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id): return
    await callback.message.answer("🎁 Введи <b>@ник</b> или ID пользователя:")
    await state.set_state(AdminForm.waiting_gift_username)
    await callback.answer()

@dp.message(AdminForm.waiting_gift_username)
async def admin_gift_username(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    raw = (message.text or "").strip()
    if not raw: await message.answer("Пусто."); return
    user = db_get_user(int(raw)) if raw.isdigit() else db_get_user_by_username(raw.lstrip('@'))
    if not user: await message.answer(f"❌ Не найден: {raw}"); return
    await state.update_data(gift_uid=user["user_id"], gift_username=raw)
    await message.answer(f"✅ {raw}\nНа сколько дней подписки?"); await state.set_state(AdminForm.waiting_gift_days)

@dp.message(AdminForm.waiting_gift_days)
async def admin_gift_days(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    try:
        days = int(message.text.strip())
        if not 1 <= days <= 3650: raise ValueError
    except: await message.answer("Число 1-3650."); return
    data = await state.get_data(); uid = data["gift_uid"]; user = db_get_user(uid)
    if not user: await message.answer("Нет юзера."); await state.clear(); return
    now = datetime.now(); base = parse_date(user["gifted_until"]) or now
    if base < now: base = now
    new_until = base + timedelta(days=days)
    db_update(uid, gifted_until=new_until.isoformat())
    await message.answer(f"🎁 Выдано до <b>{new_until.strftime('%d.%m.%Y')}</b>", reply_markup=make_admin_panel())
    await state.clear()
    try: await bot.send_message(uid, f"🎁 <b>Тебе подарок!</b>\nПодписка до <b>{new_until.strftime('%d.%m.%Y')}</b>.")
    except: pass

# ============ ЗАПУСК ============
async def set_bot_commands():
    await bot.set_my_commands([
        BotCommand(command="start", description="🚀 Начать"),
        BotCommand(command="menu", description="📋 Меню"),
        BotCommand(command="status", description="📊 Статус"),
        BotCommand(command="history", description="📜 История"),
        BotCommand(command="help", description="❓ Помощь")
    ])

async def set_menu_button():
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())

async def main():
    db_init()
    db_init_settings()
    print(f"Бот запущен. Админов: {len(ADMIN_IDS)}")
    print(f"[+] rembg: {'OK' if REMBG_AVAILABLE else 'FAIL'}")
    print(f"[+] OpenCV: {'OK' if CV2_AVAILABLE else 'FAIL'}")
    print(f"[+] База: {DB_PATH}")
    print(f"[+] Оплата: {'ON' if payments_enabled() else 'OFF (free)'}")
    print(f"[+] Мастерам InkFlow: {'FREE' if db_get_setting('stencil_masters_free', '1') == '1' else 'PAID'}")
    print(f"[+] Триал-лимит: {get_trial_limit()}")
    await set_bot_commands()
    await set_menu_button()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())