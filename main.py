#2.1.4
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import hashlib
import json
import os
import re
import sys

from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests


# ============================================================
# Configuration
# ============================================================

VERSION = "2.1.4"

API_URL = "https://zh.wikipedia.org/w/api.php"

USER_AGENT = os.getenv(
    "WIKI_USER_AGENT",
    f"WikiAccountWatcher/{VERSION} (configure contact method)"
)

SUBSCRIPTION_PAGE = os.getenv(
    "WIKI_SUBSCRIPTION_PAGE",
    "User:Foxy.bot/訂閱"
)

WINDOW_MINUTES = int(os.getenv("WIKI_WINDOW_MINUTES", "10"))
BURST_THRESHOLD = int(os.getenv("WIKI_BURST_THRESHOLD", "10"))
RETENTION_MINUTES = int(os.getenv("WIKI_RETENTION_MINUTES", "40"))
MAX_API_PAGES = int(os.getenv("WIKI_MAX_API_PAGES", "20"))

# Bound the persistent state file so old alerts/history cannot grow forever.
ALERT_RETENTION_DAYS = int(os.getenv("WIKI_ALERT_RETENTION_DAYS", "7"))
MAX_ALERTS = max(1, int(os.getenv("WIKI_MAX_ALERTS", "100")))
MAX_RUN_HISTORY = max(1, int(os.getenv("WIKI_MAX_RUN_HISTORY", "20")))

STATE_FILE = Path(os.getenv("WIKI_STATE_FILE", "data/state.json"))

# Safe defaults: the workflow must explicitly opt in, and should remain 0
# while the Wikimedia global IP block is unresolved.
POST_ENABLED = os.getenv("WIKI_POST_ENABLED", "0") == "1"
BOT_APPROVED = os.getenv("WIKI_BOT_APPROVED", "0") == "1"

BOT_USERNAME = os.getenv("WIKI_BOT_USERNAME", "").strip()
BOT_PASSWORD = os.getenv("WIKI_BOT_PASSWORD", "")

BOT_NAME = os.getenv(
    "WIKI_BOT_NAME_FOR_EXCLUSION",
    "wikiaccountwatcher"
).strip().lower()

# Hard allowlist: this program may notify this account only.
ALLOWED_RECIPIENTS = {
    "就是一隻狐狸"
}

S = requests.Session()
S.headers.update({"User-Agent": USER_AGENT})


# ============================================================
# Utility functions
# ============================================================

def now():
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def normalize_username(name):
    """Normalize a MediaWiki username for allowlist comparison."""
    return re.sub(r"\s+", " ", name.replace("_", " ").strip())


def is_allowed_recipient(name):
    normalized = normalize_username(name)
    return normalized in {
        normalize_username(item) for item in ALLOWED_RECIPIENTS
    }


def api(params, post=False):
    params = {**params, "format": "json", "formatversion": "2"}

    if post:
        response = S.post(API_URL, data=params, timeout=40)
    else:
        response = S.get(API_URL, params=params, timeout=40)

    response.raise_for_status()
    data = response.json()

    if "error" in data:
        raise RuntimeError(f"MediaWiki API error: {data['error']}")

    return data


# ============================================================
# State management
# ============================================================

def fresh_state():
    return {
        "schema_version": 2,
        "last_logid": None,
        "recent_events": [],
        "alerts": {},
        "run_history": [],
        "legacy_v20_sent_alerts": {}
    }


def load_state():
    if not STATE_FILE.exists():
        return fresh_state()

    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"state.json is not valid JSON (line {exc.lineno}, "
            f"column {exc.colno}); original file was not overwritten"
        ) from exc

    if not isinstance(state, dict):
        raise RuntimeError("state.json root must be a JSON object")

    state.setdefault("last_logid", None)
    state.setdefault("recent_events", [])
    state.setdefault("alerts", {})
    state.setdefault("run_history", [])
    state.setdefault(
        "legacy_v20_sent_alerts",
        state.pop("sent_alerts", {})
    )

    # Fail clearly instead of silently replacing malformed data.
    expected_types = {
        "recent_events": list,
        "alerts": dict,
        "run_history": list
    }
    for key, expected_type in expected_types.items():
        if not isinstance(state.get(key), expected_type):
            raise RuntimeError(
                f"Invalid state.json field '{key}': expected "
                f"{expected_type.__name__}, got "
                f"{type(state.get(key)).__name__}"
            )

    state["schema_version"] = 2
    return state


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = STATE_FILE.with_suffix(".tmp")

    # Compact JSON greatly reduces the size of the GitHub-committed state file.
    temporary_file.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            separators=(",", ":")
        ),
        encoding="utf-8"
    )
    temporary_file.replace(STATE_FILE)


