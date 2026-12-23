"""Passwordless accounts with email magic links.

The account only stores the minimum needed to sync the browser features that
already exist: watchlist (including target prices), saved builds, the selected
retail region and a small set of preferences. Magic-link and session tokens are
stored as SHA-256 hashes, never in plaintext.
"""

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from contextlib import nullcontext
from datetime import datetime, timezone

from lib import redis as upstash
import alerts as alert_suppression
import mailer

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
STORE_FILE = os.path.join(DATA_DIR, "accounts.json")
STORE_KEY = "pcparts:accounts"
SESSION_COOKIE = "pcparts_session"
MAGIC_TTL = 20 * 60
SESSION_TTL = 30 * 86400
MAGIC_EMAIL_COOLDOWN = 5 * 60
MAGIC_EMAILS_PER_DAY = 20
MAX_MAGIC_SENDS = 20
MAX_ACCOUNTS = 20000
MAX_SESSIONS = 5
MAX_WATCHLIST = 200
MAX_BUILDS = 20
MAX_STATE_BYTES = 250_000
REGION_CODES = {"us", "uk", "ca", "au", "de", "fr", "es", "it", "in", "nz", "ie", "be", "se"}
CATEGORY_CODES = {
    "cpu", "gpu", "memory", "storage", "psu", "motherboard", "case",
    "cooler", "prebuilt", "monitor", "keyboard", "mouse", "headphones",
    "network", "ups", "sound", "webcam", "speakers", "external_storage",
    "router", "thermal_paste", "surge_protector",
}
_LOCK = threading.RLock()
logger = logging.getLogger(__name__)


def _store_lock():
    # Do not hold the module lock while Upstash HTTP calls are in flight.
    return nullcontext() if upstash.configured() else _LOCK


def _now():
    return time.time()


def _hash(value):
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def _normalise_email(value):
    return " ".join(str(value or "").strip().lower().split())[:200]


def _valid_email(email):
    return bool(
        email
        and len(email) <= 200
        and "@" in email
        and "." in email.rsplit("@", 1)[-1]
        and " " not in email
    )


def _load_strict():
    """Return the account list, or None when the store cannot be read safely."""
    if upstash.configured():
        try:
            data = upstash.get_json_strict(STORE_KEY)
        except Exception as exc:
            logger.warning("account store read failed: %s", exc)
            return None
        if data is None:
            return []
        if not isinstance(data, list):
            logger.warning(
                "account store has unexpected shape: %s", type(data).__name__
            )
            return None
        return [item for item in data if isinstance(item, dict)]
    try:
        with open(STORE_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, list):
            logger.warning("account file has unexpected shape: %s", type(data).__name__)
            return None
        return [item for item in data if isinstance(item, dict)]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None


def _save(records):
    records = records[-MAX_ACCOUNTS:]
    if upstash.configured():
        try:
            upstash.set_json(STORE_KEY, records)
            return True
        except Exception as exc:
            logger.warning("account store write failed: %s", exc)
            return False
    try:
        os.makedirs(os.path.dirname(STORE_FILE), exist_ok=True)
        temporary = STORE_FILE + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(records, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, STORE_FILE)
        return True
    except OSError as exc:
        logger.warning("account file write failed: %s", exc)
        return False


def _empty_state():
    return {
        "region": "us", "region_set": False, "watchlist": [],
        "saved_builds": [], "alerts_opt_in": False,
    }


