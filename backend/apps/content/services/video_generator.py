import logging
import time
import requests
from pathlib import Path

from django.conf import settings

from apps.content.services.branding import apply_video_branding

logger = logging.getLogger(__name__)

# MiniMax H3 Max (Hailuo-03). No aspect_ratio param: output follows the input
# image, so the 9:16 raw image yields a 9:16 reel. Always generates audio.
# Billed per second: 5s @ 768P = $0.40 at fal's standard rate (Dec 2026).
_FAL_ENDPOINT = "https://queue.fal.run/minimax/h3-max/image-to-video"
_RESOLUTION = "768P"
_DURATION_S = 5
_POLL_INTERVAL_S = 5
_POLL_ATTEMPTS = 120  # 10 minutes

# H3 generates audio jointly with the video, so let it match the scene (ambience,
# fitting soft music). Speech is excluded: it comes out as invented words or the
# wrong language for a Flemish audience.
_AUDIO_HINT = (
    " Audio: sound that naturally matches the scene and mood, soft fitting background"
    " music allowed, no speech, no voices, no singing."
)

# Multiple motion styles per category — rotated by post_id hash so the same
# post always gets the same style, but different posts vary naturally.
_MOTION_PROMPTS = {
    'love': [
        'Gentle bokeh drift, soft warm light slowly brightening, romantic depth-of-field pulse, stillness with heartbeat energy.',
        'Slow cinematic push-in, golden hour glow intensifying, subtle lens flare drift across the frame.',
        'Soft parallax between subject and background, warm candlelight flicker, intimate and unhurried.',
    ],
    'friends': [
        'Light ambient movement in the background, natural laugh-energy ripple, warm social atmosphere.',
        'Gentle handheld sway, café background buzz, spontaneous candid energy, bright mid-afternoon light.',
        'Subtle zoom-out revealing more of the scene, background crowd softly animating, upbeat warmth.',
    ],
    'travel': [
        'Slow cinematic pan revealing the landscape, golden light shifting across the scene, sense of arrival.',
        'Gentle camera drift forward as if walking into the scene, atmospheric haze, wanderlust energy.',
        'Parallax depth pull between foreground and horizon, natural wind movement, epic stillness.',
    ],
    'sports': [
        'Subtle dynamic energy pulse, motion blur ripple on background, athletic readiness, focused tension.',
        'Slow zoom in on the subject, environment softly energising around them, momentum building.',
        'Gentle camera tilt with depth shimmer, crisp morning light, outdoor freshness, movement potential.',
    ],
    'parents': [
        'Soft afternoon light slowly shifting, cozy domestic warmth, quiet tenderness, unhurried pace.',
        'Gentle parallax between subject and family-life background details, safe and warm atmosphere.',
        'Slow subtle push-in, window light brightening, peaceful kitchen or living room energy.',
    ],
}
_DEFAULT_PROMPTS = [
    'Gentle camera movement, soft ambient animation, cinematic warmth.',
    'Slow atmospheric drift, natural light shift, serene and engaging.',
]


def _pick_motion_prompt(category: str, post_id: str) -> str:
    """Deterministically pick a motion prompt variant based on post_id."""
    options = _MOTION_PROMPTS.get(category, _DEFAULT_PROMPTS)
    index = int(post_id.replace('-', '')[:8], 16) % len(options)
    return options[index]


def _fal_headers():
    return {
        "Authorization": f"Key {settings.FAL_KEY}",
        "Content-Type": "application/json",
    }


def generate_video(post_id: str, image_path_relative: str, category: str, week_number: int, year: int) -> str:
    """
    Generate a 5-second video from the post image using MiniMax H3 Max via fal.ai REST API.
    Uses the queue endpoint with polling — no fal_client SDK (avoids auto-upload 403).
    Uses the raw (unbranded) image as input when available, then applies banner via ffmpeg.
    Returns relative path within MEDIA_ROOT, e.g. 'posts/2026/15/uuid.mp4'.
    """
    abs_image_path = Path(settings.MEDIA_ROOT) / image_path_relative
    if not abs_image_path.exists():
        raise FileNotFoundError(f"Image not found: {abs_image_path}")

    # Use raw (unbranded) 9:16 image — better animation without static banner, and
    # H3 takes its aspect ratio from the input image
    raw_path = abs_image_path.parent / f"{abs_image_path.stem}_raw.png"
    if raw_path.exists():
        raw_relative = str(raw_path.relative_to(Path(settings.MEDIA_ROOT))).replace('\\', '/')
        image_url = f"{settings.BASE_URL}{settings.MEDIA_URL}{raw_relative}"
        logger.info("Using raw image for video generation: %s", raw_path.name)
    else:
        image_url = f"{settings.BASE_URL}{settings.MEDIA_URL}{image_path_relative}"
        logger.info("Raw image not found, using branded image for video generation")

    prompt = _pick_motion_prompt(category, post_id) + _AUDIO_HINT

    logger.info("Submitting video job for post %s (image=%s)", post_id, image_url)

    # Step 1: Submit to queue
    resp = requests.post(
        _FAL_ENDPOINT,
        headers=_fal_headers(),
        json={
            "prompt": prompt,
            "image_url": image_url,
            "duration": _DURATION_S,
            "resolution": _RESOLUTION,
            # Our motion prompts are hand-tuned per category; don't let fal rewrite them
            "prompt_expansion_mode": "disabled",
        },
        timeout=30,
    )
    if not resp.ok:
        # Surface fal's reason (e.g. exhausted balance) instead of a bare HTTP status
        raise RuntimeError(f"fal.ai submit failed ({resp.status_code}): {resp.text[:300]}")
    job = resp.json()
    request_id = job["request_id"]
    status_url = job["status_url"]
    response_url = job["response_url"]
    logger.info("Video job queued: request_id=%s", request_id)

    # Step 2: Poll until complete. Giving up early still costs the full job,
    # so allow generous time.
    for attempt in range(_POLL_ATTEMPTS):
        time.sleep(_POLL_INTERVAL_S)
        status_resp = requests.get(status_url, headers=_fal_headers(), timeout=15)
        status_resp.raise_for_status()
        status = status_resp.json().get("status")
        logger.info("Video job %s status: %s (attempt %d)", request_id, status, attempt + 1)
        if status == "COMPLETED":
            break
        if status in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"fal.ai video job {request_id} ended with status: {status}")
    else:
        raise TimeoutError(f"fal.ai video job {request_id} did not complete within 10 minutes")

    # Step 3: Fetch result
    result_resp = requests.get(response_url, headers=_fal_headers(), timeout=15)
    result_resp.raise_for_status()
    result = result_resp.json()
    video_download_url = result["video"]["url"]

    # Step 4: Download and save
    relative_dir = f"posts/{year}/{week_number}"
    abs_dir = Path(settings.MEDIA_ROOT) / relative_dir
    abs_dir.mkdir(parents=True, exist_ok=True)

    relative_path = f"{relative_dir}/{post_id}.mp4"
    abs_path = Path(settings.MEDIA_ROOT) / relative_path

    logger.info("Downloading video for post %s from %s", post_id, video_download_url)
    dl = requests.get(video_download_url, timeout=120)
    dl.raise_for_status()
    with open(abs_path, 'wb') as f:
        f.write(dl.content)

    logger.info("Video saved: %s", abs_path)

    # Step 5: Apply branding overlay via ffmpeg
    apply_video_branding(abs_path, category)

    return relative_path
