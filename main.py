from botasaurus.browser import browser, Driver
from botasaurus.user_agent import UserAgent
from botasaurus.lang import Lang

import os
import sys
import time
import json
import html
import re
import signal
import logging
import random
import shutil
import requests
from datetime import datetime
from dotenv import load_dotenv

load_dotenv()

# ====================================================================
# Configuration & Dynamic Environment Variables
# ====================================================================

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout
)
logger = logging.getLogger("willhaben_watcher")

IS_HEROKU = bool(os.environ.get("DYNO"))
SEEN_FILE = os.environ.get("SEEN_FILE_PATH", "seen_listings.json")
MAX_SEEN_CACHE = int(os.environ.get("MAX_SEEN_CACHE", "2000"))

# Persistent Remote Storage via Redis (Ideal for Heroku daily dyno restarts)
REDIS_URL = os.environ.get("REDIS_URL")
_redis_client = None
if REDIS_URL:
    try:
        import redis
        _redis_client = redis.from_url(REDIS_URL, decode_responses=True)
        _redis_client.ping()
        logger.info("✓ Connected to Redis for persistent seen listings storage across dyno restarts.")
    except Exception as e:
        logger.warning(f"Could not connect to Redis ({e}). Falling back to local file.")
        _redis_client = None

# Filtering Criteria
MIN_PICTURES = int(os.environ.get("MIN_PICTURES", "3"))
ONLY_PRIVATE = os.environ.get("ONLY_PRIVATE", "true").lower() == "true"

# On Heroku / Dyno, default baseline to true so daily restarts don't resend all listings
DEFAULT_BASELINE = "true" if IS_HEROKU else "false"
INITIAL_BASELINE = os.environ.get("INITIAL_BASELINE", DEFAULT_BASELINE).lower() == "true"
TEST_DETAIL_ON_FIRST_RUN = os.environ.get(
    "TEST_DETAIL_ON_FIRST_RUN", "false" if IS_HEROKU else "true"
).lower() == "true"


def get_telegram_chat_ids() -> list:
    """
    Looks up Telegram chat IDs sequentially:
    TELEGRAM_CHAT_ID, TELEGRAM_CHAT_ID_2, TELEGRAM_CHAT_ID_3, ...
    Stops looking further as soon as an empty or missing index is encountered.
    """
    chat_ids = []
    first_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not first_id or not first_id.strip():
        return []
    chat_ids.append(first_id.strip())

    idx = 2
    while True:
        cid = os.environ.get(f"TELEGRAM_CHAT_ID_{idx}")
        if not cid or not cid.strip():
            break
        chat_ids.append(cid.strip())
        idx += 1

    return chat_ids


def get_chrome_executable():
    """
    Locates Google Chrome binary across Windows, Mac, and Linux (including Heroku).
    Supports heroku-buildpack-chrome-for-testing and custom GOOGLE_CHROME_BIN.
    """
    env_bin = os.environ.get("GOOGLE_CHROME_BIN") or os.environ.get("CHROME_PATH")
    if env_bin and os.path.exists(env_bin):
        return env_bin

    # Standard path installed by heroku-buildpack-chrome-for-testing
    heroku_cft_path = "/app/.chrome-for-testing/chrome-linux64/chrome"
    if os.path.exists(heroku_cft_path):
        return heroku_cft_path

    # Standard Linux / dyno path in PATH
    found = shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")
    if found:
        return found

    return env_bin or None


CHROME_PATH = get_chrome_executable()
HEADLESS_MODE = os.environ.get("HEADLESS", "true").lower() == "true"

DEFAULT_SEARCH_TARGETS = [
    {
        "label": "3-Zimmer (max 1.100 €)",
        "url": "https://www.willhaben.at/iad/immobilien/mietwohnungen/mietwohnung-angebote?areaId=401&areaId=410&rows=30&periode=2&NO_OF_ROOMS_BUCKET=3X3&PRICE_TO=1100&sort=1"
    },
    {
        "label": "2-Zimmer (max 800 €)",
        "url": "https://www.willhaben.at/iad/immobilien/mietwohnungen/mietwohnung-angebote?areaId=401&areaId=410&rows=30&periode=2&NO_OF_ROOMS_BUCKET=2X2&PRICE_TO=800&sort=1"
    }
]


def get_search_targets():
    """
    Dynamically loads search categories from SEARCH_TARGETS_JSON,
    individual numbered env vars (SEARCH_URL_1, SEARCH_LABEL_1, ...),
    or falls back to default Linz targets.
    """
    # 1. Check for JSON array in SEARCH_TARGETS_JSON
    raw_json = os.environ.get("SEARCH_TARGETS_JSON")
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list) and len(parsed) > 0:
                logger.info(f"Loaded {len(parsed)} search targets from SEARCH_TARGETS_JSON.")
                return parsed
        except Exception as e:
            logger.warning(f"Could not parse SEARCH_TARGETS_JSON: {e}")

    # 2. Check for numbered env vars: SEARCH_URL_1, SEARCH_LABEL_1, etc.
    targets = []
    idx = 1
    while True:
        url = os.environ.get(f"SEARCH_URL_{idx}")
        label = os.environ.get(f"SEARCH_LABEL_{idx}", f"Category {idx}")
        if not url:
            break
        targets.append({"label": label, "url": url.strip()})
        idx += 1

    if targets:
        logger.info(f"Loaded {len(targets)} search targets from numbered environment variables.")
        return targets

    return DEFAULT_SEARCH_TARGETS


# ====================================================================
# Graceful Shutdown Handling (Heroku SIGTERM & Local SIGINT)
# ====================================================================

STOP_REQUESTED = False

def handle_shutdown(signum, frame):
    global STOP_REQUESTED
    sig_name = "SIGTERM" if signum == getattr(signal, "SIGTERM", -1) else "SIGINT"
    logger.info(f"Received {sig_name}. Preparing graceful shutdown...")
    STOP_REQUESTED = True