def _sanitise_state(raw):
    if not isinstance(raw, dict):
        return _empty_state()
    state = _empty_state()
    region = str(raw.get("region") or "").lower()[:5]
    if region in REGION_CODES:
        state["region"] = region
    state["region_set"] = bool(raw.get("region_set"))
    state["alerts_opt_in"] = bool(raw.get("alerts_opt_in"))
    watchlist = []
    seen = set()
    for item in raw.get("watchlist") or []:
        if not isinstance(item, dict) or len(watchlist) >= MAX_WATCHLIST:
            continue
        cat = str(item.get("cat") or "").strip().lower()
        name = " ".join(str(item.get("name") or "").split())[:200]
        if cat not in CATEGORY_CODES or not name:
            continue
        key = (cat, name.lower())
        if key in seen:
            continue
        seen.add(key)
        try:
            threshold = float(item.get("threshold"))
            if threshold <= 0 or threshold > 100000:
                threshold = None
        except (TypeError, ValueError):
            threshold = None
        watchlist.append({"cat": cat, "name": name, "threshold": threshold})
    state["watchlist"] = watchlist
    builds = []
    seen_builds = set()
    for build in raw.get("saved_builds") or []:
        if not isinstance(build, dict) or len(builds) >= MAX_BUILDS:
            continue
        name = " ".join(str(build.get("name") or "").split())[:120]
        if not name or name.lower() in seen_builds:
            continue
        seen_builds.add(name.lower())
        selections = {}
        source = build.get("selections") if isinstance(build.get("selections"), dict) else {}
        for cat, value in source.items():
            cat = str(cat or "").strip().lower()
            value = " ".join(str(value or "").split())[:240]
            if cat in CATEGORY_CODES and value:
                selections[cat] = value
        try:
            total = round(float(build.get("total") or 0), 2)
        except (TypeError, ValueError):
            total = 0.0
        builds.append({
            "name": name,
            "savedAt": " ".join(str(build.get("savedAt") or "").split())[:60],
            "total": total,
            "selections": selections,
        })
    state["saved_builds"] = builds
    if len(json.dumps(state, ensure_ascii=False)) > MAX_STATE_BYTES:
        state["saved_builds"] = []
    return state


def public_state(record):
    if not record:
        return None
    state = _sanitise_state(record.get("state"))
    return {"email": record.get("email") or "", "state": state}


def suppress(email, persist=True):
    """Mark an account address suppressed after a bounce/complaint."""
    email = _normalise_email(email)
    if not email:
        return True
    if persist and alert_suppression.suppress(email, reason="account") is None:
        return False
    with _store_lock():
        records = _load_strict()
        if records is None:
            return False
        changed = False
        now = _now()
        for record in records:
            if record.get("email") == email:
                record["suppressed"] = True
                record["updated_at"] = now
                record.pop("magic_hash", None)
                record.pop("magic_expires", None)
                record["sessions"] = []
                changed = True
        if changed:
            return _save(records)
        return True


def request_magic(email, base_url):
    """Create a one-time link and email it. Returns False if delivery fails."""
    email = _normalise_email(email)
    if not _valid_email(email) or not mailer.enabled():
        return False
    if alert_suppression.is_suppressed(email):
        return False
    token = secrets.token_urlsafe(32)
    reserved_hash = _hash(token)
    now = _now()
    previous = None
    with _store_lock():
        records = _load_strict()
        if records is None:
            return False
        record = next((item for item in records if item.get("email") == email), None)
        if record is not None and record.get("suppressed"):
            return False
        day_ago = now - 86400
        sends = []
        if record is not None:
            for value in record.get("magic_sends") or []:
                try:
                    sent_at = float(value)
                except (TypeError, ValueError):
                    continue
                if sent_at >= day_ago:
                    sends.append(sent_at)
            legacy = record.get("magic_sent_at")
            if legacy is not None:
                try:
                    sent_at = float(legacy)
                except (TypeError, ValueError):
                    sent_at = 0.0
                if sent_at >= day_ago and sent_at not in sends:
                    sends.append(sent_at)
            sends.sort()
            email_allowed = (
                len(sends) < MAGIC_EMAILS_PER_DAY
                and (not sends or now - max(sends) >= MAGIC_EMAIL_COOLDOWN)
            )
            if not email_allowed:
                return False
        if record is None:
            if len(records) >= MAX_ACCOUNTS:
                return False
            record = {
                "id": secrets.token_hex(8),
                "email": email,
                "created_at": now,
                "state": _empty_state(),
                "sessions": [],
            }
            records.append(record)
        else:
            previous = dict(record)
        record["magic_hash"] = reserved_hash
        record["magic_expires"] = now + MAGIC_TTL
        record["magic_sent_at"] = now
        record["magic_sends"] = (sends + [now])[-MAX_MAGIC_SENDS:]
        record["updated_at"] = now
        if not _save(records):
            return False
    root = str(base_url or "").rstrip("/")
    link = f"{root}/account/verify?token={token}"
    text = (
        "Sign in to PC Parts Deal Finder.\n\n"
        f"{link}\n\n"
        "The link expires in 20 minutes and can be used once. "
        "If you did not request it, ignore this email.\n"
    )
    body = (
        "<p>Sign in to PC Parts Deal Finder.</p>"
        f"<p><a href=\"{mailer.escape(link)}\">Sign in</a></p>"
        "<p class=\"small\">The link expires in 20 minutes and can be used once. "
        "If you did not request it, ignore this email.</p>"
    )
    try:
        sent = bool(
            mailer.send(email, "Your PC Parts Deal Finder sign-in link", body, text)
        )
    except Exception:
        sent = False
    if not sent:
        # A provider failure must not reserve the per-address cooldown or leave
        # an unusable one-time hash attached to the account.
        with _store_lock():
            try:
                current = _load_strict()
                if current is not None:
                    restored = []
                    for item in current:
                        if (item.get("email") == email
                                and item.get("magic_hash") == reserved_hash):
                            if previous is not None:
                                restored.append(previous)
                        else:
                            restored.append(item)
                    _save(restored)
            except Exception:
                pass
        return False
    return True


