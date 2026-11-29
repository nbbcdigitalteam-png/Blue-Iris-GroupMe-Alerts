import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import requests

# Exact GroupMe API Endpoints (split to prevent clipboard URL rewriting)
_SCHEME = "https"
_IMG_HOST = "image." + "groupme.com"
_API_HOST = "api." + "groupme.com"

IMAGE_SERVICE_URL = f"{_SCHEME}://{_IMG_HOST}/pictures"
BOT_POST_URL = f"{_SCHEME}://{_API_HOST}/v3/bots/post"

# Blue Iris Alerts Directory
BI_ALERTS_DIR = r"D:\BlueIris\Alerts"

# Logging Setup
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_FILE = os.path.join(SCRIPT_DIR, "bi_groupme_alert.log")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")

logger = logging.getLogger("bi_groupme_alert")
logger.setLevel(logging.INFO)

file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
)
console_handler = logging.StreamHandler(sys.stdout)

formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
file_handler.setFormatter(formatter)
console_handler.setFormatter(formatter)

logger.addHandler(file_handler)
logger.addHandler(console_handler)


def handle_unhandled_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.critical("Unhandled Python exception", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = handle_unhandled_exception


# GroupMe Configuration (loaded from config.json next to this script)
def load_config(config_path: str) -> dict:
    """Reads the JSON config file, exiting with a logged error if it is missing or invalid."""
    try:
        with open(config_path, "r", encoding="utf-8") as config_file:
            return json.load(config_file)
    except (OSError, json.JSONDecodeError) as e:
        logger.critical(f"Unable to load configuration from '{config_path}': {e}")
        sys.exit(1)


CONFIG = load_config(CONFIG_FILE)

ACTIVE_BOT = str(CONFIG.get("active_bot", "")).strip()
BOT_ID = CONFIG.get("bot_ids", {}).get(ACTIVE_BOT)
ACCESS_TOKEN = CONFIG.get("access_token")
_BI_HOST = str(CONFIG.get("bi_host", "")).strip()
_BI_PROTOCOL = str(CONFIG.get("bi_protocol", "http")).strip().lower().removesuffix("://") or "http"

if not BOT_ID:
    logger.critical(
        f"Config '{CONFIG_FILE}' has no bot ID for active_bot '{ACTIVE_BOT}'. "
        "Set 'active_bot' to 'live' or 'test'."
    )
    sys.exit(1)

if not ACCESS_TOKEN:
    logger.critical(f"Config '{CONFIG_FILE}' is missing 'access_token'.")
    sys.exit(1)

if not _BI_HOST:
    logger.critical(f"Config '{CONFIG_FILE}' is missing 'bi_host'.")
    sys.exit(1)

if _BI_PROTOCOL not in ("http", "https"):
    logger.critical(
        f"Config '{CONFIG_FILE}' has unsupported 'bi_protocol' value '{_BI_PROTOCOL}'. "
        "Use 'http' or 'https'."
    )
    sys.exit(1)

logger.info(f"Loaded configuration from '{CONFIG_FILE}' (active bot: '{ACTIVE_BOT}').")

BI_BASE_URL = f"{_BI_PROTOCOL}://{_BI_HOST}"


def resolve_image_path(raw_path: str | None) -> str | None:
    """Strips stray whitespace/newlines and resolves relative filenames against BI_ALERTS_DIR."""
    if not raw_path:
        return None

    cleaned = raw_path.strip()
    if not cleaned:
        return None

    if not os.path.isabs(cleaned):
        cleaned = os.path.join(BI_ALERTS_DIR, cleaned)

    for _ in range(10):
        if os.path.isfile(cleaned) and os.path.getsize(cleaned) > 0:
            return cleaned
        time.sleep(0.2)

    return cleaned


def format_alert_time_cst(alert_time_str: str) -> str:
    """Converts Blue Iris ISO UTC timestamp (or falls back to current time) to CST/CDT AM/PM."""
    central_tz = ZoneInfo("America/Chicago")
    cleaned = alert_time_str.strip()
    try:
        dt_utc = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        dt_cst = dt_utc.astimezone(central_tz)
        return dt_cst.strftime("%m/%d/%Y %I:%M:%S %p %Z")
    except ValueError:
        logger.warning(f"Could not parse alert-time '{cleaned}', using current Central time.")
        return datetime.now(central_tz).strftime("%m/%d/%Y %I:%M:%S %p %Z")


def parse_ai_face_memo(memo: str | None) -> tuple[str | None, str | None]:
    """
    Extracts (person_name, face_id) from a Blue Iris &MEMO string containing a 24-char hex ID.
    Handles formats like:
      - 'John Doe_6743a1b2c3d4e5f60718293a:92%'
      - 'John Doe 6743a1b2c3d4e5f60718293a'
      - '6743a1b2c3d4e5f60718293a_John Doe'
    Returns (None, None) if no 24-character hex identifier is present.
    """
    if not memo:
        return None, None

    cleaned = memo.strip()
    if not cleaned:
        return None, None

    # Strip trailing AI confidence score (e.g., ':88%' or ' (88%)')
    cleaned_no_conf = re.sub(r"[:\s]*\(?\d{1,3}%\)?$", "", cleaned).strip()

    # Match a standalone 24-character hexadecimal ID (even if separated by underscores)
    match = re.search(r"(?<![0-9a-fA-F])([0-9a-fA-F]{24})(?![0-9a-fA-F])", cleaned_no_conf)
    if not match:
        return None, None

    face_id = match.group(1)

    # Remove the hex ID from the string and clean up surrounding separators (_, -, spaces)
    raw_name = cleaned_no_conf[:match.start()] + cleaned_no_conf[match.end():]
    person_name = re.sub(r"^[\s_\-:]+|[\s_\-:]+$", "", raw_name)
    person_name = person_name.replace("_", " ").strip()

    return (person_name or "Unknown"), face_id


def upload_image_to_groupme(image_path: str | None) -> str | None:
    """Uploads a local image file to GroupMe's image service and returns the hosted URL."""
    resolved_path = resolve_image_path(image_path)
    if not resolved_path or not os.path.isfile(resolved_path):
        logger.warning(f"Image file not found at '{resolved_path}'. Sending text only.")
        return None

    ext = os.path.splitext(resolved_path)[1].lower()
    content_type = "image/png" if ext == ".png" else "image/jpeg"

    headers = {
        "X-Access-Token": ACCESS_TOKEN,
        "Content-Type": content_type,
    }

    try:
        logger.info(f"Uploading image '{resolved_path}' to GroupMe Image Service...")
        with open(resolved_path, "rb") as img_file:
            response = requests.post(
                IMAGE_SERVICE_URL,
                headers=headers,
                data=img_file,
                timeout=15
            )
        response.raise_for_status()
        image_url = response.json().get("payload", {}).get("url")
        logger.info(f"Image uploaded successfully: {image_url}")
        return image_url
    except requests.RequestException as e:
        resp_text = e.response.text if getattr(e, "response", None) is not None else "No response body"
        logger.error(f"Failed to upload image to GroupMe: {e} | Response: {resp_text}", exc_info=True)
        return None


def send_groupme_alert(
    camera_name: str,
    alert_id: str,
    alert_time: str,
    image_path: str | None,
    memo: str | None = None
) -> None:
    """Formats the timestamp in CST/CDT, builds clip & face URLs, and posts to GroupMe."""
    camera_clean = camera_name.strip()
    alert_id_clean = alert_id.strip()
    formatted_time = format_alert_time_cst(alert_time)

    clip_url = f"{BI_BASE_URL}/ui3.htm?rec={alert_id_clean}&maximize=1"

    lines = [
        f"Alert: {camera_clean}",
        f"Time: {formatted_time}",
    ]

    memo_clean = memo.strip() if memo else ""
    if memo_clean:
        logger.info(f"Including raw memo: '{memo_clean}'")
        lines.append(f"Memo: {memo_clean}")

    lines.append(f"Clip: {clip_url}")
    message_text = "\n".join(lines)

    payload = {
        "bot_id": BOT_ID,
        "text": message_text,
    }

    groupme_image_url = upload_image_to_groupme(image_path)
    if groupme_image_url:
        payload["attachments"] = [
            {
                "type": "image",
                "url": groupme_image_url,
            }
        ]

    try:
        logger.info(f"Posting alert for camera '{camera_clean}' (Alert ID: {alert_id_clean}) to {BOT_POST_URL}...")
        response = requests.post(BOT_POST_URL, json=payload, timeout=15)
        response.raise_for_status()
        logger.info("Alert successfully sent to GroupMe.")
    except requests.RequestException as e:
        resp_text = e.response.text if getattr(e, "response", None) is not None else "No response body"
        logger.error(f"Failed to post message to GroupMe bot: {e} | Response: {resp_text}", exc_info=True)
        sys.exit(1)


def main():
    logger.info(f"Script invoked with arguments: {sys.argv[1:]}")

    parser = argparse.ArgumentParser(
        description="Send Blue Iris 6 alerts with snapshots and AI face links to a GroupMe bot."
    )
    parser.add_argument(
        "--camera", "-c",
        required=True,
        help="Camera name (Blue Iris macro: &NAME)"
    )
    parser.add_argument(
        "--alert-id", "-a",
        required=True,
        help="Alert database ID (Blue Iris macro: &ALERT_DB)"
    )
    parser.add_argument(
        "--alert-time", "-t",
        required=True,
        help="Alert trigger time (Blue Iris macro: &ALERT_TIME)"
    )
    parser.add_argument(
        "--image", "-i",
        required=False,
        default=None,
        help="Alert snapshot filename or path (Blue Iris macro: &ALERT_PATH)"
    )
    parser.add_argument(
        "--memo", "-m",
        required=False,
        default=None,
        help="AI detection memo containing name and 24-char hex ID (Blue Iris macro: &MEMO)"
    )

    try:
        args = parser.parse_args()
    except SystemExit as e:
        if e.code != 0:
            logger.error(f"Argument parsing failed with exit code {e.code}. Raw args: {sys.argv[1:]}")
        raise

    send_groupme_alert(
        camera_name=args.camera,
        alert_id=args.alert_id,
        alert_time=args.alert_time,
        image_path=args.image,
        memo=args.memo
    )


if __name__ == "__main__":
    main()