signal.signal(signal.SIGINT, handle_shutdown)
if hasattr(signal, "SIGTERM"):
    signal.signal(signal.SIGTERM, handle_shutdown)


# Enable ANSI escape colors & UTF-8 encoding on Windows terminals
if os.name == "nt":
    os.system("")
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


class TermColors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"


def html_to_terminal(text: str) -> str:
    """Converts Telegram HTML formatting into clean ANSI terminal text."""
    # Convert <a href='tel:...'>label</a> -> label
    text = re.sub(r"<a\s+href=['\"]tel:([^'\"]+)['\"][^>]*>(.*?)</a>", rf"{TermColors.CYAN}\2{TermColors.RESET}", text)
    # Convert <a href='url'>label</a> -> label: url
    text = re.sub(r"<a\s+href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>", rf"\2: {TermColors.CYAN}\1{TermColors.RESET}", text)
    # Convert <b>...</b> to ANSI Bold
    text = re.sub(r"<b>(.*?)</b>", rf"{TermColors.BOLD}\1{TermColors.RESET}", text)
    # Convert <i>...</i> to ANSI Dim
    text = re.sub(r"<i>(.*?)</i>", rf"{TermColors.DIM}\1{TermColors.RESET}", text)
    return html.unescape(text)


def print_terminal_card(message: str, status: str = "info", is_fallback: bool = False):
    """Renders a high-visibility alert box in the terminal."""
    color_map = {
        "info": TermColors.BLUE,
        "success": TermColors.GREEN,
        "warning": TermColors.YELLOW,
        "error": TermColors.RED
    }
    border_color = color_map.get(status, TermColors.BLUE)
    mode_tag = " [TERMINAL FALLBACK MODE]" if is_fallback else ""
    timestamp = datetime.now().strftime("%H:%M:%S")

    # Ring terminal bell on new apartment found (locally)
    if status == "success" and not IS_HEROKU:
        sys.stdout.write("\a")
        sys.stdout.flush()

    clean_body = html_to_terminal(message)
    border = f"{border_color}{'━' * 68}{TermColors.RESET}"

    print(f"\n{border}")
    print(f"{border_color}{TermColors.BOLD}🔔 [{timestamp}] WILLHABEN MONITOR - {status.upper()}{mode_tag}{TermColors.RESET}")
    print(border)
    for line in clean_body.splitlines():
        print(f"  {line}")
    print(f"{border}\n")


def send_telegram_notification(message, status="info", max_retries=2):
    """
    Sends a notification to Telegram if configured with automatic retry;
    otherwise falls back to active terminal alert cards.
    Delivers to all sequential chat IDs: TELEGRAM_CHAT_ID, TELEGRAM_CHAT_ID_2, ...
    """
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_ids = get_telegram_chat_ids()
    thread_id = os.environ.get("TELEGRAM_MESSAGE_THREAD_ID")
    
    # Fallback to terminal monitoring if Telegram credentials aren't configured
    if not bot_token or not chat_ids:
        print_terminal_card(message, status=status, is_fallback=True)
        return
    
    # Also print a card in the terminal/logs so you have local/Heroku visibility alongside Telegram
    print_terminal_card(message, status=status, is_fallback=False)

    emoji_map = {
        "info": "ℹ️",
        "success": "🏠",
        "warning": "⚠️",
        "error": "❌"
    }
    emoji = emoji_map.get(status, "ℹ️")
    formatted_message = f"{emoji} <b>Willhaben Immo Bot</b>\n\n{message}"
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

    for chat_id in chat_ids:
        payload = {
            "chat_id": chat_id,
            "text": formatted_message,
            "parse_mode": "HTML",
            "disable_web_page_preview": False
        }
        if thread_id:
            payload["message_thread_id"] = thread_id

        delivered = False
        for attempt in range(1, max_retries + 1):
            try:
                response = requests.post(url, json=payload, timeout=12)
                if response.status_code == 200:
                    logger.info(f"✓ Telegram notification delivered to chat {chat_id}.")
                    delivered = True
                    break
                elif response.status_code == 400 and payload.get("parse_mode") == "HTML":
                    # Fallback to plain text if HTML tags fail
                    logger.warning(f"Telegram HTML parse error for chat {chat_id} ({response.text}). Retrying in plain text...")
                    payload["parse_mode"] = ""
                    payload["text"] = re.sub(r"<[^>]+>", "", formatted_message)
                    continue
                elif response.status_code == 429:
                    retry_after = int(response.json().get("parameters", {}).get("retry_after", 3))
                    logger.warning(f"Telegram rate limited. Sleeping for {retry_after}s...")
                    time.sleep(retry_after)
                    continue
                else:
                    logger.warning(f"Telegram API warning for chat {chat_id} (Attempt {attempt}/{max_retries}, Status {response.status_code}): {response.text}")
            except Exception as e:
                logger.warning(f"Telegram network error for chat {chat_id} (Attempt {attempt}/{max_retries}): {e}")

            if attempt < max_retries:
                time.sleep(2)

        if not delivered:
            logger.error(f"✗ Failed to deliver Telegram notification to chat {chat_id} after all retries.")


