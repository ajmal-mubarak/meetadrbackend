"""
Supabase Storage Integration Service.
Handles uploading, listing, and managing photos in Supabase Object Storage.
"""
import os
import io
import re
import sys
import json
import uuid
import base64
import urllib.request
import urllib.error
import mimetypes
from django.conf import settings

try:
    from PIL import Image, ImageOps
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def convert_to_webp(raw_bytes: bytes, max_dim: int = 1200, quality: int = 85) -> tuple:
    """
    Convert raster image bytes (PNG, JPG, BMP, WebP, etc.) into an optimized WebP byte stream.
    Preserves alpha transparency for transparent PNG logos and respects EXIF orientation.
    Leaves SVG content untouched.
    """
    stripped = raw_bytes.lstrip()[:64].lower()
    if stripped.startswith(b'<svg') or (stripped.startswith(b'<?xml') and b'<svg' in raw_bytes[:512].lower()):
        return raw_bytes, 'image/svg+xml'

    if not HAS_PIL:
        return raw_bytes, ''

    try:
        img = Image.open(io.BytesIO(raw_bytes))
        img = ImageOps.exif_transpose(img)

        has_alpha = img.mode in ('RGBA', 'LA') or (img.mode == 'P' and 'transparency' in img.info)
        if has_alpha:
            img = img.convert('RGBA')
        elif img.mode != 'RGB':
            img = img.convert('RGB')

        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        out_buf = io.BytesIO()
        img.save(out_buf, format='WEBP', quality=quality, method=4)
        webp_bytes = out_buf.getvalue()
        return webp_bytes, 'image/webp'
    except Exception:
        return raw_bytes, ''


def upload_base64_image_to_storage(
    value: str,
    name_hint: str = 'image',
    category: str = 'hospitals',
    max_dim: int = 1200,
    quality: int = 85,
) -> str:
    """
    If `value` is a data:image/...;base64,... string, convert it to optimized WebP
    and upload it to Supabase Storage, returning the public CDN URL.
    Falls back safely to compressed data URL or original value if offline/unconfigured.
    """
    if not value or not isinstance(value, str):
        return value

    trimmed = value.strip()
    if not trimmed.startswith('data:image/'):
        return value

    m = re.match(r'^data:(image/[a-zA-Z0-9.+\-]+);base64,(.+)$', trimmed, flags=re.DOTALL)
    if not m:
        return value

    mime_type, b64_payload = m.group(1).lower(), m.group(2)
    try:
        raw_bytes = base64.b64decode(b64_payload)
    except Exception:
        return value

    if mime_type == 'image/svg+xml':
        out_bytes = raw_bytes
        out_mime = 'image/svg+xml'
        ext = 'svg'
    else:
        webp_bytes, webp_mime = convert_to_webp(raw_bytes, max_dim=max_dim, quality=quality)
        if webp_mime == 'image/webp':
            out_bytes = webp_bytes
            out_mime = 'image/webp'
            ext = 'webp'
        else:
            out_bytes = raw_bytes
            out_mime = mime_type
            ext = mime_type.split('/')[-1].split('+')[0] or 'jpg'

    # In offline unit tests or when storage key is absent, keep compressed data URL without failing
    _, secret_key, _ = get_storage_config()
    if 'test' in sys.argv or not secret_key:
        if out_mime == 'image/webp' and len(out_bytes) < len(raw_bytes):
            return f"data:image/webp;base64,{base64.b64encode(out_bytes).decode('ascii')}"
        return value

    slug = re.sub(r'[^a-zA-Z0-9_\-]', '_', (name_hint or 'image')).strip('_')[:48] or 'image'
    unique_name = f"{slug}_{uuid.uuid4().hex[:8]}.{ext}"
    try:
        res = upload_photo(
            file_bytes=out_bytes,
            filename=unique_name,
            category=category,
            content_type=out_mime,
        )
        return res.get('url') or value
    except Exception:
        if out_mime == 'image/webp' and len(out_bytes) < len(raw_bytes):
            return f"data:image/webp;base64,{base64.b64encode(out_bytes).decode('ascii')}"
        return value

def get_storage_config():
    """Retrieve Supabase Storage configuration from environment or settings."""
    url = os.getenv('SUPABASE_STORAGE_URL') or getattr(settings, 'SUPABASE_STORAGE_URL', 'https://kpdichfdhrkcdivqebow.supabase.co')
    key = os.getenv('SUPABASE_STORAGE_KEY') or getattr(settings, 'SUPABASE_STORAGE_KEY', '')
    bucket = os.getenv('SUPABASE_STORAGE_BUCKET') or getattr(settings, 'SUPABASE_STORAGE_BUCKET', 'photos')
    return url.rstrip('/'), key, bucket

