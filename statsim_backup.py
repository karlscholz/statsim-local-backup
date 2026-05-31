#!/usr/bin/env python3
"""
StatSim VATSIM flight backup downloader

What it does:
- Backs up flights for one or more VATSIM IDs from StatSim.
- Stores ONE JSON file per flight.
- Saves each pilot's flights in a subfolder named after the VATSIM ID.
- Skips flights that already exist locally.
- Does not modify or overwrite old flight files.
- Automatically skips 30-day chunks where StatSim reports no matching flights.

Before first use:
1) Create a StatSim API key while logged in to StatSim.
2) Copy env.sample to .env next to this script.
3) Fill BACKUP_ROOT, VATSIM_IDS, and STATSIM_API_KEY in .env.
4) Double-click this file, or run: python statsim_backup.py

The script uses only Python's standard library, so no pip install is required.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

# =============================================================================
# LOCAL CONFIG
# =============================================================================

# All private/local settings are loaded from .env next to this script.
# Do not commit .env. Commit env.sample instead.
CONFIG_FILE_NAME = ".env"

BACKUP_ROOT: Path | None = None
VATSIM_IDS: list[str] = []
API_KEY_VALUE = ""
API_KEY_SOURCE = "not loaded"

# How far back to ask StatSim for flights. StatSim currently archives position data
# after about 24 months, so 760 days gives a small buffer.
DAYS_BACK = 760

# StatSim rejects date ranges above 31 days. Use 30-day chunks to stay safely below
# the limit and avoid inclusive/exclusive edge cases.
QUERY_CHUNK_DAYS = 30

# API base. Usually do not change this.
API_BASE = "https://api.statsim.net"

# Known working list endpoint shape from StatSim's validation error:
# /api/Flights/VatsimId?vatsimId=...&from=...&to=...
FLIGHTS_BY_VATSIM_ID_PATH = "/api/Flights/VatsimId"

# If the flight-list response is only a summary, the script tries common detail
# endpoints before falling back to saving the summary JSON.
TRY_DETAIL_ENDPOINTS = True

# Avoid hammering the API.
SLEEP_BETWEEN_REQUESTS_SECONDS = 0.25
REQUEST_TIMEOUT_SECONDS = 45

# Safety limit. Set to None for unlimited.
MAX_NEW_DOWNLOADS_PER_VATSIM_ID: int | None = None

# When StatSim returns JSON in a shape we do not recognize, save that response into
# _debug so we can adjust the parser without guessing.
WRITE_DEBUG_RESPONSES = True

# StatSim appears to return HTTP 404 with an empty/blank body for date chunks that
# simply contain no matching flights. Since the same endpoint returns a validation
# error for bad requests, this is treated as "zero flights for that chunk".
TREAT_404_AS_EMPTY_CHUNK = True

# =============================================================================
# END OF SETTINGS
# =============================================================================

USER_AGENT = "statsim-offline-backup/1.5 (+local python script)"
JSON_INDENT = 2

ID_KEYS = {
    "id",
    "flightid",
    "flight_id",
    "statsimid",
    "statsim_id",
    "statsimflightid",
    "flightlogid",
    "flight_log_id",
    "logid",
    "log_id",
    "sessionid",
    "session_id",
}

VATSIM_ID_KEYS = {"vatsimid", "vatsim_id", "cid", "memberid", "member_id"}

POSITION_KEYS = {
    "positions",
    "positionreports",
    "position_reports",
    "track",
    "tracks",
    "points",
    "path",
    "routepoints",
    "route_points",
    "samples",
    "replay",
}

START_TIME_KEYS = [
    "startTime",
    "start_time",
    "startedAt",
    "started_at",
    "departureTime",
    "departure_time",
    "takeoffTime",
    "takeoff_time",
    "logonTime",
    "logon_time",
    "firstSeen",
    "first_seen",
    "createdAt",
    "created_at",
    "date",
    "time",
]

CALLSIGN_KEYS = ["callsign", "callSign", "cidCallsign"]
DEP_KEYS = ["departure", "departureAirport", "departureIcao", "departureICAO", "dep", "origin", "from"]
ARR_KEYS = ["arrival", "arrivalAirport", "arrivalIcao", "arrivalICAO", "arr", "destination", "to"]
ROUTE_KEYS = {"route", "plannedroute", "planned_route"}
AIRCRAFT_KEYS = {"aircraft", "aircrafttype", "aircraft_type", "type"}

DETAIL_ENDPOINT_CANDIDATES = [
    ("/api/Flights/{flight_id}", {}),
    ("/api/Flights/Id/{flight_id}", {}),
    ("/api/Flights/FlightId/{flight_id}", {}),
    ("/api/Flights/Details/{flight_id}", {}),
    ("/api/Flights/Detail/{flight_id}", {}),
    ("/api/Flights/Replay/{flight_id}", {}),
    ("/api/Flights/Track/{flight_id}", {}),
    ("/api/Flights/Positions/{flight_id}", {}),
    ("/api/Flights", {"id": "{flight_id}"}),
    ("/api/Flights", {"flightId": "{flight_id}"}),
    ("/api/Flights/FlightId", {"id": "{flight_id}"}),
    ("/api/Flights/FlightId", {"flightId": "{flight_id}"}),
    ("/api/Flights/Detail", {"id": "{flight_id}"}),
    ("/api/Flights/Detail", {"flightId": "{flight_id}"}),
]


class StatSimError(RuntimeError):
    pass


class HttpJsonError(StatSimError):
    def __init__(self, message: str, *, status: int | None = None, url: str | None = None):
        super().__init__(message)
        self.status = status
        self.url = url


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def log(message: str) -> None:
    print(message, flush=True)


def script_dir() -> Path:
    try:
        return Path(__file__).resolve().parent
    except NameError:
        return Path.cwd()


def clean_api_key(value: str | None) -> str:
    if value is None:
        return ""
    key = value.strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in {'"', "'"}:
        key = key[1:-1].strip()
    return key


def strip_inline_comment(value: str) -> str:
    """Strip # comments from a simple .env line while respecting quotes."""
    in_quote: str | None = None
    escaped = False
    out: list[str] = []
    for ch in value:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        if ch in {"'", '"'}:
            if in_quote == ch:
                in_quote = None
            elif in_quote is None:
                in_quote = ch
            out.append(ch)
            continue
        if ch == "#" and in_quote is None:
            break
        out.append(ch)
    return "".join(out).strip()