def load_seen_ids() -> set:
    """
    Loads previously seen listing IDs from Redis (if configured) or local JSON file.
    """
    seen = set()
    # 1. Try remote Redis first (survives Heroku dyno restarts)
    if _redis_client:
        try:
            redis_ids = _redis_client.smembers("seen_listings")
            if redis_ids:
                seen.update(redis_ids)
                logger.info(f"Loaded {len(seen)} seen listing IDs from Redis.")
                return seen
        except Exception as e:
            logger.warning(f"Error reading seen IDs from Redis: {e}")

    # 2. Fallback to local JSON file
    if os.path.exists(SEEN_FILE):
        try:
            with open(SEEN_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                seen.update(str(x) for x in data)
        except Exception as e:
            logger.warning(f"Error reading seen IDs file ({SEEN_FILE}): {e}")
            
    return seen


def save_seen_ids(seen_ids: set):
    """
    Persists seen listing IDs to Redis and local JSON, pruning old entries
    to prevent memory/disk bloat.
    """
    # Prune seen_ids to the most recent MAX_SEEN_CACHE entries
    trimmed_list = list(seen_ids)
    if len(trimmed_list) > MAX_SEEN_CACHE:
        trimmed_list = trimmed_list[-MAX_SEEN_CACHE:]
        seen_ids.clear()
        seen_ids.update(trimmed_list)

    # 1. Save to Redis if configured
    if _redis_client:
        try:
            pipe = _redis_client.pipeline()
            pipe.sadd("seen_listings", *trimmed_list)
            pipe.execute()
        except Exception as e:
            logger.warning(f"Error persisting seen IDs to Redis: {e}")

    # 2. Always persist to local file as well
    try:
        with open(SEEN_FILE, "w", encoding="utf-8") as f:
            json.dump(trimmed_list, f, indent=2)
    except Exception as e:
        logger.error(f"Error saving seen IDs file ({SEEN_FILE}): {e}")


def extract_overview_links(driver: Driver):
    """
    Extracts [{id, url, title, is_private, image_count, advertiser}] from the search results page.
    """
    return driver.run_js("""
        // 1. Primary: Extract from Next.js __NEXT_DATA__
        try {
            const nextEl = document.getElementById('__NEXT_DATA__');
            if (nextEl) {
                const nextData = JSON.parse(nextEl.innerText);
                const rows = nextData?.props?.pageProps?.searchResult?.advertSummaryList?.advertSummary;
                if (rows && Array.isArray(rows)) {
                    return rows.map(ad => {
                        let seoUrl = "";
                        let isPrivate = false;
                        let imageCount = 0;
                        let advertiser = "";

                        if (ad.advertiserInfo && ad.advertiserInfo.label) {
                            advertiser = ad.advertiserInfo.label;
                            if (advertiser.trim().toLowerCase() === "privat") {
                                isPrivate = true;
                            }
                        }

                        if (ad.attributes && ad.attributes.attribute) {
                            for (const attr of ad.attributes.attribute) {
                                if (attr.name === "SEO_URL" && attr.values && attr.values[0]) {
                                    seoUrl = attr.values[0];
                                } else if (attr.name === "ISPRIVATE" && attr.values && attr.values[0]) {
                                    isPrivate = (attr.values[0] === "1");
                                } else if (attr.name === "ALL_IMAGE_URLS" && attr.values && attr.values[0]) {
                                    const urls = attr.values[0].split(';').map(s => s.trim()).filter(Boolean);
                                    imageCount = Math.max(imageCount, urls.length);
                                } else if (attr.name === "NUMBER_OF_IMAGES" && attr.values && attr.values[0]) {
                                    const n = parseInt(attr.values[0], 10);
                                    if (!isNaN(n)) imageCount = Math.max(imageCount, n);
                                } else if (attr.name === "ORGNAME" && attr.values && attr.values[0]) {
                                    advertiser = attr.values[0];
                                }
                            }
                        }

                        if (!imageCount && ad.advertImageList && Array.isArray(ad.advertImageList.advertImage)) {
                            imageCount = ad.advertImageList.advertImage.length;
                        }

                        const fullUrl = seoUrl 
                            ? (seoUrl.startsWith('http') ? seoUrl : 'https://www.willhaben.at/iad/' + seoUrl.replace(/^\\/+/, ''))
                            : 'https://www.willhaben.at/iad/object?adId=' + ad.id;
                        
                        return {
                            id: String(ad.id),
                            url: fullUrl,
                            title: ad.description || "Listing " + ad.id,
                            is_private: isPrivate,
                            image_count: imageCount,
                            advertiser: advertiser
                        };
                    });
                }
            }
        } catch (e) {}

        // 2. Fallback: Extract from DOM anchor tags pointing to '/d/immobilien/'
        const anchors = Array.from(document.querySelectorAll('a[href*="/d/immobilien/"]'));
        const seen = new Set();
        const results = [];
        
        for (const a of anchors) {
            const cleanHref = a.href.split('?')[0];
            const match = cleanHref.match(/-(\\d{7,12})\\/?$/);
            if (match && !seen.has(match[1])) {
                seen.add(match[1]);
                results.push({
                    id: match[1],
                    url: cleanHref,
                    title: a.innerText.trim().split('\\n')[0] || "Listing " + match[1],
                    is_private: null,
                    image_count: null,
                    advertiser: ""
                });
            }
        }
        return results;
    """)


LAST_GEMINI_CALL_TIME = 0.0

def get_gemini_summary(title: str, price: str, details_dict: dict, description: str) -> str:
    """
    Calls Google Gemini API to generate a concise, high-value English summary of the listing.
    Includes rate-limit pacing (15 RPM guard), HTTP 429 exponential backoff, and model fallback.
    """
    global LAST_GEMINI_CALL_TIME
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return ""

    # Skip API call if description is virtually empty
    desc_clean = (description or "").strip()
    if len(desc_clean) < 25:
        return ""

    primary_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    models_to_try = [primary_model]
    for fallback in ["gemini-3.5-flash", "gemini-2.5-flash", "gemini-1.5-flash"]:
        if fallback not in models_to_try:
            models_to_try.append(fallback)

    contract = details_dict.get("contractLength") or details_dict.get("contractType") or "N/A"
    context_lines = [
        f"Title: {title}",
        f"Price/Rent: {price}",
        f"Living Area: {details_dict.get('livingArea', 'N/A')}",
        f"Rooms: {details_dict.get('rooms', 'N/A')}",
        f"Location: {details_dict.get('location', 'N/A')}",
        f"Contract/Limitation: {contract}",
        f"Available: {details_dict.get('availableFrom', 'N/A')}",
        f"Deposit: {details_dict.get('deposit', 'N/A')}",
        f"Outdoor Space: {details_dict.get('freeArea', 'None')}",
        f"Description: {desc_clean[:1200]}"
    ]
    prompt_context = "\n".join(context_lines)

    prompt = (
        "You are an assistant evaluating Austrian rental apartments for a tenant in Linz. "
        "Review the property facts and German description below. "
        "Provide a 2 to 3 bullet point summary in English highlighting key takeaways: "
        "standout perks (e.g. balcony, fitted kitchen, quiet location), contract limitations or conditions "
        "(e.g. lease length, deposit), and general verdict. "
        "Keep the total summary under 50 words. Do NOT include markdown headers, bold prefixes or greetings.\n\n"
        f"Listing Information:\n{prompt_context}"
    )

    # Free Tier RPM Guard: Google Free Tier allows 15 RPM (1 request every 4 seconds).
    # Enforce minimum 4.2 seconds elapsed since last Gemini call to prevent 429 bursts.
    time_since_last = time.time() - LAST_GEMINI_CALL_TIME
    if time_since_last < 4.2:
        sleep_needed = 4.2 - time_since_last
        time.sleep(sleep_needed)

    for model in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 300
            }
        }

        # Allow 1 retry with exponential backoff if 429 is encountered
        for attempt in range(2):
            try:
                LAST_GEMINI_CALL_TIME = time.time()
                res = requests.post(url, json=payload, timeout=15)
                if res.status_code == 200:
                    data = res.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        if parts:
                            return parts[0].get("text", "").strip()
                    return ""
                elif res.status_code == 429:
                    retry_wait = 9.0
                    logger.warning(f"Gemini API 429 rate limit reached for '{model}'. Pausing {retry_wait}s before retry...")
                    time.sleep(retry_wait)
                    continue
                elif res.status_code in [500, 503, 404]:
                    logger.warning(f"Gemini model '{model}' returned status {res.status_code}. Trying next fallback...")
                    break
                else:
                    logger.warning(f"Gemini API response ({res.status_code}): {res.text[:120]}")
                    break
            except Exception as e:
                logger.warning(f"Gemini API request error with model '{model}': {e}")
                break

    return ""


def extract_detail_data(driver: Driver, detail_url: str):
    """
    Navigates to an individual apartment listing URL and extracts detailed structured data.
    """
    logger.info(f"   ↳ Opening listing detail: {detail_url}")
    driver.get(detail_url)
    driver.sleep(2.5)
    
    details = driver.run_js("""
        const result = {
            title: "",
            price: "N/A",
            livingArea: "N/A",
            rooms: "N/A",
            location: "N/A",
            address: "",
            floor: "",
            freeArea: "",
            deposit: "",
            commission: "",
            contractType: "",
            contractLength: "",
            availableFrom: "",
            description: "",
            phone: "",
            isPrivate: true,
            imageCount: 0,
            advertiser: ""
        };

        try {
            const nextEl = document.getElementById('__NEXT_DATA__');
            if (nextEl) {
                const nextData = JSON.parse(nextEl.innerText);
                const ad = nextData?.props?.pageProps?.advertDetails;
                
                if (ad) {
                    result.title = ad.description || "";
                    
                    const attrMap = {};
                    if (ad.attributes && ad.attributes.attribute) {
                        for (const attr of ad.attributes.attribute) {
                            attrMap[attr.name] = (attr.values && attr.values.length) ? attr.values.join(", ") : "";
                        }
                    }

                    // Private / Commercial classification
                    if (attrMap["ISPRIVATE"] !== undefined && attrMap["ISPRIVATE"] !== "") {
                        result.isPrivate = (attrMap["ISPRIVATE"] === "1");
                    }
                    if (ad.advertiserInfo && ad.advertiserInfo.label) {
                        result.advertiser = ad.advertiserInfo.label;
                        if (ad.advertiserInfo.label.trim().toLowerCase() === "privat") {
                            result.isPrivate = true;
                        }
                    }
                    if (ad.organisationDetails && ad.organisationDetails.orgName) {
                        result.advertiser = ad.organisationDetails.orgName;
                        result.isPrivate = false;
                    }

                    // Phone number extraction from attributes
                    result.phone = attrMap["CONTACT/PHONE"] || attrMap["PHONE"] || attrMap["TELEPHONE"] || attrMap["MOBILE"] || "";

                    // Phone from advertContactDetails
                    if (!result.phone && ad.advertContactDetails && Array.isArray(ad.advertContactDetails.contactDetail)) {
                        for (const cd of ad.advertContactDetails.contactDetail) {
                            if (cd.id === "phoneNo" && Array.isArray(cd.contactDetailField)) {
                                for (const f of cd.contactDetailField) {
                                    if (f.value) {
                                        result.phone = f.value;
                                        break;
                                    }
                                }
                            }
                            if (result.phone) break;
                        }
                    }

                    // Phone from organisationDetails
                    if (!result.phone && ad.organisationDetails && ad.organisationDetails.orgPhone) {
                        result.phone = ad.organisationDetails.orgPhone;
                    }

                    // Image count extraction
                    let count = 0;
                    if (ad.advertImageList && Array.isArray(ad.advertImageList.advertImage)) {
                        count = Math.max(count, ad.advertImageList.advertImage.length);
                    }
                    if (attrMap["ALL_IMAGE_URLS"]) {
                        const urls = attrMap["ALL_IMAGE_URLS"].split(';').map(s => s.trim()).filter(Boolean);
                        count = Math.max(count, urls.length);
                    }
                    if (attrMap["NUMBER_OF_IMAGES"]) {
                        const n = parseInt(attrMap["NUMBER_OF_IMAGES"], 10);
                        if (!isNaN(n)) count = Math.max(count, n);
                    }
                    result.imageCount = count;

                    result.price = attrMap["PRICE_FOR_DISPLAY"] || attrMap["RENT/PER_MONTH_LETTINGS"] || attrMap["PRICE"] || "N/A";
                    result.livingArea = attrMap["ESTATE_SIZE/LIVING_AREA"] || attrMap["ESTATE_SIZE"] || "N/A";
                    result.rooms = attrMap["NO_OF_ROOMS"] || attrMap["ROOMS"] || "N/A";
                    
                    const zip = attrMap["POSTCODE"] || attrMap["POSTAL_CODE"] || "";
                    const loc = attrMap["LOCATION"] || attrMap["STATE"] || attrMap["DISTRICT"] || attrMap["MUNICIPALITY"] || attrMap["CITY"] || "";
                    result.location = (zip + " " + loc).trim() || attrMap["ESTATE_PREFERENCE/GEO_LOCATION"] || "N/A";
                    result.address = attrMap["ADDRESS"] || "";
                    result.floor = attrMap["FLOOR"] || "";
                    result.freeArea = attrMap["FREE_AREA/FREE_AREA_TYPE_NAME"] || "";
                    result.deposit = attrMap["ADDITIONAL_COST/DEPOSIT"] || attrMap["ADDITIONAL_COST/DEPOSIT_TEXT"] || "";
                    result.commission = attrMap["ADDITIONAL_COST/FEE"] || "";
                    
                    result.contractLength = attrMap["LIMITATION"] || attrMap["PERIOD_OF_USE"] || attrMap["DURATION"] || attrMap["LEASE_TERM"] || "";
                    result.contractType = attrMap["TERMS_OF_CONTRACT"] || attrMap["RENT_TYPE"] || attrMap["CONTRACT_TYPE"] || "";
                    result.availableFrom = attrMap["AVAILABLE_FROM"] || "";

                    const rawBody = attrMap["BODY_DYN"] || attrMap["DESCRIPTION"] || "";
                    const tempDiv = document.createElement("div");
                    tempDiv.innerHTML = rawBody;
                    result.description = (tempDiv.textContent || tempDiv.innerText || "").trim();
                }
            }
        } catch (e) {}

        // Fallback DOM extraction for main headings and description
        if (!result.title) {
            result.title = document.querySelector('h1')?.innerText?.trim() || document.title;
        }
        if (result.price === "N/A" || !result.price) {
            result.price = document.querySelector('[data-testid*="price"]')?.innerText?.trim() || "See link";
        }
        if (!result.description) {
            result.description = document.querySelector('[data-testid*="description"]')?.innerText?.trim() || "";
        }

        // Seller / Private DOM check fallback
        const privBox = document.querySelector('[data-testid*="contact-box-private"]');
        const dealBox = document.querySelector('[data-testid*="contact-box-dealer"]');
        if (privBox && !dealBox) {
            result.isPrivate = true;
            if (!result.advertiser) result.advertiser = "Privat";
        } else if (dealBox) {
            result.isPrivate = false;
            if (!result.advertiser) result.advertiser = dealBox.innerText.trim().split('\\n')[0] || "Commercial";
        }

        // Phone number DOM check fallback
        if (!result.phone) {
            const telLink = document.querySelector('a[href^="tel:"]');
            if (telLink) {
                result.phone = telLink.getAttribute('href').replace(/^tel:/i, '').trim();
            } else {
                const phoneEl = document.querySelector('[data-testid*="phone"], [data-testid*="contact-phone"]');
                if (phoneEl) {
                    result.phone = phoneEl.innerText.trim();
                }
            }
        }

        // Image count DOM check fallback
        if (!result.imageCount || result.imageCount === 0) {
            const mmoImgs = document.querySelectorAll('img[src*="cache.willhaben.at/mmo/"], [data-testid*="image"], [data-testid*="gallery"] img');
            result.imageCount = mmoImgs.length;
        }

        // Location / Address from DOM (e.g. data-testid="object-location-address")
        const locAddrEl = document.querySelector('[data-testid="object-location-address"]');
        if (locAddrEl && locAddrEl.innerText.trim()) {
            const addrText = locAddrEl.innerText.trim();
            result.address = addrText;
            if (result.location === "N/A" || !result.location) {
                result.location = addrText;
            }
        } else if (result.location === "N/A") {
            result.location = document.querySelector('[data-testid*="location"]')?.innerText?.trim() || "N/A";
        }

        // Property information attributes (Objektinformationen: Befristung, Vertragsart, Verfügbar, etc.)
        document.querySelectorAll('[data-testid="attribute-item"]').forEach(el => {
            const titleEl = el.querySelector('[data-testid="attribute-title"]');
            const valEl = el.querySelector('[data-testid="attribute-value"]');
            if (!titleEl || !valEl) return;
            const title = titleEl.innerText.trim().toLowerCase();
            const val = valEl.innerText.trim();
            if (!val) return;

            if (title.includes('befristung') || title.includes('vertragsdauer') || title.includes('mietdauer') || title.includes('laufzeit')) {
                result.contractLength = val;
            } else if (title.includes('vertragsart') || title.includes('vertragsform')) {
                result.contractType = val;
            } else if (title.includes('objekttyp') && !result.contractType) {
                if (val.toLowerCase().includes('mietkauf')) result.contractType = val;
            } else if (title.includes('verfügbar') || title.includes('verfuegbar')) {
                if (!result.availableFrom) result.availableFrom = val;
            } else if (title.includes('kaution')) {
                if (!result.deposit) result.deposit = val;
            } else if (title.includes('wohnfläche') || title.includes('wohnflaeche')) {
                if (result.livingArea === "N/A" || !result.livingArea) result.livingArea = val;
            } else if (title.includes('zimmer')) {
                if (result.rooms === "N/A" || !result.rooms) result.rooms = val;
            }
        });

        return result;
    """)
    
    # Fallback phone search in description text if not explicitly in structured fields
    if details and not details.get("phone"):
        raw_desc = details.get("description", "")
        phone_match = re.search(
            r"(?:tel(?:efon)?\.?|mobil|handy|phone|kontakt)?[:\s]*((?:\+43|0043|0)[1-9][0-9\s\/\-\.]{6,16}[0-9])",
            raw_desc,
            re.IGNORECASE
        )
        if phone_match:
            candidate = phone_match.group(1).strip()
            digit_count = sum(c.isdigit() for c in candidate)
            if 7 <= digit_count <= 16:
                details["phone"] = candidate

    return details


def parse_austrian_number(val) -> float | None:
    """Parses Austrian/German formatted currency strings into a float."""
    if not val:
        return None
    s = str(val).strip()
    s = re.sub(r"[^\d.,]", "", s)
    if not s:
        return None
    
    if "." in s and "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        if len(parts) == 2 and len(parts[1]) == 3 and int(parts[0]) > 0:
            s = s.replace(".", "")
    
    try:
        return float(s)
    except ValueError:
        return None


def format_currency_de(amount: float) -> str:
    """Formats float into Austrian currency format: € 1.234,56."""
    formatted = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"€ {formatted}"


def parse_rooms(val) -> float | None:
    """Extracts numeric room count."""
    if not val:
        return None
    match = re.search(r"(\d+(?:[.,]\d+)?)", str(val))
    if not match:
        return None
    try:
        r = float(match.group(1).replace(",", "."))
        return r if r > 0 else None
    except ValueError:
        return None


def format_listing_message(label: str, item: dict, info: dict, prefix_tag: str = "") -> str:
    """Formats extracted apartment details into an HTML message string with English labels."""
    detail_url = item["url"]
    title = html.escape(info.get("title") or item.get("title") or "New Apartment Listing")
    price = html.escape(str(info.get("price", "N/A")))
    area = html.escape(str(info.get("livingArea", "N/A")))
    rooms = html.escape(str(info.get("rooms", "N/A")))
    location = html.escape(str(info.get("location", "N/A")))
    address = html.escape(str(info.get("address", "")))
    free_area = html.escape(str(info.get("freeArea", "")))
    deposit = html.escape(str(info.get("deposit", "")))
    contract_type = html.escape(str(info.get("contractType", "")))
    contract_len = html.escape(str(info.get("contractLength", "")))
    available = html.escape(str(info.get("availableFrom", "")))
    desc = html.escape(str(info.get("description", "")))
    
    # Seller, Phone & Image count indicators
    seller_label = "Private (Privatanbieter)" if info.get("isPrivate", True) else (info.get("advertiser") or "Commercial")
    phone = html.escape(str(info.get("phone", "")).strip())
    phone_display = f"<a href='tel:{phone}'>{phone}</a>" if phone else "Not provided"
    img_count = info.get("imageCount") or item.get("image_count") or 0

    short_desc = (desc[:280] + "...") if len(desc) > 280 else desc
    header_label = f"{prefix_tag}{label}" if prefix_tag else label

    # Location display: avoid repeating address if already included in location
    if address and address not in location:
        loc_display = f"{location} ({address})"
    else:
        loc_display = location or address or "N/A"

    # Contract & lease limitation formatting
    if contract_type and contract_len:
        contract_line = f"📜 <b>Contract:</b> {contract_type} ({contract_len})"
    elif contract_len:
        contract_line = f"📜 <b>Lease Term / Limitation:</b> {contract_len}"
    elif contract_type:
        contract_line = f"📜 <b>Contract Type:</b> {contract_type}"
    else:
        contract_line = ""

    # Room-based cost split calculation (short 2 lines before listing data)
    split_lines = []
    num_rooms = parse_rooms(info.get("rooms"))
    rent_val = parse_austrian_number(info.get("price"))
    deposit_val = parse_austrian_number(info.get("deposit"))

    if num_rooms and num_rooms >= 1 and rent_val:
        room_label = f"{int(num_rooms)} rooms" if num_rooms.is_integer() else f"{num_rooms} rooms"
        rent_pp = rent_val / num_rooms
        split_lines.append(f"👥 <b>Rent per Person ({room_label}):</b> {format_currency_de(rent_pp)}")
        if deposit_val:
            deposit_pp = deposit_val / num_rooms
            split_lines.append(f"🔒 <b>Deposit per Person:</b> {format_currency_de(deposit_pp)}\n")
        else:
            split_lines.append(f"🔒 <b>Deposit per Person:</b> N/A\n")

    # Check for Gemini AI summary if configured
    ai_summary = ""
    raw_desc = info.get("description", "")
    if os.environ.get("GEMINI_API_KEY"):
        ai_summary = get_gemini_summary(info.get("title") or item.get("title", ""), price, info, raw_desc)

    lines = [
        f"🏷 <b>{header_label}</b>",
        f"<b>{title}</b>\n",
    ]

    if split_lines:
        lines.extend(split_lines)

    lines.extend([
        f"💰 <b>Total Rent:</b> {price} €" if price.replace(".", "").isdigit() else f"💰 <b>Price:</b> {price}",
        f"📍 <b>Location:</b> {loc_display}" if loc_display != "N/A" else "",
        f"👤 <b>Seller:</b> {seller_label}",
        f"📞 <b>Phone:</b> {phone_display}",
        f"📸 <b>Pictures:</b> {img_count}",
        contract_line,
        f"📐 <b>Living Area:</b> {area if 'm²' in area else f'{area} m²'}" if area != "N/A" else "",
        f"🚪 <b>Rooms:</b> {rooms}" if rooms != "N/A" else "",
        f"📅 <b>Available:</b> {available}" if available else "",
        f"🌿 <b>Outdoor Space:</b> {free_area}" if free_area else "",
        f"🔒 <b>Deposit:</b> {deposit}" if deposit else "",
    ])

    if ai_summary:
        lines.append(f"\n🤖 <b>AI Summary:</b>\n{html.escape(ai_summary)}")
    if short_desc:
        lines.append(f"\n📝 <b>Description:</b>\n<i>{short_desc}</i>")

    lines.append(f"\n🔗 <a href='{detail_url}'>Open listing on Willhaben</a>")
    return "\n".join([line for line in lines if line != ""])