def verify_magic(token):
    """Return (record, session_token) for a valid one-time link."""
    token = str(token or "")
    if not token:
        return None, None
    digest = _hash(token)
    now = _now()
    with _store_lock():
        records = _load_strict()
        if records is None:
            return None, None
        for record in records:
            if not record.get("magic_hash") or float(record.get("magic_expires") or 0) < now:
                continue
            if not secrets.compare_digest(str(record.get("magic_hash")), digest):
                continue
            record.pop("magic_hash", None)
            record.pop("magic_expires", None)
            session_token = secrets.token_urlsafe(32)
            sessions = [
                item for item in record.get("sessions") or []
                if isinstance(item, dict) and float(item.get("expires") or 0) > now
            ]
            sessions.append({"hash": _hash(session_token), "expires": now + SESSION_TTL})
            record["sessions"] = sessions[-MAX_SESSIONS:]
            record["updated_at"] = now
            if _save(records):
                return record, session_token
            return None, None
    return None, None


def lookup_session(token):
    token = str(token or "")
    if not token:
        return None
    digest = _hash(token)
    now = _now()
    with _store_lock():
        records = _load_strict()
        if not records:
            return None
        for record in records:
            for item in record.get("sessions") or []:
                if not isinstance(item, dict):
                    continue
                if float(item.get("expires") or 0) <= now:
                    continue
                if secrets.compare_digest(str(item.get("hash") or ""), digest):
                    return record
    return None


def save_state(token, raw_state):
    record = lookup_session(token)
    if not record:
        return None
    with _store_lock():
        records = _load_strict()
        if records is None:
            return None
        for item in records:
            if item.get("id") == record.get("id"):
                item["state"] = _sanitise_state(raw_state)
                item["updated_at"] = _now()
                if not _save(records):
                    return None
                return public_state(item)
    return None


def logout(token):
    digest = _hash(token)
    with _store_lock():
        records = _load_strict()
        if not records:
            return False
        changed = False
        for record in records:
            kept = [
                item for item in record.get("sessions") or []
                if isinstance(item, dict)
                and not secrets.compare_digest(str(item.get("hash") or ""), digest)
            ]
            if len(kept) != len(record.get("sessions") or []):
                record["sessions"] = kept
                changed = True
        if changed:
            _save(records)
        return changed


def account_count(now=None):
    records = _load_strict() or []
    return sum(1 for item in records if item.get("email"))


def iso(ts):
    return datetime.fromtimestamp(float(ts or 0), tz=timezone.utc).isoformat()