def sanitize_filename(filename: str) -> str:
    """Sanitize filename to be URL-safe while preserving extension."""
    parts = filename.rsplit('.', 1)
    base = parts[0]
    ext = ('.' + parts[1].lower()) if len(parts) > 1 else ''
    
    # Replace spaces and non-alphanumeric (except dashes and underscores)
    base_clean = re.sub(r'[^a-zA-Z0-9_\-]', '_', base)
    base_clean = re.sub(r'_+', '_', base_clean).strip('_')
    if not base_clean:
        base_clean = 'photo'
    return f"{base_clean}{ext}"

def upload_photo(file_bytes: bytes, filename: str, category: str = 'doctors', content_type: str = None) -> dict:
    """
    Upload a photo file to Supabase Storage in the specified category folder.
    category: 'doctors' | 'hospitals' | 'logos'
    """
    project_url, secret_key, bucket = get_storage_config()
    if not secret_key:
        raise ValueError("Supabase storage key is not configured in backend environment.")

    clean_category = category.strip().lower()
    if clean_category not in ['doctors', 'hospitals', 'logos']:
        clean_category = 'doctors'

    clean_filename = sanitize_filename(filename)
    path = f"{clean_category}/{clean_filename}"

    if not content_type:
        content_type, _ = mimetypes.guess_type(clean_filename)
    if not content_type or not content_type.startswith('image/'):
        content_type = 'image/jpeg'

    upload_url = f"{project_url}/storage/v1/object/{bucket}/{path}"

    req = urllib.request.Request(
        upload_url,
        data=file_bytes,
        headers={
            'Authorization': f'Bearer {secret_key}',
            'apikey': secret_key,
            'x-upsert': 'true',
            'Content-Type': content_type
        },
        method='POST'
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp_data = resp.read().decode('utf-8')
    except urllib.error.HTTPError as e:
        err_msg = e.read().decode('utf-8')
        raise RuntimeError(f"Supabase storage upload failed ({e.code}): {err_msg}")
    except Exception as e:
        raise RuntimeError(f"Storage connection error: {str(e)}")

    public_url = f"{project_url}/storage/v1/object/public/{bucket}/{path}"

    return {
        'name': clean_filename,
        'path': path,
        'category': clean_category,
        'url': public_url,
        'size': len(file_bytes),
        'content_type': content_type
    }

def list_photos(category: str = 'doctors', limit: int = 100, offset: int = 0) -> list:
    """
    List photos in Supabase Storage for the specified category folder.
    """
    project_url, secret_key, bucket = get_storage_config()
    if not secret_key:
        return []

    clean_category = category.strip().lower()
    if clean_category not in ['doctors', 'hospitals', 'logos']:
        clean_category = 'doctors'

    list_url = f"{project_url}/storage/v1/object/list/{bucket}"
    payload = {
        'prefix': f"{clean_category}",
        'limit': limit,
        'offset': offset,
        'sortBy': {'column': 'created_at', 'order': 'desc'}
    }

    req = urllib.request.Request(
        list_url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {secret_key}',
            'apikey': secret_key,
            'Content-Type': 'application/json'
        },
        method='POST'
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode('utf-8'))
    except Exception as e:
        return []

    results = []
    for item in data:
        # Ignore folder placeholders
        name = item.get('name')
        if not name or name.endswith('/'):
            continue

        path = f"{clean_category}/{name}"
        public_url = f"{project_url}/storage/v1/object/public/{bucket}/{path}"
        meta = item.get('metadata') or {}
        
        results.append({
            'name': name,
            'path': path,
            'category': clean_category,
            'url': public_url,
            'size': meta.get('size', 0),
            'content_type': meta.get('mimetype', 'image/jpeg'),
            'created_at': item.get('created_at'),
            'updated_at': item.get('updated_at')
        })

    return results


def list_all_photos(category: str = 'doctors', page_size: int = 1000, max_pages: int = 20) -> list:
    """
    Fetch all photos in Supabase Storage for a category across paginated batches.
    """
    all_items = []
    offset = 0
    for _ in range(max_pages):
        batch = list_photos(category=category, limit=page_size, offset=offset)
        if not batch:
            break
        all_items.extend(batch)
        if len(batch) < page_size:
            break
        offset += len(batch)
    return all_items


def delete_photos(paths: list) -> bool:
    """
    Delete one or multiple photos by path (e.g. ['doctors/dr_ahmed.jpg', ...]).
    Supabase Storage API: DELETE /storage/v1/object/{bucket} with body {"prefixes": [...]}
    """
    project_url, secret_key, bucket = get_storage_config()
    if not secret_key or not paths:
        return False

    del_url = f"{project_url}/storage/v1/object/{bucket}"
    payload = {'prefixes': [p for p in paths if isinstance(p, str) and p.strip()]}
    if not payload['prefixes']:
        return False

    req = urllib.request.Request(
        del_url,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {secret_key}',
            'apikey': secret_key,
            'Content-Type': 'application/json'
        },
        method='DELETE'
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status == 200
    except Exception:
        return False

def delete_photo(path: str) -> bool:
    """
    Delete a single photo by path (e.g. 'doctors/dr_ahmed.jpg').
    """
    return delete_photos([path])