# ============================================================
# Fetch new account creation events
# ============================================================

def get_events(last_logid):
    base = {
        "action": "query",
        "list": "logevents",
        "letype": "newusers",
        "leprop": "ids|title|type|user|timestamp|comment",
        "lelimit": "max",
        "ledir": "older"
    }

    continuation = {}
    result = []
    reached = last_logid is None

    for _ in range(MAX_API_PAGES):
        data = api({**base, **continuation})
        events = data.get("query", {}).get("logevents", [])

        if not events:
            break

        for event in events:
            if (
                last_logid is not None
                and int(event["logid"]) <= int(last_logid)
            ):
                reached = True
                break
            result.append(event)

        if reached:
            break

        continuation = data.get("continue")
        if not continuation:
            break
    else:
        raise RuntimeError(
            "API pagination safety limit reached; "
            "checkpoint was not advanced"
        )

    return sorted(result, key=lambda event: int(event["logid"]))


# ============================================================
# Subscription management
# ============================================================

def fetch_subscribers():
    data = api({
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": SUBSCRIPTION_PAGE
    })

    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(
            f"Subscription page missing: {SUBSCRIPTION_PAGE}"
        )

    revisions = pages[0].get("revisions", [])
    if not revisions:
        raise RuntimeError("Subscription page has no readable revision")

    content = (
        revisions[0].get("slots", {}).get("main", {}).get("content", "")
    )

    users = {}
    for line in content.splitlines():
        match = re.search(
            r"\[\[\s*(?:User|使用者):([^]|#]+)",
            line,
            re.I
        )
        if not match:
            continue

        name = normalize_username(match.group(1))
        level = re.search(r"\balerts\s*=\s*(all|high)\b", line, re.I)
        users[name] = level.group(1).lower() if level else "all"

    allowed_users = {
        name: level
        for name, level in users.items()
        if is_allowed_recipient(name)
    }

    blocked = sorted(
        name for name in users if not is_allowed_recipient(name)
    )
    for name in blocked:
        print(
            f"[BLOCKED-RECIPIENT] User talk:{name} "
            "(not in hard allowlist)"
        )

    return allowed_users


# ============================================================
# Talk page and bot exclusion
# ============================================================

def talk_text(name):
    if not is_allowed_recipient(name):
        raise RuntimeError(f"Recipient blocked by hard allowlist: {name}")

    data = api({
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": f"User talk:{name}"
    })

    pages = data.get("query", {}).get("pages", [])
    if not pages or not pages[0].get("revisions"):
        return ""

    return (
        pages[0]["revisions"][0]
        .get("slots", {}).get("main", {}).get("content", "")
    )


def opted_out(name):
    if not is_allowed_recipient(name):
        return True

    content = talk_text(name)
    templates = re.findall(
        r"\{\{\s*(nobots|bots)\b(.*?)\}\}",
        content,
        re.I | re.S
    )

    for template, arguments in templates:
        if template.lower() == "nobots":
            return True

        deny = re.search(r"\bdeny\s*=\s*([^|}]+)", arguments, re.I)
        if deny:
            denied = {
                item.strip().lower()
                for item in re.split(r"[,;]", deny.group(1))
            }
            if "all" in denied or BOT_NAME in denied:
                return True

    return False


# ============================================================
# Bot login
# ============================================================

def login():
    if not BOT_USERNAME or not BOT_PASSWORD:
        raise RuntimeError("Bot credentials missing from GitHub Secrets")

    token = api({
        "action": "query",
        "meta": "tokens",
        "type": "login"
    })["query"]["tokens"]["logintoken"]

    result = api({
        "action": "login",
        "lgname": BOT_USERNAME,
        "lgpassword": BOT_PASSWORD,
        "lgtoken": token
    }, post=True)

    if result.get("login", {}).get("result") != "Success":
        raise RuntimeError(f"Bot login failed: {result.get('login')}")


# ============================================================
# Notification generation
# ============================================================

def build_notice(events, alert_id):
    lines = [
        "== Wiki Account Watcher：新帳號建立活動提醒 ==",
        (
            f"最近 {WINDOW_MINUTES} 分鐘內觀察到 "
            f"{len(events)} 筆新帳號建立日誌。"
        ),
        (
            "這是活動量提示，不代表帳號違規、彼此關聯"
            "或由同一人操作；請勿單憑此提醒採取處分。"
        ),
        "",
        "近期日誌："
    ]

    for event in events[-20:]:
        title = event.get("title", "")
        account = title[5:] if title.startswith("User:") else title
        account = account.replace("[", "&#91;").replace("]", "&#93;")
        lines.append(
            "* [[Special:Log/newusers|新帳號建立日誌]]："
            + chr(39) * 3
            + account
            + chr(39) * 3
            + f"（{event.get('timestamp', '')}）"
        )

    lines += [
        "",
        "請依公開紀錄及社群既有程序人工查核。",
        f"<small>通知識別碼：{alert_id}</small>",
        "此通知由 Wiki Account Watcher 自動產生。"
    ]
    return "\n".join(lines)


