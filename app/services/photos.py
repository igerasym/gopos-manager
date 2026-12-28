"""Tech card photos, stored next to the DB (data/recipe_photos), one JPEG per card."""
import io
import re
import secrets

from PIL import Image, ImageOps, UnidentifiedImageError

from app import db as app_db

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # same as nginx client_max_body_size
MAX_PIXELS = 40_000_000
MAX_SIDE = 1600
NAME_RE = re.compile(r'^[0-9a-f]{32}\.jpg$')


def photo_dir():
    return app_db.DB_PATH.parent / 'recipe_photos'


def photo_path(filename: str):
    """Path of a stored photo, or None for anything that is not one of our own names."""
    if not NAME_RE.match(filename or ''):
        return None
    path = photo_dir() / filename
    return path if path.is_file() else None


def save_photo(data: bytes) -> str | None:
    """Re-encode an upload as a downscaled JPEG and return its new file name; None if it is not a
    JPEG/PNG/WebP we accept. Re-encoding drops EXIF (GPS) and anything hidden in the file."""
    if not data or len(data) > MAX_UPLOAD_BYTES:
        return None
    try:
        img = Image.open(io.BytesIO(data), formats=['JPEG', 'PNG', 'WEBP'])
        if img.width * img.height > MAX_PIXELS:
            return None
        img = ImageOps.exif_transpose(img).convert('RGB')  # keep the phone's orientation
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    photo_dir().mkdir(parents=True, exist_ok=True)
    name = secrets.token_hex(16) + '.jpg'
    img.save(photo_dir() / name, 'JPEG', quality=85)
    return name


def delete_photo(filename: str):
    path = photo_path(filename)
    if path:
        path.unlink()