# ====================================================================
# Browser Runner Definition (Optimized for 512MB RAM Heroku Dynos)
# ====================================================================

@browser(
    block_images=True,
    headless=HEADLESS_MODE,
    tiny_profile=True,
    profile="willhaben_immo_profile",
    wait_for_complete_page_load=False,
    user_agent=UserAgent.REAL,
    lang=Lang.German,
    chrome_executable_path=CHROME_PATH,
    close_on_crash=True,
    add_arguments=[
        "--no-sandbox",
        "--disable-setuid-sandbox",
        "--disable-dev-shm-usage",
        "--disable-accelerated-2d-canvas",
        "--no-first-run",
        "--no-zygote",
        "--disable-gpu",
        "--disable-extensions",
        "--window-size=1920,1080",
        "--disable-background-networking",
        "--disable-background-timer-throttling",
        "--disable-client-side-phishing-detection",
        "--disable-default-apps",
        "--disable-hang-monitor",
        "--disable-popup-blocking",
        "--disable-prompt-on-repost",
        "--disable-sync",
        "--disable-translate",
        "--metrics-recording-only",
        "--no-crash-upload",
        "--memory-pressure-off",
        "--disk-cache-size=1"
    ]
)
def run(driver: Driver, data=None):
    global STOP_REQUESTED
    seen_ids = load_seen_ids()
    is_first_baseline = INITIAL_BASELINE and (len(seen_ids) == 0)
    max_scrape = int(os.environ.get("MAX_SCRAPE_PER_CHECK", "10"))
    total_new_found = 0
    search_targets = get_search_targets()

    for target in search_targets:
        if STOP_REQUESTED:
            logger.info("Shutdown requested. Halting category scan.")
            break

        label = target["label"]
        search_url = target["url"]
        
        logger.info(f"--- Checking Category: {label} ---")
        try:
            driver.get(search_url)
            driver.sleep(3)

            # Handle Didomi Cookie Banner on first visit
            try:
                if driver.is_element_present("#didomi-notice-agree-button"):
                    logger.info("🍪 Accepting cookie banner...")
                    driver.click("#didomi-notice-agree-button")
                    driver.sleep(1)
            except Exception:
                pass

            overview_items = extract_overview_links(driver)
            if not overview_items:
                logger.warning(f"No listings found on overview page for '{label}'.")
                continue

            logger.info(f"✓ Found {len(overview_items)} listings on overview page.")

            # Filter out already seen IDs
            new_items = []
            for item in overview_items:
                ad_id = str(item.get("id"))
                if ad_id not in seen_ids:
                    new_items.append(item)
                    seen_ids.add(ad_id)

            if is_first_baseline:
                logger.info(f"📝 Baseline mode: Indexed {len(new_items)} listings for '{label}'.")
                test_count = int(os.environ.get("TEST_DETAIL_COUNT", "1"))
                if TEST_DETAIL_ON_FIRST_RUN and overview_items and test_count > 0:
                    matching_samples = [
                        it for it in overview_items
                        if (not ONLY_PRIVATE or it.get("is_private") is not False)
                        and (it.get("image_count", 0) >= MIN_PICTURES or it.get("image_count") is None)
                    ]
                    samples = (matching_samples or overview_items)[:test_count]
                    for sample_item in samples:
                        logger.info(f"🔍 Running baseline test extraction on listing ({sample_item['id']})...")
                        try:
                            info = extract_detail_data(driver, sample_item["url"])
                            msg = format_listing_message(label, sample_item, info, prefix_tag="[TEST-VORSCHAU] ")
                            send_telegram_notification(msg, status="info")
                        except Exception as e:
                            logger.error(f"✗ Test detail extraction failed for {sample_item['url']}: {e}")
                # Save IDs after baseline indexing
                save_seen_ids(seen_ids)
                continue

            if not new_items:
                logger.info(f"😴 No new listings for '{label}'.")
                continue

            items_to_process = list(reversed(new_items))
            if max_scrape > 0 and len(items_to_process) > max_scrape:
                logger.info(f"Limiting scrape to {max_scrape} newest listings out of {len(items_to_process)}.")
                items_to_process = items_to_process[-max_scrape:]

            logger.info(f"🎉 {len(items_to_process)} NEW listing(s) found in '{label}'! Checking filter criteria...")
            
            for item in items_to_process:
                if STOP_REQUESTED:
                    logger.info("Shutdown requested. Halting detail page extractions.")
                    break

                ad_id = str(item.get("id"))
                detail_url = item["url"]
                is_priv = item.get("is_private")
                img_count = item.get("image_count")
                advertiser = item.get("advertiser", "")

                # 1. Early Overview Filter: Only private listings (not a company)
                if ONLY_PRIVATE and is_priv is False:
                    logger.info(f"   ↳ ⏩ Skipping {ad_id}: Commercial / Company listing ('{advertiser or 'Makler/Firma'}').")
                    continue

                # 2. Early Overview Filter: Minimum pictures (>= MIN_PICTURES)
                if img_count is not None and img_count < MIN_PICTURES:
                    logger.info(f"   ↳ ⏩ Skipping {ad_id}: Only {img_count} picture(s) (minimum required: {MIN_PICTURES}).")
                    continue

                try:
                    info = extract_detail_data(driver, detail_url)

                    # 3. Detail Check: Confirm private listing
                    detail_is_priv = info.get("isPrivate")
                    if ONLY_PRIVATE and detail_is_priv is False:
                        detail_adv = info.get("advertiser") or advertiser or "Makler/Firma"
                        logger.info(f"   ↳ ⏩ Skipping {ad_id} (detail check): Company listing ('{detail_adv}').")
                        continue

                    # 4. Detail Check: Confirm minimum pictures
                    detail_img_count = info.get("imageCount", 0)
                    if detail_img_count < MIN_PICTURES:
                        logger.info(f"   ↳ ⏩ Skipping {ad_id} (detail check): Only {detail_img_count} picture(s) (minimum required: {MIN_PICTURES}).")
                        continue

                    msg = format_listing_message(label, item, info)
                    send_telegram_notification(msg, status="success")
                    total_new_found += 1
                    # Randomized human-like delay between detail page extractions to avoid burst flags
                    time.sleep(random.uniform(2.8, 5.2))
                except Exception as e:
                    logger.error(f"✗ Failed to extract details for {detail_url}: {e}")
                    # If detail extraction failed, only send fallback if it wasn't already confirmed commercial or < 3 pictures
                    if ONLY_PRIVATE and is_priv is False:
                        continue
                    if img_count is not None and img_count < MIN_PICTURES:
                        continue

                    fallback_msg = (
                        f"🏷 <b>{label}</b>\n"
                        f"<b>{html.escape(item.get('title', 'New Listing'))}</b>\n"
                        f"🔗 <a href='{detail_url}'>Open listing on Willhaben</a>"
                    )
                    send_telegram_notification(fallback_msg, status="success")
                    time.sleep(random.uniform(2.0, 4.0))

            # Persist seen IDs after processing this category
            save_seen_ids(seen_ids)

        except Exception as e:
            logger.error(f"Error processing category '{label}': {e}", exc_info=True)

    if is_first_baseline:
        return {"success": True, "mode": "baseline", "total_indexed": len(seen_ids)}
    
    return {"success": True, "mode": "monitor", "new_listings_notified": total_new_found}