# ============================================================
# Publish notification
# ============================================================

def post_notice(name, message, alert_id):
    if not is_allowed_recipient(name):
        raise RuntimeError(
            f"Refusing to publish to non-allowlisted recipient: {name}"
        )

    marker = f"<!-- WikiAccountWatcher:{alert_id} -->"
    if opted_out(name):
        return "skipped_opt_out"

    if marker in talk_text(name):
        return "already_present"

    token = api({
        "action": "query",
        "meta": "tokens"
    })["query"]["tokens"]["csrftoken"]

    result = api({
        "action": "edit",
        "title": f"User talk:{name}",
        "appendtext": "\n\n" + message + "\n" + marker + "\n",
        "summary": "Wiki Account Watcher：新帳號建立活動提醒",
        "token": token,
        "assert": "user",
        "maxlag": "5"
    }, post=True)

    if result.get("edit", {}).get("result") != "Success":
        raise RuntimeError(f"Edit failed: {result.get('edit')}")

    return "posted"


# ============================================================
# Burst detection
# ============================================================

def find_burst(events):
    ordered = sorted(
        events,
        key=lambda event: parse_dt(event["timestamp"])
    )

    for end_event in reversed(ordered):
        end_time = parse_dt(end_event["timestamp"])
        start_time = end_time - timedelta(minutes=WINDOW_MINUTES)
        group = [
            event for event in ordered
            if start_time <= parse_dt(event["timestamp"]) <= end_time
        ]
        if len(group) >= BURST_THRESHOLD:
            return group

    return None


# ============================================================
# Alert deduplication
# ============================================================

def find_existing_alert(state, ids):
    current = set(ids)
    for key, alert in state["alerts"].items():
        existing = set(alert.get("event_ids", []))
        if len(current & existing) >= BURST_THRESHOLD:
            return key
    return None


# ============================================================
# Process one alert
# ============================================================

def process_alert(state, burst, subscribers, alert_key=None):
    subscribers = {
        name: level
        for name, level in subscribers.items()
        if is_allowed_recipient(name)
    }

    ids = [int(event["logid"]) for event in burst]

    if alert_key is None:
        key = (
            find_existing_alert(state, ids)
            or hashlib.sha256(
                ",".join(map(str, sorted(ids))).encode()
            ).hexdigest()[:24]
        )
    else:
        key = alert_key

    alert = state["alerts"].setdefault(
        key,
        {
            "created_at": now().isoformat(),
            "event_ids": ids,
            "event_count": len(burst),
            "events": burst,
            "recipients": {}
        }
    )

    notice = build_notice(burst, key)

    for name, level in subscribers.items():
        if not is_allowed_recipient(name):
            print(f"[BLOCKED-RECIPIENT] User talk:{name}")
            continue

        recipient = alert["recipients"].setdefault(
            name,
            {"level": level, "status": "pending", "attempts": 0}
        )
        recipient["level"] = level

        # A dry-run preview is final and must never be auto-published later.
        if recipient["status"] in (
            "previewed",
            "posted",
            "already_present",
            "skipped_opt_out"
        ):
            print(
                f"[SKIP {recipient['status']}] User talk:{name}"
            )
            continue

        if not (POST_ENABLED and BOT_APPROVED):
            recipient["status"] = "previewed"
            recipient["previewed_at"] = now().isoformat()
            recipient.pop("last_error", None)
            print(
                f"[DRY-RUN] would notify User talk:{name} "
                f"(alerts={level}; status=previewed)"
            )
            continue

        recipient["attempts"] = recipient.get("attempts", 0) + 1
        recipient["last_attempt_at"] = now().isoformat()

        try:
            status = post_notice(name, notice, key)
            recipient["status"] = status
            recipient.pop("last_error", None)
            print(f"[{status.upper()}] User talk:{name}")
        except Exception as exc:
            recipient["status"] = "failed"
            recipient["last_error"] = str(exc)[:500]
            print(
                f"[RETRY-PENDING] User talk:{name}: {exc}",
                file=sys.stderr
            )

    return key


# ============================================================
# Data retention
# ============================================================