def unquote_config_value(value: str) -> str:
    value = strip_inline_comment(value).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        value = value[1:-1]
    return value.strip()


def parse_vatsim_ids_text(value: str) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r'["\']?(\d{4,})["\']?', value):
        vatsim_id = match.group(1)
        if vatsim_id not in seen:
            seen.add(vatsim_id)
            ids.append(vatsim_id)
    return ids


def read_dotenv_config() -> tuple[Path, dict[str, Any]]:
    path = script_dir() / CONFIG_FILE_NAME
    if not path.exists():
        raise StatSimError(
            f"Missing {CONFIG_FILE_NAME}. Copy env.sample to {CONFIG_FILE_NAME} and fill in your local settings."
        )

    text = path.read_text(encoding="utf-8", errors="replace")
    config: dict[str, Any] = {}

    for key in ("BACKUP_ROOT", "STATSIM_API_KEY", "statsim_api_key"):
        match = re.search(rf"(?im)^\s*{re.escape(key)}\s*=\s*(.+?)\s*$", text)
        if match:
            config[key.upper()] = unquote_config_value(match.group(1))

    ids_block = re.search(r"(?ims)^\s*VATSIM_IDS\s*=\s*\[(.*?)\]", text)
    if ids_block:
        config["VATSIM_IDS"] = parse_vatsim_ids_text(ids_block.group(1))
    else:
        ids_line = re.search(r"(?im)^\s*VATSIM_IDS\s*=\s*(.+?)\s*$", text)
        if ids_line:
            config["VATSIM_IDS"] = parse_vatsim_ids_text(strip_inline_comment(ids_line.group(1)))

    return path, config