def calculate_next_interval(base_interval: int) -> int:
    """
    Computes a smart next interval with random jitter to defeat anti-bot beaconing.
    Optionally extends interval during late night hours (00:00 - 06:30 CET)
    to conserve dyno resources and stay under the radar when listings are dormant.
    """
    now = datetime.now()
    is_night = (0 <= now.hour < 6) or (now.hour == 6 and now.minute < 30)
    enable_night_mode = os.environ.get("ENABLE_NIGHT_MODE", "true").lower() == "true"
    
    effective_base = base_interval
    if is_night and enable_night_mode:
        effective_base = max(base_interval * 2, 600)
    
    # Add random jitter (+/- 15-20%)
    max_jitter = max(20, int(effective_base * 0.15))
    jitter = random.randint(-max_jitter, max_jitter)
    return max(60, effective_base + jitter)


def terminal_countdown(seconds: int):
    """Displays an active live countdown while remaining responsive to shutdown signals."""
    global STOP_REQUESTED
    if IS_HEROKU:
        mins, secs = divmod(seconds, 60)
        logger.info(f"Cycle completed. Next scrape cycle scheduled in ~{mins}m {secs:02d}s.")

    try:
        for remaining in range(seconds, 0, -1):
            if STOP_REQUESTED:
                break
            mins, secs = divmod(remaining, 60)
            if not IS_HEROKU:
                sys.stdout.write(
                    f"\r{TermColors.DIM}⏳ Active Monitoring: Next check in {mins:02d}:{secs:02d} (Press Ctrl+C to stop)...{TermColors.RESET}"
                )
                sys.stdout.flush()
            time.sleep(1)

        if not IS_HEROKU:
            sys.stdout.write("\r" + " " * 75 + "\r")
            sys.stdout.flush()
    except KeyboardInterrupt:
        logger.info("Monitoring stopped by user.")
        STOP_REQUESTED = True


