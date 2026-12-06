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

# Concrete, subtle motion per category — rotated by post_id hash so the same
# post always gets the same style, but different posts vary naturally.
_MOTION_PROMPTS = {
    'love': [
        'Realistic, subtle natural motion. The people stay in place: gentle breathing, a soft blink, '
        'a small warm smile, slight head movement, hair moving lightly. Very slow, smooth camera push-in.',
        'Realistic, intimate moment. A soft glance, a slow natural smile, relaxed shoulders. '
        'Slow, steady camera drift to the side.',
    ],
    'friends': [
        'Realistic, candid moment. The people stay in place: natural laughter, small hand gestures, '
        'a glance between friends, relaxed posture. Slow, steady camera push-in.',
        'Realistic, relaxed social scene. Subtle natural movement, a smile, a nod, a sip of a drink, '
        'background softly alive. Slow, smooth camera drift.',
    ],
    'travel': [
        'Realistic travel moment. The person takes in the view: slow natural head turn, gentle breathing, '
        'hair and clothes moving lightly in the wind, clouds drifting. Slow, smooth camera push-in.',
        'Realistic scenic moment. Natural wind in trees or water, the person '
        'moves only slightly. Slow, steady camera pan.',
    ],
    'sports': [
        'Realistic sports moment. Controlled natural movement: steady breathing, a focused look, '
        'a small preparatory motion. Slow, steady camera push-in.',
        'Realistic active scene. Smooth, natural, believable body movement at a calm pace, '
        'focused expression. Slow, smooth camera drift.',
    ],
    'parents': [
        'Realistic family moment. Gentle natural movement: a soft smile, a tender glance, '
        'slight head movement, calm breathing. Very slow, smooth camera push-in.',
        'Realistic, cozy home scene. Quiet natural gestures, relaxed posture. '
        'Slow, steady camera drift.',
    ],
}
_DEFAULT_PROMPTS = [
    'Realistic, subtle natural motion: gentle breathing, a soft blink, slight head movement. '
    'Very slow, smooth camera push-in.',
]

# Appended to every prompt: H3 tends to warp people when motion gets too large,
# and (especially with prompt expansion) invents cinematic light such as sun rays
# appearing indoors. Lighting must stay exactly as in the photo.
_STABILITY_HINT = (
    " Keep faces, hands and bodies stable and anatomically correct, no morphing,"
    " no sudden movements, background stays still."
    " Lighting stays exactly as in the original photo and constant throughout:"
    " no new light sources, no sun rays, no light beams, no lens flares, no glow,"
    " no flicker, no brightness or colour changes. No special effects or visual effects:"
    " no particles, no sparkles, no animated bokeh, no glitter, no dreamy filters."
    " Photorealistic, like real unedited phone footage."
)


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

    prompt = _pick_motion_prompt(category, post_id) + _STABILITY_HINT + _AUDIO_HINT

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
            # Expansion rewrites our prompt into "cinematic" shots and adds effects
            # (e.g. flickering warm light, sun rays indoors). Our prompts are concrete
            # enough on their own, so keep them verbatim for realism.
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