def load_local_config() -> Path:
    global BACKUP_ROOT, VATSIM_IDS, API_KEY_VALUE, API_KEY_SOURCE

    config_path, config = read_dotenv_config()

    root = config.get("BACKUP_ROOT")
    if root:
        BACKUP_ROOT = Path(os.path.expandvars(os.path.expanduser(str(root))))

    ids = config.get("VATSIM_IDS")
    if ids:
        VATSIM_IDS = [str(x).strip() for x in ids if str(x).strip()]

    key = config.get("STATSIM_API_KEY")
    if key:
        API_KEY_VALUE = clean_api_key(str(key))
        API_KEY_SOURCE = str(config_path)

    return config_path




def mask_key(key: str) -> str:
    if not key:
        return "<empty>"
    if len(key) <= 8:
        return key[:2] + "*" * max(0, len(key) - 4) + key[-2:]
    return key[:4] + "*" * max(4, len(key) - 8) + key[-4:]


def safe_text(value: Any, default: str = "unknown") -> str:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text)
    text = text.strip("-_.")
    return text or default


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def short_hash(value: Any, length: int = 14) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()[:length]


def make_url(path: str, params: dict[str, Any] | None = None) -> str:
    if path.startswith("http://") or path.startswith("https://"):
        url = path
    else:
        url = API_BASE.rstrip("/") + "/" + path.lstrip("/")

    clean_params: dict[str, str] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        clean_params[str(key)] = str(value)

    if clean_params:
        separator = "&" if "?" in url else "?"
        url += separator + urllib.parse.urlencode(clean_params)
    return url


def http_get_json(path_or_url: str, params: dict[str, Any] | None = None) -> Any:
    url = make_url(path_or_url, params)
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    if API_KEY_VALUE:
        headers["X-API-Key"] = API_KEY_VALUE

    request = urllib.request.Request(url, headers=headers, method="GET")

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            raw = response.read()
            status = getattr(response, "status", None)
            if status == 204 or not raw:
                return None
            text = raw.decode("utf-8", errors="replace")
            try:
                return json.loads(text)
            except json.JSONDecodeError as exc:
                raise HttpJsonError(
                    f"Response was not JSON from {url}: {exc}", status=status, url=url
                ) from exc
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(1200).decode("utf-8", errors="replace")
        except Exception:
            body = ""
        raise HttpJsonError(
            f"HTTP {exc.code} from {url}" + (f": {body}" if body else ""),
            status=exc.code,
            url=url,
        ) from exc
    except urllib.error.URLError as exc:
        raise HttpJsonError(f"Network error for {url}: {exc}", url=url) from exc


def iter_dicts(value: Any, max_depth: int = 6) -> Iterable[dict[str, Any]]:
    if max_depth < 0:
        return
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from iter_dicts(child, max_depth - 1)
    elif isinstance(value, list):
        for child in value:
            yield from iter_dicts(child, max_depth - 1)


def find_first_value(value: Any, keys: list[str] | set[str], max_depth: int = 4) -> Any | None:
    wanted = {key.lower() for key in keys}
    for item in iter_dicts(value, max_depth=max_depth):
        for key, val in item.items():
            if key.lower() in wanted and val not in (None, ""):
                return val
    return None


def has_position_data(value: Any) -> bool:
    for item in iter_dicts(value, max_depth=4):
        for key, val in item.items():
            if key.lower() in POSITION_KEYS and isinstance(val, list) and len(val) > 0:
                return True
    return False


def field_names(obj: Any) -> set[str]:
    names: set[str] = set()
    if isinstance(obj, dict):
        names.update(str(k).lower() for k in obj.keys())
        for child in obj.values():
            if isinstance(child, dict):
                names.update(str(k).lower() for k in child.keys())
    return names


