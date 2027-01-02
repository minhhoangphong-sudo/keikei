"""Turn Discord images, emojis, stickers and GIFs into pictures the AI can see."""
import asyncio, base64, io, re, os, math, mimetypes

from urllib.parse import urlparse

import aiohttp
import av
from PIL import Image, ImageOps, ImageFile

# Discord/CDN image responses can occasionally be slightly truncated.
# Pillow can still decode the recoverable pixels instead of discarding the image.
ImageFile.LOAD_TRUNCATED_IMAGES = True

EMOJI = re.compile(r"<(a?):(\w+):(\d+)>")
# Conservative defaults, overridable by environment for the host/provider.
MAX_BYTES = max(1, int(os.getenv("VISION_MAX_FILE_MB", "20"))) * 1024 * 1024
MAX_TOTAL_BYTES = max(1, int(os.getenv("VISION_MAX_TOTAL_MB", "48"))) * 1024 * 1024
MAX_PICTURES = max(1, int(os.getenv("VISION_MAX_IMAGES", "10")))
MAX_FRAMES = max(4, min(16, int(os.getenv("VISION_MAX_FRAMES", "12"))))
STATIC_MAX_SIDE = max(1024, min(4096, int(os.getenv("VISION_STATIC_MAX_SIDE", "3072"))))
MAX_ENCODED_IMAGE_BYTES = max(1, int(os.getenv("VISION_MAX_ENCODED_IMAGE_MB", "8"))) * 1024 * 1024
ANIMATED_FRAME_SIDE = max(384, min(768, int(os.getenv("VISION_ANIMATED_FRAME_SIDE", "512"))))
GIF_HOSTS = ("tenor.com", "giphy.com", "klipy.com")