# ====================================================================
# Main Application Entry Point
# ====================================================================

if __name__ == "__main__":
    base_interval = int(os.environ.get("CHECK_INTERVAL_SECONDS", "210"))
    chat_ids = get_telegram_chat_ids()
    has_telegram = bool(os.environ.get("TELEGRAM_BOT_TOKEN") and chat_ids)
    recipients_str = f"{len(chat_ids)} recipient{'s' if len(chat_ids) != 1 else ''}"
    mode_str = f"Telegram ({recipients_str}) + Terminal Mode" if has_telegram else "Terminal-Only Fallback Mode (No Telegram credentials set)"
    has_gemini = bool(os.environ.get("GEMINI_API_KEY"))
    gemini_model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    ai_str = f"Enabled ({gemini_model} with 15 RPM guard)" if has_gemini else "Disabled (No GEMINI_API_KEY set)"
    targets = get_search_targets()
    night_mode = os.environ.get("ENABLE_NIGHT_MODE", "true").lower() == "true"
    storage_type = "Redis Remote Persistence" if _redis_client else f"Local File ({SEEN_FILE})"

    print("=" * 68)
    print(f"Willhaben Immobilien Watcher - 24/7 Active Monitoring")
    print(f"Environment       : {'Heroku Dyno' if IS_HEROKU else 'Local / Self-Hosted'}")
    print(f"Notification Mode : {mode_str}")
    print(f"AI Summary        : {ai_str}")
    print(f"Seller Filter     : {'Private Only (No Companies)' if ONLY_PRIVATE else 'All Sellers'}")
    print(f"Picture Filter    : >= {MIN_PICTURES} Pictures")
    print(f"Chrome Executable : {CHROME_PATH or 'Auto-Detect'}")
    print(f"Categories Tracked: {len(targets)}")
    print(f"Seen Storage      : {storage_type}")
    print(f"Baseline Mode     : {'Enabled' if INITIAL_BASELINE else 'Disabled'}")
    print(f"Base Interval     : {base_interval} seconds (+/- random jitter)")
    print(f"Night Mode        : {'Enabled (extended intervals 00:00-06:30)' if night_mode else 'Disabled'}")
    print("=" * 68)

    while not STOP_REQUESTED:
        try:
            run()
        except KeyboardInterrupt:
            logger.info("👋 Monitoring stopped by user interrupt.")
            break
        except Exception as e:
            logger.error(f"✗ Unexpected error during scrape cycle: {e}", exc_info=True)

        if STOP_REQUESTED:
            break

        next_delay = calculate_next_interval(base_interval)
        terminal_countdown(next_delay)

    logger.info("Watcher process exited cleanly.")