def flight_record_score(obj: Any) -> int:
    if not isinstance(obj, dict):
        return 0

    keys = field_names(obj)
    score = 0

    if keys & ID_KEYS:
        score += 4
    if keys & VATSIM_ID_KEYS:
        score += 2
    if keys & {k.lower() for k in CALLSIGN_KEYS}:
        score += 5
    if keys & {k.lower() for k in DEP_KEYS}:
        score += 3
    if keys & {k.lower() for k in ARR_KEYS}:
        score += 3
    if keys & {k.lower() for k in START_TIME_KEYS}:
        score += 2
    if keys & ROUTE_KEYS:
        score += 2
    if keys & AIRCRAFT_KEYS:
        score += 2

    # Position points usually have latitude/longitude/altitude/speed but no callsign/route.
    if {"latitude", "longitude"} <= keys or {"lat", "lon"} <= keys:
        if not (keys & {k.lower() for k in CALLSIGN_KEYS}):
            score -= 8

    # Aggregate stat rows like {vatsimId, count} are not individual flights.
    aggregate_words = {"count", "total", "departures", "arrivals", "duration", "timeonline"}
    if keys & aggregate_words and not (keys & {k.lower() for k in CALLSIGN_KEYS}) and not (keys & ID_KEYS):
        score -= 5

    return score


def find_candidate_lists(value: Any, path: str = "$", max_depth: int = 7) -> list[tuple[int, str, list[Any]]]:
    if max_depth < 0:
        return []

    candidates: list[tuple[int, str, list[Any]]] = []

    if isinstance(value, list):
        if value and all(isinstance(x, dict) for x in value):
            scores = [flight_record_score(x) for x in value[:20]]
            positive = [s for s in scores if s > 0]
            if positive:
                avg = sum(positive) / len(positive)
                coverage = len(positive) / max(1, len(scores))
                total_score = int(avg * 100 + coverage * 50 + min(len(value), 100))
                candidates.append((total_score, path, value))

        for index, child in enumerate(value[:20]):
            candidates.extend(find_candidate_lists(child, f"{path}[{index}]", max_depth - 1))

    elif isinstance(value, dict):
        for key, child in value.items():
            child_path = f"{path}.{key}"
            # Prefer obvious containers a little.
            if isinstance(child, list):
                nested = find_candidate_lists(child, child_path, max_depth - 1)
                boosted: list[tuple[int, str, list[Any]]] = []
                for score, found_path, items in nested:
                    if str(key).lower() in {"flights", "flightrecords", "records", "items", "results", "data", "value"}:
                        score += 50
                    boosted.append((score, found_path, items))
                candidates.extend(boosted)
            else:
                candidates.extend(find_candidate_lists(child, child_path, max_depth - 1))

    return candidates


def extract_flights(payload: Any) -> tuple[list[Any], str]:
    """Return (flight list, explanation/path) from common or nested API response shapes."""
    if payload is None:
        return [], "empty-response"

    # Common/simple shape.
    if isinstance(payload, list):
        if not payload:
            return [], "top-level-empty-list"
        if any(flight_record_score(x) > 0 for x in payload[:20]):
            return payload, "top-level-list"

    if isinstance(payload, dict):
        for key in (
            "flights",
            "Flights",
            "flightRecords",
            "FlightRecords",
            "records",
            "Records",
            "data",
            "Data",
            "items",
            "Items",
            "results",
            "Results",
            "value",
            "Value",
        ):
            val = payload.get(key)
            if isinstance(val, list) and (not val or any(flight_record_score(x) > 0 for x in val[:20])):
                return val, f"$.{key}"

        if flight_record_score(payload) >= 6:
            return [payload], "single-flight-object"

    candidates = find_candidate_lists(payload)
    if candidates:
        candidates.sort(key=lambda item: item[0], reverse=True)
        best_score, best_path, best_items = candidates[0]
        if best_score > 0:
            return best_items, f"{best_path} (auto-detected, score={best_score})"

    raise StatSimError("Could not recognize the flight-list response shape.")


def write_debug_json(filename: str, data: Any) -> Path | None:
    if not WRITE_DEBUG_RESPONSES:
        return None
    debug_dir = BACKUP_ROOT / "_debug"
    debug_dir.mkdir(parents=True, exist_ok=True)
    path = debug_dir / filename
    with path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=JSON_INDENT, sort_keys=False, default=str)
        handle.write("\n")
    return path


def full_query_date_range() -> tuple[_dt.datetime, _dt.datetime]:
    now = utc_now()
    start = (now - _dt.timedelta(days=DAYS_BACK)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = (now + _dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, end


def iter_query_chunks() -> Iterable[tuple[_dt.datetime, _dt.datetime]]:
    start, final_end = full_query_date_range()
    if QUERY_CHUNK_DAYS < 1 or QUERY_CHUNK_DAYS > 31:
        raise StatSimError("QUERY_CHUNK_DAYS must be between 1 and 31.")

    current = start
    step = _dt.timedelta(days=QUERY_CHUNK_DAYS)
    while current < final_end:
        chunk_end = min(current + step, final_end)
        yield current, chunk_end
        current = chunk_end


def date_range_query_variants(start: _dt.datetime, end: _dt.datetime) -> list[tuple[str, str, str]]:
    return [
        ("iso-z", start.strftime("%Y-%m-%dT%H:%M:%SZ"), end.strftime("%Y-%m-%dT%H:%M:%SZ")),
        ("iso-no-z", start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S")),
        ("space-minutes", start.strftime("%Y-%m-%d %H:%M"), end.strftime("%Y-%m-%d %H:%M")),
        ("date-only", start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")),
    ]


def fetch_flights_for_chunk(
    vatsim_id: str, start: _dt.datetime, end: _dt.datetime
) -> tuple[list[Any], str]:
    last_errors: list[str] = []
    payload_debug: Any | None = None
    payload_url: str | None = None
    payload_label: str | None = None

    for label, from_value, to_value in date_range_query_variants(start, end):
        params = {"vatsimId": vatsim_id, "from": from_value, "to": to_value}
        url = make_url(FLIGHTS_BY_VATSIM_ID_PATH, params)
        try:
            payload = http_get_json(FLIGHTS_BY_VATSIM_ID_PATH, params)
            payload_debug = payload
            payload_url = url
            payload_label = label
            flights, extraction_path = extract_flights(payload)
            return flights, f"{url}  [{extraction_path}]"
        except HttpJsonError as exc:
            # Auth errors are real; do not try other date formats.
            if exc.status in {401, 403}:
                raise

            # StatSim returns 404 for some valid VATSIM/date queries with no matching flights.
            # Treat that as an empty chunk instead of aborting the whole backup run.
            if exc.status == 404 and TREAT_404_AS_EMPTY_CHUNK:
                return [], f"{url}  [404/no flights in this date chunk]"

            last_errors.append(str(exc))
            # Try the next date format for validation/parsing errors.
            if exc.status in {400, 405, 422}:
                continue
            raise
        except StatSimError as exc:
            last_errors.append(f"{url}: {exc}")
            # If the request itself succeeded but the JSON shape is unknown, stop here and dump it.
            debug_path = write_debug_json(
                f"statsim_debug_vatsimid_{safe_text(vatsim_id)}_list_response_{safe_text(payload_label)}_{start:%Y%m%d}_{end:%Y%m%d}.json",
                {"url": payload_url, "response": payload_debug},
            )
            extra = f" Saved raw response to: {debug_path}" if debug_path else ""
            raise StatSimError(
                "StatSim answered the flight-list request, but the script could not identify which JSON array contains the individual flights."
                + extra
                + " Send me that debug JSON and I can make the parser exact."
            ) from exc

    raise StatSimError(
        "Could not fetch flights for VATSIM ID "
        f"{vatsim_id} from {start:%Y-%m-%d} to {end:%Y-%m-%d}. "
        "Tried several date formats with required from/to fields. Last errors:\n- "
        + "\n- ".join(last_errors[-6:])
    )


def fetch_flight_list(vatsim_id: str) -> tuple[list[Any], str]:
    chunks = list(iter_query_chunks())
    log(
        f"Fetching {chunks[0][0]:%Y-%m-%d} to {chunks[-1][1]:%Y-%m-%d} "
        f"in {len(chunks)} chunk(s) of up to {QUERY_CHUNK_DAYS} days..."
    )

    all_flights: list[Any] = []
    seen_keys: set[str] = set()
    first_success_url: str | None = None
    last_success_url: str | None = None

    for index, (start, end) in enumerate(chunks, start=1):
        flights, url = fetch_flights_for_chunk(vatsim_id, start, end)
        if first_success_url is None:
            first_success_url = url
        last_success_url = url

        added = 0
        for flight in flights:
            flight_id, is_real_id = extract_stable_flight_id(flight)
            dedupe_key = ("id:" + flight_id) if is_real_id else ("hash:" + short_hash(flight, 24))
            if dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            all_flights.append(flight)
            added += 1

        log(
            f"  chunk {index:02d}/{len(chunks)} {start:%Y-%m-%d} to {end:%Y-%m-%d}: "
            f"{len(flights)} returned, {added} new"
        )
        time.sleep(SLEEP_BETWEEN_REQUESTS_SECONDS)

    source_summary = (
        f"{len(chunks)} chunked requests; first={first_success_url}; last={last_success_url}"
    )
    return all_flights, source_summary


def extract_stable_flight_id(flight: Any) -> tuple[str, bool]:
    """Return (stable_id, is_real_api_id)."""
    if isinstance(flight, dict):
        # Prefer top-level non-VATSIM IDs.
        for key, val in flight.items():
            lkey = key.lower()
            if lkey in ID_KEYS and lkey not in VATSIM_ID_KEYS and val not in (None, ""):
                return safe_text(val), True

        # Then nested non-VATSIM IDs.
        for item in iter_dicts(flight, max_depth=3):
            for key, val in item.items():
                lkey = key.lower()
                if lkey in ID_KEYS and lkey not in VATSIM_ID_KEYS and val not in (None, ""):
                    return safe_text(val), True

    return "h" + short_hash(flight), False


def existing_flight_ids(folder: Path) -> set[str]:
    ids: set[str] = set()
    if not folder.exists():
        return ids

    for path in folder.glob("*.json"):
        # Old format:
        # statsim_27882864_20260403T191115Z_CFG8HW_EDDP-EDDW.json
        old_match = re.match(r"^statsim_([^_]+)_", path.name)
        if old_match:
            ids.add(old_match.group(1))
            continue

        # New format:
        # 20260403T191115Z_CFG8HW_EDDP-EDDW_statsim_27882864.json
        new_match = re.search(r"_statsim_([^_.]+)\.json$", path.name)
        if new_match:
            ids.add(new_match.group(1))

    return ids


def find_detail_urls_in_flight(flight: Any) -> list[str]:
    urls: list[str] = []
    if not isinstance(flight, (dict, list)):
        return urls

    for item in iter_dicts(flight, max_depth=4):
        for key, val in item.items():
            if not isinstance(val, str):
                continue
            lkey = key.lower()
            if lkey in {"href", "url", "self", "detailurl", "detailsurl", "trackurl", "replayurl"}:
                if val.startswith("http://") or val.startswith("https://") or val.startswith("/api/"):
                    urls.append(val)

    result: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if url not in seen:
            result.append(url)
            seen.add(url)
    return result


def fill_template(value: str, *, flight_id: str | None = None) -> str:
    return value.replace("{flight_id}", flight_id or "")


def fetch_flight_detail_if_available(flight_summary: Any, flight_id: str, is_real_api_id: bool) -> tuple[Any, str]:
    if has_position_data(flight_summary):
        return flight_summary, "list-response-contained-position-data"

    if not TRY_DETAIL_ENDPOINTS or not is_real_api_id:
        return flight_summary, "saved-summary-only"

    candidate_urls = find_detail_urls_in_flight(flight_summary)
    tried: set[str] = set()

    for url in candidate_urls:
        full_url = make_url(url)
        if full_url in tried:
            continue
        tried.add(full_url)
        try:
            detail = http_get_json(url)
            return detail, full_url
        except HttpJsonError as exc:
            if exc.status in {400, 404, 405, 422}:
                continue
            raise

    for path_template, params_template in DETAIL_ENDPOINT_CANDIDATES:
        path = fill_template(path_template, flight_id=flight_id)
        params = {key: fill_template(val, flight_id=flight_id) for key, val in params_template.items()}
        full_url = make_url(path, params)
        if full_url in tried:
            continue
        tried.add(full_url)
        try:
            detail = http_get_json(path, params)
            return detail, full_url
        except HttpJsonError as exc:
            if exc.status in {400, 404, 405, 422}:
                continue
            raise

    return flight_summary, "saved-summary-only-no-detail-endpoint-found"


def parse_datetime_for_filename(value: Any) -> str:
    if value is None:
        return utc_now().strftime("%Y%m%dT%H%M%SZ")
    text = str(value).strip()
    if not text:
        return utc_now().strftime("%Y%m%dT%H%M%SZ")

    normalized = text.replace("Z", "+00:00")
    try:
        dt = _dt.datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.timezone.utc)
        dt = dt.astimezone(_dt.timezone.utc)
        return dt.strftime("%Y%m%dT%H%M%SZ")
    except Exception:
        pass

    return safe_text(text, utc_now().strftime("%Y%m%dT%H%M%SZ"))[:32]


def make_flight_filename(flight_data: Any, fallback_summary: Any, flight_id: str) -> str:
    source = flight_data if isinstance(flight_data, (dict, list)) else fallback_summary
    start_value = find_first_value(source, START_TIME_KEYS) or find_first_value(fallback_summary, START_TIME_KEYS)
    callsign = find_first_value(source, CALLSIGN_KEYS) or find_first_value(fallback_summary, CALLSIGN_KEYS)
    dep = find_first_value(source, DEP_KEYS) or find_first_value(fallback_summary, DEP_KEYS)
    arr = find_first_value(source, ARR_KEYS) or find_first_value(fallback_summary, ARR_KEYS)

    start = parse_datetime_for_filename(start_value)
    callsign_s = safe_text(callsign, "CALLSIGN")[:20]
    dep_s = safe_text(dep, "FROM")[:8]
    arr_s = safe_text(arr, "TO")[:8]
    fid_s = safe_text(flight_id)[:64]

    return f"{start}_{callsign_s}_{dep_s}-{arr_s}_statsim_{fid_s}.json"


def write_json_once(path: Path, data: Any) -> bool:
    """Write JSON without overwriting existing files. Returns True if written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return False

    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=JSON_INDENT, sort_keys=False, default=str)
        handle.write("\n")
    if path.exists():
        temp_path.unlink(missing_ok=True)
        return False
    temp_path.rename(path)
    return True


def backup_vatsim_id(vatsim_id: str) -> dict[str, int]:
    vatsim_id = safe_text(vatsim_id)
    target_folder = BACKUP_ROOT / vatsim_id
    target_folder.mkdir(parents=True, exist_ok=True)

    log(f"\n=== VATSIM ID {vatsim_id} ===")
    existing_ids = existing_flight_ids(target_folder)
    log(f"Existing local backups: {len(existing_ids)}")

    flights, list_url = fetch_flight_list(vatsim_id)
    log(f"Fetched {len(flights)} flight record(s) from: {list_url}")

    stats = {"seen": len(flights), "skipped": 0, "downloaded": 0, "failed": 0}

    for index, flight in enumerate(flights, start=1):
        flight_id, is_real_api_id = extract_stable_flight_id(flight)

        if flight_id in existing_ids:
            stats["skipped"] += 1
            continue

        if MAX_NEW_DOWNLOADS_PER_VATSIM_ID is not None and stats["downloaded"] >= MAX_NEW_DOWNLOADS_PER_VATSIM_ID:
            log(f"Reached MAX_NEW_DOWNLOADS_PER_VATSIM_ID={MAX_NEW_DOWNLOADS_PER_VATSIM_ID}; stopping this ID.")
            break

        try:
            detail, source = fetch_flight_detail_if_available(flight, flight_id, is_real_api_id)
            filename = make_flight_filename(detail, flight, flight_id)
            output_path = target_folder / filename

            if output_path.exists():
                stats["skipped"] += 1
                existing_ids.add(flight_id)
                continue

            write_json_once(output_path, detail)
            existing_ids.add(flight_id)
            stats["downloaded"] += 1
            log(f"  [{index}/{len(flights)}] saved {output_path.name}  ({source})")
            time.sleep(SLEEP_BETWEEN_REQUESTS_SECONDS)
        except Exception as exc:
            stats["failed"] += 1
            log(f"  [{index}/{len(flights)}] FAILED flight {flight_id}: {exc}")

    log(
        f"Done {vatsim_id}: downloaded={stats['downloaded']}, "
        f"skipped={stats['skipped']}, failed={stats['failed']}"
    )
    return stats


def validate_settings() -> None:
    if BACKUP_ROOT is None:
        raise StatSimError("Missing BACKUP_ROOT in .env.")

    if not VATSIM_IDS:
        raise StatSimError("Missing VATSIM_IDS in .env. Add at least one VATSIM ID.")

    if not API_KEY_VALUE:
        raise StatSimError("Missing STATSIM_API_KEY in .env.")

    if "*" in API_KEY_VALUE or "…" in API_KEY_VALUE or "..." in API_KEY_VALUE:
        raise StatSimError(
            "The configured API key looks masked/truncated. The value shown in the website's key table "
            "with stars is not usable. Create a new StatSim API key and copy the full key immediately."
        )


def print_auth_help_for_401() -> None:
    log("\nThat was an authentication failure, not a local Python/install problem.")
    log(f"Key source used by this run: {API_KEY_SOURCE}")
    log(f"Key preview used by this run: {mask_key(API_KEY_VALUE)}")
    log("Things to check:")
    log("  1) Do not use the masked key shown later in the website table, e.g. abcd****wxyz.")
    log("  2) If you created a new key, copy the full key immediately.")
    log(f"  3) Put the full key into STATSIM_API_KEY in {script_dir() / CONFIG_FILE_NAME}.")


def main() -> int:
    log("StatSim VATSIM flight backup")
    config_path = load_local_config()
    validate_settings()

    log(f"Config file: {config_path}")
    log(f"Backup folder: {BACKUP_ROOT}")
    log(f"API key source: {API_KEY_SOURCE}")
    log(f"API key preview: {mask_key(API_KEY_VALUE)}")
    log(f"Date range: last {DAYS_BACK} days, split into {QUERY_CHUNK_DAYS}-day chunks")

    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)

    total = {"seen": 0, "skipped": 0, "downloaded": 0, "failed": 0}
    for vatsim_id in VATSIM_IDS:
        if not str(vatsim_id).strip() or str(vatsim_id).strip().startswith("PUT_"):
            continue
        stats = backup_vatsim_id(str(vatsim_id).strip())
        for key in total:
            total[key] += stats[key]

    log("\n=== Total ===")
    log(
        f"Seen={total['seen']}, downloaded={total['downloaded']}, "
        f"skipped={total['skipped']}, failed={total['failed']}"
    )
    log("Finished. Existing backups were not modified.")
    return 0 if total["failed"] == 0 else 2


if __name__ == "__main__":
    exit_code = 1
    try:
        exit_code = main()
    except HttpJsonError as exc:
        log("\nERROR:")
        log(str(exc))
        if exc.status in {401, 403}:
            print_auth_help_for_401()
        else:
            log("\nDetails for debugging:")
            traceback.print_exc()
        exit_code = 1
    except Exception as exc:
        log("\nERROR:")
        log(str(exc))
        log("\nDetails for debugging:")
        traceback.print_exc()
        exit_code = 1
    finally:
        try:
            input("\nPress Enter to close...")
        except EOFError:
            pass
    sys.exit(exit_code)