def inspect_data_url(data_url):
    """Return privacy-safe metadata for a prepared image data URL."""
    try:
        header, encoded = data_url.split(",", 1)
        mime = header[5:].split(";", 1)[0]
        raw = base64.b64decode(encoded, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            image.verify()
        with Image.open(io.BytesIO(raw)) as image:
            return {
                "mime": mime,
                "bytes": len(raw),
                "dimensions": f"{image.width}x{image.height}",
                "format": image.format or "unknown",
            }
    except Exception as error:
        return {"mime": "unknown", "bytes": 0, "dimensions": "unknown",
                "decode_error": type(error).__name__}


def readable(text):
    """<:name:123> becomes :name:"""
    return EMOJI.sub(r":\2:", text)


def describe(m):
    """Message text plus short notes about its media, for chat history."""
    notes = [f"[sticker: {s.name}]" for s in m.stickers]
    notes += [f"[file: {a.filename}]" for a in m.attachments]
    return " ".join([readable(m.content), *notes]).strip()


def sources(m):
    """(label, url) pairs for everything visual in one message."""
    found = []
    for a in m.attachments:
        # Discord's content_type is optional; infer image MIME from the filename
        # when the gateway/CDN metadata is absent.
        content_type = (a.content_type or mimetypes.guess_type(a.filename)[0] or "").lower()
        print(f"vision attachment: filename={a.filename!r}, content_type={a.content_type!r}, inferred_type={content_type!r}, size={a.size}")
        if content_type.startswith("image/"):
            found.append((f"image {a.filename}", a.url or a.proxy_url))
    for s in m.stickers:
        found.append((f"sticker {s.name}", s.url))
    for animated, name, eid in EMOJI.findall(m.content):
        ext = "gif" if animated else "png"
        found.append((f"custom emoji :{name}:",
                      f"https://cdn.discordapp.com/emojis/{eid}.{ext}"))
    for e in m.embeds:  # GIF links and image links
        if e.type == "gifv":
            # Tenor and similar send the animation as a short video.
            url = e.video.proxy_url
            host = urlparse(e.video.url or "").hostname or ""
            if not url and any(host == h or host.endswith("." + h) for h in GIF_HOSTS):
                url = e.video.url
            url = url or e.thumbnail.proxy_url
            if url:
                found.append(("linked GIF", url))
        elif e.type == "image":
            url = e.thumbnail.proxy_url or e.image.proxy_url
            if url:
                found.append(("linked image", url))
    return found


def picks(total, count=None):
    """Evenly spaced frame numbers, scaling with animation length."""
    if total <= 0:
        return []
    count = count or min(MAX_FRAMES, max(4, math.ceil(total / 30)))
    count = min(total, MAX_FRAMES, max(1, count))
    return sorted({total * k // count for k in range(count)})


def video_frames(data):
    with av.open(io.BytesIO(data)) as video:  # first pass: count
        total = min(sum(1 for _ in video.decode(video=0)), 900)
    wanted, frames = set(picks(total)), []
    with av.open(io.BytesIO(data)) as video:
        for i, frame in enumerate(video.decode(video=0)):
            if i >= total:
                break
            if i in wanted:
                img = frame.to_image().convert("RGBA")
                img.thumbnail((ANIMATED_FRAME_SIDE, ANIMATED_FRAME_SIDE))
                frames.append(img)
    return frames


def lottie_frames(data):
    from rlottie_python import LottieAnimation
    anim = LottieAnimation.from_data(data.decode("utf-8"))
    total = anim.lottie_animation_get_totalframe()
    return [anim.render_pillow_frame(frame_num=i).convert("RGBA")
            for i in picks(total)]


def _encode_image(image, animated=False):
    """Encode an image within the gateway's request-size budget."""
    if not animated:
        image = image.convert("RGBA")
        image.thumbnail((STATIC_MAX_SIDE, STATIC_MAX_SIDE), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.save(out, "PNG", optimize=True)
        encoded = base64.b64encode(out.getvalue())
        if len(encoded) <= MAX_ENCODED_IMAGE_BYTES:
            return "data:image/png;base64," + encoded.decode()

        # PNG can expand dramatically for photographs. Use high-quality JPEG
        # only when needed to stay within the hosted gateway's payload budget.
        rgb = Image.new("RGB", image.size, "white")
        rgb.paste(image, mask=image.getchannel("A"))
        for side in (STATIC_MAX_SIDE, 2560, 2048, 1600, 1280):
            candidate = rgb.copy()
            candidate.thumbnail((side, side), Image.Resampling.LANCZOS)
            for quality in (94, 90, 86):
                out = io.BytesIO()
                candidate.save(out, "JPEG", quality=quality, optimize=True)
                encoded = base64.b64encode(out.getvalue())
                if len(encoded) <= MAX_ENCODED_IMAGE_BYTES:
                    print(f"vision image encoded as JPEG ({candidate.width}x{candidate.height}, q={quality}) to fit request budget")
                    return "data:image/jpeg;base64," + encoded.decode()
        raise ValueError("encoded image exceeds configured request-size budget")

    out = io.BytesIO()
    image.save(out, "JPEG", quality=90, optimize=True)
    encoded = base64.b64encode(out.getvalue())
    if len(encoded) > MAX_ENCODED_IMAGE_BYTES:
        raise ValueError("animated preview exceeds configured request-size budget")
    return "data:image/jpeg;base64," + encoded.decode()


def to_data_url(data):
    """Return (data_url, animated). Animations become a grid of frames."""
    if data.lstrip()[:1] == b"{":
        frames = lottie_frames(data)
    elif data[4:8] == b"ftyp" or data[:4] == b"\x1a\x45\xdf\xa3":  # MP4, WebM
        frames = video_frames(data)
    else:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
        if getattr(img, "n_frames", 1) == 1:
            return _encode_image(img), False
        frames = []
        for i in picks(getattr(img, "n_frames", 1)):
            img.seek(i)
            frames.append(img.convert("RGBA"))
    # Animated media uses a contact sheet; still images retain PNG unless
    # the encoded payload would exceed the configured gateway budget.
    for frame in frames:
        frame.thumbnail((ANIMATED_FRAME_SIDE, ANIMATED_FRAME_SIDE))
    cols = min(3, len(frames))
    rows = (len(frames) + cols - 1) // cols
    w, h = frames[0].size
    sheet = Image.new("RGB", (w * cols, h * rows), "white")
    for i, frame in enumerate(frames):
        sheet.paste(frame, (w * (i % cols), h * (i // cols)), frame)
    return _encode_image(sheet, animated=True), len(frames) > 1


async def collect(message, session):
    """Content parts for the message and the one it replies to."""
    messages = [message]
    ref = message.reference
    if ref and ref.message_id:
        try:
            old = ref.resolved or await message.channel.fetch_message(ref.message_id)
            if hasattr(old, "attachments"):
                messages.append(old)
        except Exception as e:
            print("could not fetch replied message:", repr(e))

    # Discord adds link previews (GIFs) a moment after the message arrives.
    if "http" in message.content and not message.embeds:
        await asyncio.sleep(2)
        try:
            messages[0] = await message.channel.fetch_message(message.id)
        except Exception as e:
            print("could not refetch message:", repr(e))

    parts, count, seen, total_bytes = [], 0, set(), 0
    skipped = []
    candidates = sum(len(sources(m)) for m in messages)
    attachment_count = sum(len(m.attachments) for m in messages)
    print(f"vision collection started: attachments={attachment_count}, visual_candidates={candidates}")
    for n, m in enumerate(messages):
        where = "this message" if n == 0 else "the message being replied to"
        for label, url in sources(m):
            if url in seen:
                continue
            seen.add(url)
            if count >= MAX_PICTURES or total_bytes >= MAX_TOTAL_BYTES:
                skipped.append(label)
                continue
            try:
                async def download_image(source_url):
                    async with session.get(source_url, timeout=aiohttp.ClientTimeout(total=30)) as response:
                        response.raise_for_status()
                        if response.content_length is not None and response.content_length > MAX_BYTES:
                            raise ValueError("per-image size limit")
                        payload = await response.content.read(MAX_BYTES + 1)
                        return payload, response.content_type, response.content_length

                attachment = next((a for a in m.attachments if label == f"image {a.filename}"), None)
                data = b""
                response_type = ""
                response_length = None

                # Prefer discord.py's attachment reader for actual Discord files.
                # It fetches through Discord's own HTTP client rather than a CDN
                # preview/proxy URL, which may return only a few kilobytes.
                if attachment:
                    try:
                        data = await attachment.read()
                        response_type = attachment.content_type or mimetypes.guess_type(attachment.filename)[0] or ""
                        response_length = attachment.size
                        print(f"vision attachment.read: label={label!r}, bytes={len(data)}, expected={attachment.size}")
                    except Exception as e:
                        print(f"vision attachment.read failed for {label}:", repr(e))

                # If the native attachment read fails or is incomplete, try both
                # CDN URLs and keep the largest successful response.
                if not data or (attachment and attachment.size > 0 and len(data) < attachment.size * 0.8):
                    urls = []
                    for candidate in (url, attachment.proxy_url if attachment else None,
                                      attachment.url if attachment else None):
                        if candidate and candidate not in urls:
                            urls.append(candidate)
                    best = (data, response_type, response_length)
                    for candidate in urls:
                        try:
                            candidate_data, candidate_type, candidate_length = await download_image(candidate)
                            if len(candidate_data) > len(best[0]):
                                best = (candidate_data, candidate_type, candidate_length)
                        except Exception as e:
                            print(f"vision URL download failed for {label}:", repr(e))
                    data, response_type, response_length = best
                    if attachment and attachment.size > 0:
                        print(f"vision attachment size check: expected={attachment.size}, downloaded={len(data)}")
                print(f"vision download: label={label!r}, bytes={len(data)}, response_type={response_type!r}, content_length={response_length}")
                if not data or len(data) > MAX_BYTES:
                    skipped.append(f"{label} (per-image size limit)")
                    continue
                if total_bytes + len(data) > MAX_TOTAL_BYTES:
                    skipped.append(f"{label} (total-size budget)")
                    continue
                data_url, animated = await asyncio.to_thread(to_data_url, data)
                total_bytes += len(data)
                encoded_bytes = max(0, (len(data_url) - data_url.find(",") - 1) * 3 // 4)
                print(f"vision image ready: label={label!r}, source_bytes={len(data)}, encoded_bytes={encoded_bytes}, format={data_url[5:data_url.find(';')]}, animated={animated}")
            except Exception as e:
                print(f"could not read {label}:", repr(e))
                continue
            note = (
                ", animated media shown as sampled frames in chronological order, "
                "left to right then top to bottom; some in-between motion is omitted"
            ) if animated else ""
            parts.append({"type": "text", "text": f"[{label} from {where}{note}]"})
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
            count += 1
    if skipped:
        print("vision items skipped:", ", ".join(skipped[:8]))
        parts.append({"type": "text", "text": "[Additional visual items skipped by the configurable image-count or total-size safety budget: " + ", ".join(skipped[:8]) + "]"})
    print(f"vision collection finished: images_attached={count}, raw_bytes={total_bytes}, content_parts={len(parts)}")
    return parts

async def emoji_catalog(guild, session, preview_ids=(), limit=3):
    """Describe usable server emojis and attach visual previews for the model."""
    if guild is None:
        return "", []

    emojis = []
    for emoji in guild.emojis:
        try:
            usable = emoji.is_usable()
        except AttributeError:
            usable = emoji.available
        if usable:
            emojis.append(emoji)

    if not emojis:
        return "\n\nNo usable custom server emojis are available.", []

    lines = ["Usable custom emojis in this server (use the exact markup shown):"]
    for emoji in emojis[:80]:
        token = str(emoji)
        kind = "animated" if emoji.animated else "static"
        lines.append(f"- {emoji.name}: {token} ({kind}, ID {emoji.id})")
    if len(emojis) > 80:
        lines.append(f"- Plus {len(emojis) - 80} more; only the first 80 are listed.")

    # Preview only emojis actually used in this message; the text catalogue remains available.
    wanted = set(str(eid) for eid in preview_ids)
    parts = []
    selected = [emoji for emoji in emojis if str(emoji.id) in wanted][:limit]
    for emoji in selected:
        try:
            async with session.get(
                    str(emoji.url), timeout=aiohttp.ClientTimeout(total=15)) as r:
                r.raise_for_status()
                data = await r.content.read(MAX_BYTES + 1)
            if not data or len(data) > MAX_BYTES:
                continue
            data_url, animated = await asyncio.to_thread(to_data_url, data)
            animation_note = (
                " Animated preview is a contact sheet of sampled frames."
                if animated else "")
            parts.append({
                "type": "text",
                "text": (f"[Visual preview for {emoji.name}: {str(emoji)}."
                         f"{animation_note}]")
            })
            parts.append({
                "type": "image_url",
                "image_url": {"url": data_url}
            })
        except Exception as e:
            print(f"could not preview custom emoji {emoji.name}:", repr(e))

    return "\n".join(lines), parts