def prune(state):
    # Keep enough recent events to tolerate delayed GitHub schedules.
    event_cutoff = now() - timedelta(
        minutes=max(RETENTION_MINUTES, WINDOW_MINUTES) * 2
    )

    state["recent_events"] = [
        event for event in state["recent_events"]
        if (
            event.get("timestamp")
            and parse_dt(event["timestamp"]) >= event_cutoff
        )
    ]

    # Migrate old 2.1.2 dry-run records: a record with last_preview_at
    # was only previewed, not posted. Do not leave it pending forever or
    # accidentally publish it when a posting switch is enabled later.
    for alert in state["alerts"].values():
        for recipient in alert.get("recipients", {}).values():
            if (
                recipient.get("status") == "pending"
                and recipient.get("last_preview_at")
            ):
                recipient["status"] = "previewed"
                recipient["previewed_at"] = recipient["last_preview_at"]

    alert_cutoff = now() - timedelta(days=max(1, ALERT_RETENTION_DAYS))
    before_count = len(state["alerts"])

    retained_alerts = {}
    for key, alert in state["alerts"].items():
        try:
            created_at = parse_dt(alert["created_at"])
        except (KeyError, TypeError, ValueError):
            print(f"[PRUNE-WARN] dropping alert with invalid created_at: {key}")
            continue

        if created_at >= alert_cutoff:
            retained_alerts[key] = alert

    # Hard cap the number of retained alerts, even during prolonged failures.
    if len(retained_alerts) > MAX_ALERTS:
        newest_first = sorted(
            retained_alerts.items(),
            key=lambda item: parse_dt(item[1]["created_at"]),
            reverse=True
        )
        retained_alerts = dict(newest_first[:MAX_ALERTS])

    state["alerts"] = retained_alerts
    removed_alerts = before_count - len(retained_alerts)
    if removed_alerts:
        print(
            f"[PRUNE] removed alerts={removed_alerts}; "
            f"retained alerts={len(retained_alerts)}"
        )

    state["run_history"] = state["run_history"][-MAX_RUN_HISTORY:]


# ============================================================
# Main execution
# ============================================================

def main():
    if POST_ENABLED and not BOT_APPROVED:
        raise SystemExit(
            "Safety stop: publishing requires explicit bot approval"
        )

    state = load_state()

    # First run: establish baseline.
    if state["last_logid"] is None:
        events = get_events(None)
        state["last_logid"] = max(
            (int(event["logid"]) for event in events),
            default=0
        )
        state["run_history"].append({
            "at": now().isoformat(),
            "result": "baseline",
            "events": len(events)
        })
        prune(state)
        save_state(state)
        print(
            f"[INIT] baseline logid={state['last_logid']}; "
            "no historical alerts"
        )
        return

    # Fetch new events.
    new_events = get_events(state["last_logid"])
    if new_events:
        state["last_logid"] = max(
            int(event["logid"]) for event in new_events
        )
        state["recent_events"].extend(
            {
                "logid": int(event["logid"]),
                "title": event.get("title", ""),
                "timestamp": event.get("timestamp", "")
            }
            for event in new_events
        )

    prune(state)
    burst = find_burst(state["recent_events"])

    print(
        f"[OK] new events={len(new_events)}; "
        f"retained events={len(state['recent_events'])}"
    )

    pending = [
        alert for alert in state["alerts"].values()
        if any(
            recipient.get("status") in ("pending", "failed")
            for recipient in alert.get("recipients", {}).values()
        )
    ]

    processed_key = None

    if burst or pending:
        subscribers = fetch_subscribers()

        # Login does not publish by itself.
        if subscribers and BOT_USERNAME and BOT_PASSWORD:
            login()
            print("[LOGIN] MediaWiki API login successful")

        if burst:
            print(
                f"[ALERT] {len(burst)} events in "
                f"rolling {WINDOW_MINUTES}-minute window; "
                f"subscribers={len(subscribers)}"
            )
            processed_key = process_alert(state, burst, subscribers)
        else:
            print(
                f"[RETRY] checking pending notifications; "
                f"subscribers={len(subscribers)}"
            )

        # Retry only alerts that remain pending or failed.
        for alert_key, alert in list(state["alerts"].items()):
            if alert_key == processed_key:
                continue

            has_pending = any(
                recipient.get("status") in ("pending", "failed")
                for recipient in alert.get("recipients", {}).values()
            )
            if alert.get("events") and has_pending:
                process_alert(
                    state,
                    alert["events"],
                    subscribers,
                    alert_key=alert_key
                )
    else:
        print("[INFO] no qualifying burst or pending notifications")

    state["run_history"].append({
        "at": now().isoformat(),
        "result": "alert" if burst else ("retry" if pending else "normal"),
        "new_events": len(new_events),
        "retained_events": len(state["recent_events"])
    })

    # Run pruning again after processing to enforce caps on newly added alerts.
    prune(state)
    save_state(state)


# ============================================================
# Entry point
# ============================================================

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise
