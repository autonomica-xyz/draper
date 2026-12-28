"""Resolve publishable media attachments from review records.

Hard requirement: LinkedIn teach carousels MUST publish to Typefully as a single PDF document post, never as
N loose PNG photo-album images. Single PNG is only for one-punch LinkedIn
posts (recommended: 1080x1350, 5-12 slides).

This module understands both record ``media`` shapes (the legacy list of
carousel entries written by IdeaLab and the dict shape written by
``ReviewAction.ATTACH_MEDIA``) and archives Gamma PDF exports on disk under
``data/media/carousels/{generation_id}/{generation_id}.pdf``.
"""

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

# Matches docs/data-and-media-storage.md: media blobs stay on disk.
MEDIA_SUBDIR = "media"
MAX_PDF_BYTES = 25 * 1024 * 1024  # mirrors MAX_EXPORT_BYTES in gamma_api


def iter_media_entries(media: Any) -> List[Dict]:
    """Normalize record["media"] (list, dict, or None) into a flat entry list.

    Dict shape: each value is either a list of entries (e.g.
    ``{"carousels": [...]}``) or a single named entry (e.g.
    ``{"visual_prop": {...}}``) which gets its slot name as ``type``.
    """
    if isinstance(media, list):
        return [entry for entry in media if isinstance(entry, dict)]
    if isinstance(media, dict):
        entries: List[Dict] = []
        for slot, value in media.items():
            if isinstance(value, list):
                entries.extend(entry for entry in value if isinstance(entry, dict))
            elif isinstance(value, dict):
                entry = dict(value)
                entry.setdefault("type", slot)
                entries.append(entry)
        return entries
    return []


def carousel_entries(media: Any) -> List[Dict]:
    """Return carousel media entries (``type == "carousel"``), newest first."""
    entries = [
        entry for entry in iter_media_entries(media) if str(entry.get("type", "")) == "carousel"
    ]
    return sorted(
        entries,
        key=lambda entry: str(entry.get("created_at") or ""),
        reverse=True,
    )


def carousel_pdf_path(generation_id: str, data_dir) -> Path:
    """Canonical archived location for a Gamma PDF export."""
    return Path(data_dir) / MEDIA_SUBDIR / "carousels" / str(generation_id) / f"{generation_id}.pdf"


def existing_pdf_path(entry: Dict, data_dir) -> Optional[str]:
    """Return a local PDF for a carousel entry without downloading, if any.

    Prefers the entry's explicit ``pdf_path`` (set at generation time), then
    the canonical archived export location.
    """
    candidates: List[Path] = []
    pdf_path = entry.get("pdf_path")
    if pdf_path:
        candidates.append(Path(str(pdf_path)))
    generation_id = str(entry.get("generation_id") or "")
    if generation_id:
        candidates.append(carousel_pdf_path(generation_id, data_dir))
    for candidate in candidates:
        if candidate.suffix.lower() == ".pdf" and candidate.is_file() and candidate.stat().st_size:
            return str(candidate)
    return None


def download_carousel_pdf(
    export_url: str,
    generation_id: str,
    data_dir,
    timeout: float = 60.0,
) -> Optional[str]:
    """Download a Gamma PDF export to data/media/carousels/{id}/{id}.pdf.

    Returns the local path, or None when the response is not a PDF (callers
    fall back to the PNG-zip path in that case) or the download fails.
    """
    if not export_url or not generation_id:
        return None
    out_path = carousel_pdf_path(str(generation_id), data_dir)
    if out_path.is_file() and out_path.stat().st_size:
        return str(out_path)
    try:
        response = httpx.get(export_url, timeout=timeout, follow_redirects=True)
        response.raise_for_status()
        content = response.content
    except Exception as e:
        print(f"Gamma PDF download failed for {export_url}: {e}")
        return None
    if not content.startswith(b"%PDF"):
        print("Gamma export is not a PDF; falling back to PNG export path")
        return None
    if len(content) > MAX_PDF_BYTES:
        print("Gamma PDF export is too large")
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(content)
    return str(out_path)


async def download_carousel_pdf_async(
    export_url: str,
    generation_id: str,
    data_dir,
) -> Optional[str]:
    """Async wrapper around download_carousel_pdf for async callers (IdeaLab)."""
    return await asyncio.to_thread(download_carousel_pdf, export_url, generation_id, data_dir)


def resolve_linkedin_carousel_pdf(
    record: Dict,
    data_dir,
    download: bool = True,
) -> Optional[str]:
    """Resolve ONE local PDF for a LinkedIn carousel record.

    Preference order: any existing ``pdf_path`` on the record's carousel
    media, then the canonical archived export, then (only with
    ``download=True``) downloading ``export_url``. Returns None when no PDF
    can be provided -- LinkedIn carousels must never fall back to attaching
    N loose PNGs.
    """
    entries = carousel_entries(record.get("media"))
    for entry in entries:
        local = existing_pdf_path(entry, data_dir)
        if local:
            return local
    if not download:
        return None
    for entry in entries:
        local = download_carousel_pdf(
            str(entry.get("export_url") or ""),
            str(entry.get("generation_id") or ""),
            data_dir,
        )
        if local:
            return local
    return None


def visual_prop_entries(media: Any) -> List[Dict]:
    """Return visual_prop / single-image media entries, newest first."""
    wanted = {"visual_prop", "image", "png", "x_punch", "twitter_image"}
    entries: List[Dict] = []
    for entry in iter_media_entries(media):
        typ = str(entry.get("type", "")).lower()
        if typ == "carousel":
            continue
        platform = str(entry.get("platform", "")).lower()
        if typ in wanted or platform in {"twitter", "x"}:
            entries.append(entry)
            continue
        if entry.get("image_path") or str(entry.get("path", "")).lower().endswith(
            (".png", ".jpg", ".jpeg", ".webp", ".gif")
        ):
            entries.append(entry)
    return sorted(
        entries,
        key=lambda entry: str(entry.get("created_at") or ""),
        reverse=True,
    )


def resolve_twitter_image(record: Dict, data_dir) -> Optional[str]:
    """Resolve ONE local image for Twitter/X publish (punch visuals).

    Preference: ``visual_prop`` / image entries with a local ``image_path``,
    then first carousel PNG on disk (never a PDF — X wants an image).
    Returns None when nothing attachable exists (caller publishes text-only
    and should log the missing visual).
    """
    data_root = Path(data_dir)
    for entry in visual_prop_entries(record.get("media")):
        for key in ("image_path", "path", "local_path", "file_path"):
            raw = entry.get(key)
            if not raw:
                continue
            candidate = Path(str(raw))
            if not candidate.is_absolute():
                candidate = data_root / candidate
            if candidate.is_file() and candidate.suffix.lower() in {
                ".png", ".jpg", ".jpeg", ".webp", ".gif"
            }:
                return str(candidate)
    # Fall back: first PNG under a carousel generation folder (X punch from Gamma)
    for entry in carousel_entries(record.get("media")):
        generation_id = str(entry.get("generation_id") or "")
        if not generation_id:
            continue
        folder = data_root / MEDIA_SUBDIR / "carousels" / generation_id
        if not folder.is_dir():
            continue
        pngs = sorted(folder.glob("*.png"))
        if pngs:
            return str(pngs[0])
        for key in ("image_path", "path", "png_path"):
            raw = entry.get(key)
            if raw and Path(str(raw)).is_file():
                return str(raw)
    return None
