"""Translate Feishu media into the Agent's workspace attachments and back."""
from __future__ import annotations

import asyncio
import logging
import mimetypes
from io import BytesIO
from pathlib import Path

from PIL import Image

from ...core.outbound import extract_outbound_workspace_attachments, resolve_outbound_workspace_path
from ...schemas.attachment import (
    MAX_ATTACHMENT_BYTES,
    MAX_MESSAGE_ATTACHMENT_BYTES,
    dedupe_attachments,
    safe_attachment_filename,
    save_workspace_attachment_bytes,
)
from ...utils.image_utils import (
    WORKSPACE_ASSET_ROOT,
    compress_image_bytes_for_transport,
    detect_image_mime,
    image_extension_for_mime,
)

logger = logging.getLogger(__name__)
MEDIA_KINDS = {"image", "file", "audio", "video"}
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".tiff", ".tif", ".bmp", ".ico"}
_DEFAULT_NAMES = {"image": "image.jpg", "file": "attachment.bin", "audio": "audio.opus", "video": "video.mp4"}


def _save_inbound(data, workspace, message_id, resource, name):
    if resource.type == "image":
        mime = detect_image_mime(data)
        if mime is None:
            with Image.open(BytesIO(data)) as original:
                mime = Image.MIME.get(original.format)
            suffix = mimetypes.guess_extension(mime or "")
        else:
            suffix = f".{image_extension_for_mime(mime)}"
        if suffix:
            name = f"{Path(name).stem}{suffix}"
        image = compress_image_bytes_for_transport(data, file_name=name, mime_type=mime or "")
        data, name = image.data, image.file_name
    return save_workspace_attachment_bytes(
        data, workspace, directory=f"{WORKSPACE_ASSET_ROOT}/inbound/feishu",
        file_name=name, source_channel="feishu", source_message_id=message_id,
        source_resource_id=resource.file_key, source_resource_type=resource.type,
    )


async def download_attachments(channel, message, workspace, text):
    attachments, notes = [], []
    remaining = MAX_MESSAGE_ATTACHMENT_BYTES
    for resource in message.resources:
        if resource.type not in MEDIA_KINDS or not resource.file_key:
            continue
        if resource.type == "image":
            text = text.replace(f"![image]({resource.file_key})", "")
        fallback = _DEFAULT_NAMES[resource.type]
        original_name = Path(resource.file_name or fallback)
        name = safe_attachment_filename(original_name.name, fallback=fallback)
        if original_name.suffix and not Path(name).suffix:
            name = safe_attachment_filename(f"{Path(fallback).stem}{original_name.suffix}", fallback=fallback)
        try:
            if not workspace or remaining <= 0:
                raise ValueError("No space for Feishu attachments")
            # Feishu's message-resource API uses 'file' for audio and video too.
            data = await asyncio.wait_for(channel.download_resource(
                resource.file_key, resource_type="image" if resource.type == "image" else "file",
                message_id=message.message_id,
            ), timeout=30)
            if not data or len(data) > min(MAX_ATTACHMENT_BYTES, remaining):
                raise ValueError("Feishu attachment is empty or exceeds the size limit")
            remaining -= len(data)
            attachments.append(await asyncio.to_thread(_save_inbound, data, workspace, message.message_id, resource, name))
        except Exception as exc:
            logger.warning("Feishu %s download failed for message %s: %s", resource.type, message.message_id, exc)
            notes.append(f"[Could not download {name} from Feishu.]")
    return "\n\n".join(part for part in [text.strip(), *notes] if part), attachments


def outbound_attachments(event, workspace):
    """Resolve both structured attachments and workspace links, once per file."""
    if event.get("phase") == "preface":
        return event.get("content") or "", {}
    text, linked = extract_outbound_workspace_attachments(event.get("content") or "", workspace)
    explicit = event.get("attachments") or []
    files = {}
    for item in dedupe_attachments([*(explicit if isinstance(explicit, list) else []), *linked]):
        path = resolve_outbound_workspace_path(item.get("blob_url") or item.get("path", ""), workspace)
        if path is not None:
            files.setdefault(path, item)
    return text, files


def outbound_media(path, attachment):
    """Build the SDK's native media payload for a validated workspace file."""
    suffix = path.suffix.lower()
    kind = "file"
    if attachment.get("kind") == "image" and suffix in _IMAGE_EXTENSIONS:
        kind = "image"
    elif suffix == ".mp4":
        kind = "video"
    elif suffix == ".opus":
        kind = "audio"

    size = path.stat().st_size
    limit = (10 if kind == "image" else 30) * 1024 * 1024
    if not 0 < size <= limit:
        raise ValueError("Feishu attachment is empty or exceeds the upload limit")
    payload = {"source": str(path)}
    if kind == "file":
        payload["file_name"] = attachment.get("file_name") or path.name
    return {kind: payload}
