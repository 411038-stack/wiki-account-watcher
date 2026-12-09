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

VERSION = "2.1"

API_URL = "https://zh.wikipedia.org/w/api.php"

USER_AGENT = os.getenv(
    "WIKI_USER_AGENT",
    f"WikiAccountWatcher/{VERSION} (configure contact method)"
)

SUBSCRIPTION_PAGE = os.getenv(
    "WIKI_SUBSCRIPTION_PAGE",
    "User:Foxy.bot/訂閱"
)

WINDOW_MINUTES = int(
    os.getenv("WIKI_WINDOW_MINUTES", "10")
)

BURST_THRESHOLD = int(
    os.getenv("WIKI_BURST_THRESHOLD", "10")
)

RETENTION_MINUTES = int(
    os.getenv("WIKI_RETENTION_MINUTES", "40")
)

MAX_API_PAGES = int(
    os.getenv("WIKI_MAX_API_PAGES", "20")
)

STATE_FILE = Path(
    os.getenv("WIKI_STATE_FILE", "data/state.json")
)

POST_ENABLED = (
    os.getenv("WIKI_POST_ENABLED", "0") == "1"
)

BOT_APPROVED = (
    os.getenv("WIKI_BOT_APPROVED", "0") == "1"
)

BOT_USERNAME = os.getenv(
    "WIKI_BOT_USERNAME", "Foxy.bot"
).strip()

BOT_PASSWORD = os.getenv(
    "WIKI_BOT_PASSWORD", "7i5suor9f3"
)

BOT_NAME = os.getenv(
    "WIKI_BOT_NAME_FOR_EXCLUSION",
    "wikiaccountwatcher"
).strip().lower()


S = requests.Session()

S.headers.update({
    "User-Agent": USER_AGENT
})


# ============================================================
# Utility functions
# ============================================================

def now():
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )


def api(params, post=False):

    params = {
        **params,
        "format": "json",
        "formatversion": "2"
    }

    if post:
        response = S.post(
            API_URL,
            data=params,
            timeout=40
        )
    else:
        response = S.get(
            API_URL,
            params=params,
            timeout=40
        )

    response.raise_for_status()

    data = response.json()

    if "error" in data:
        raise RuntimeError(
            f"MediaWiki API error: {data['error']}"
        )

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

    state = json.loads(
        STATE_FILE.read_text(encoding="utf-8")
    )

    state.setdefault("last_logid", None)
    state.setdefault("recent_events", [])
    state.setdefault("alerts", {})
    state.setdefault("run_history", [])

    state.setdefault(
        "legacy_v20_sent_alerts",
        state.pop("sent_alerts", {})
    )

    state["schema_version"] = 2

    return state


def save_state(state):

    STATE_FILE.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temporary_file = STATE_FILE.with_suffix(".tmp")

    temporary_file.write_text(
        json.dumps(
            state,
            ensure_ascii=False,
            indent=2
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

        data = api({
            **base,
            **continuation
        })

        events = (
            data.get("query", {})
            .get("logevents", [])
        )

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

    return sorted(
        result,
        key=lambda event: int(event["logid"])
    )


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

    pages = (
        data.get("query", {})
        .get("pages", [])
    )

    if not pages or pages[0].get("missing"):

        raise RuntimeError(
            f"Subscription page missing: {SUBSCRIPTION_PAGE}"
        )

    revisions = pages[0].get("revisions", [])

    if not revisions:

        raise RuntimeError(
            "Subscription page has no readable revision"
        )

    content = (
        revisions[0]
        .get("slots", {})
        .get("main", {})
        .get("content", "")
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

        name = (
            match.group(1)
            .strip()
            .replace("_", " ")
        )

        level = re.search(
            r"\balerts\s*=\s*(all|high)\b",
            line,
            re.I
        )

        users[name] = (
            level.group(1).lower()
            if level
            else "all"
        )

    return users


# ============================================================
# Talk page and bot exclusion
# ============================================================

def talk_text(name):

    data = api({
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": f"User talk:{name}"
    })

    pages = (
        data.get("query", {})
        .get("pages", [])
    )

    if not pages or not pages[0].get("revisions"):
        return ""

    return (
        pages[0]["revisions"][0]
        .get("slots", {})
        .get("main", {})
        .get("content", "")
    )


def opted_out(name):

    content = talk_text(name)

    templates = re.findall(
        r"\{\{\s*(nobots|bots)\b(.*?)\}\}",
        content,
        re.I | re.S
    )

    for template, arguments in templates:

        if template.lower() == "nobots":
            return True

        deny = re.search(
            r"\bdeny\s*=\s*([^|}]+)",
            arguments,
            re.I
        )

        if deny:

            denied = {
                item.strip().lower()
                for item in re.split(
                    r"[,;]",
                    deny.group(1)
                )
            }

            if (
                "all" in denied
                or BOT_NAME in denied
            ):
                return True

    return False


# ============================================================
# Bot login
# ============================================================

def login():

    if not BOT_USERNAME or not BOT_PASSWORD:

        raise RuntimeError(
            "Bot credentials missing from GitHub Secrets"
        )

    token = (
        api({
            "action": "query",
            "meta": "tokens",
            "type": "login"
        })
        ["query"]["tokens"]["logintoken"]
    )

    result = api(
        {
            "action": "login",
            "lgname": BOT_USERNAME,
            "lgpassword": BOT_PASSWORD,
            "lgtoken": token
        },
        post=True
    )

    if result.get("login", {}).get("result") != "Success":

        raise RuntimeError(
            f"Bot login failed: {result.get('login')}"
        )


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

        account = (
            title[5:]
            if title.startswith("User:")
            else title
        )

        account = (
            account
            .replace("[", "&#91;")
            .replace("]", "&#93;")
        )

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

    marker = (
        f"<!-- WikiAccountWatcher:{alert_id} -->"
    )

    if opted_out(name):
        return "skipped_opt_out"

    if marker in talk_text(name):
        return "already_present"

    token = (
        api({
            "action": "query",
            "meta": "tokens"
        })
        ["query"]["tokens"]["csrftoken"]
    )

    result = api(
        {
            "action": "edit",
            "title": f"User talk:{name}",
            "appendtext": (
                "\n\n"
                + message
                + "\n"
                + marker
                + "\n"
            ),
            "summary": (
                "Wiki Account Watcher："
                "新帳號建立活動提醒"
            ),
            "token": token,
            "assert": "user",
            "maxlag": "5"
        },
        post=True
    )

    if result.get("edit", {}).get("result") != "Success":

        raise RuntimeError(
            f"Edit failed: {result.get('edit')}"
        )

    return "posted"


# ============================================================
# Burst detection
# ============================================================

def find_burst(events):

    ordered = sorted(
        events,
        key=lambda event: parse_dt(event["timestamp"])
    )

    # Search newest windows first.
    for end_event in reversed(ordered):

        end_time = parse_dt(
            end_event["timestamp"]
        )

        start_time = (
            end_time
            - timedelta(minutes=WINDOW_MINUTES)
        )

        group = [
            event
            for event in ordered
            if (
                start_time
                <= parse_dt(event["timestamp"])
                <= end_time
            )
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

        existing = set(
            alert.get("event_ids", [])
        )

        if (
            len(current & existing)
            >= BURST_THRESHOLD
        ):
            return key

    return None


# ============================================================
# Process one alert
# ============================================================

def process_alert(
    state,
    burst,
    subscribers,
    alert_key=None
):

    ids = [
        int(event["logid"])
        for event in burst
    ]

    # A supplied key means this is an existing alert retry.
    if alert_key is None:

        key = (
            find_existing_alert(state, ids)
            or hashlib.sha256(
                ",".join(
                    map(str, sorted(ids))
                ).encode()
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

    notice = build_notice(
        burst,
        key
    )

    for name, level in subscribers.items():

        recipient = alert["recipients"].setdefault(
            name,
            {
                "level": level,
                "status": "pending",
                "attempts": 0
            }
        )

        recipient["level"] = level

        if recipient["status"] in (
            "posted",
            "already_present",
            "skipped_opt_out"
        ):

            print(
                f"[SKIP {recipient['status']}] "
                f"User talk:{name}"
            )

            continue

        # Safe dry-run mode.
        if not (POST_ENABLED and BOT_APPROVED):

            recipient["last_preview_at"] = (
                now().isoformat()
            )

            print(
                f"[DRY-RUN] would notify "
                f"User talk:{name} "
                f"(alerts={level}; "
                f"status={recipient['status']})"
            )

            continue

        recipient["attempts"] += 1

        recipient["last_attempt_at"] = (
            now().isoformat()
        )

        try:

            status = post_notice(
                name,
                notice,
                key
            )

            recipient["status"] = status

            recipient.pop(
                "last_error",
                None
            )

            print(
                f"[{status.upper()}] "
                f"User talk:{name}"
            )

        except Exception as exc:

            recipient["status"] = "failed"

            recipient["last_error"] = str(exc)[:500]

            print(
                f"[RETRY-PENDING] "
                f"User talk:{name}: {exc}",
                file=sys.stderr
            )

    return key


# ============================================================
# Data retention
# ============================================================

def prune(state):

    cutoff = (
        now()
        - timedelta(
            minutes=max(
                RETENTION_MINUTES,
                WINDOW_MINUTES
            ) * 2
        )
    )

    state["recent_events"] = [
        event
        for event in state["recent_events"]
        if (
            event.get("timestamp")
            and parse_dt(event["timestamp"]) >= cutoff
        )
    ]

    alert_cutoff = (
        now() - timedelta(days=7)
    )

    state["alerts"] = {
        key: alert
        for key, alert in state["alerts"].items()
        if (
            parse_dt(alert["created_at"]) >= alert_cutoff
            or any(
                recipient.get("status")
                in ("pending", "failed")
                for recipient in alert.get(
                    "recipients", {}
                ).values()
            )
        )
    }

    state["run_history"] = (
        state["run_history"][-100:]
    )


# ============================================================
# Main execution
# ============================================================

def main():

    # Safety stop: publishing requires explicit approval.
    if POST_ENABLED and not BOT_APPROVED:

        raise SystemExit(
            "Safety stop: publishing requires explicit bot approval"
        )

    state = load_state()

    # --------------------------------------------------------
    # First run: establish baseline
    # --------------------------------------------------------

    if state["last_logid"] is None:

        events = get_events(None)

        state["last_logid"] = max(
            (
                int(event["logid"])
                for event in events
            ),
            default=0
        )

        state["run_history"].append({
            "at": now().isoformat(),
            "result": "baseline",
            "events": len(events)
        })

        save_state(state)

        print(
            f"[INIT] baseline logid="
            f"{state['last_logid']}; "
            "no historical alerts"
        )

        return

    # --------------------------------------------------------
    # Fetch new events
    # --------------------------------------------------------

    new_events = get_events(
        state["last_logid"]
    )

    if new_events:

        state["last_logid"] = max(
            int(event["logid"])
            for event in new_events
        )

        state["recent_events"].extend(
            {
                "logid": int(event["logid"]),
                "title": event.get("title", ""),
                "timestamp": event.get("timestamp", "")
            }
            for event in new_events
        )

    # --------------------------------------------------------
    # Clean old data and detect bursts
    # --------------------------------------------------------

    prune(state)

    burst = find_burst(
        state["recent_events"]
    )

    print(
        f"[OK] new events={len(new_events)}; "
        f"retained events={len(state['recent_events'])}"
    )

    # --------------------------------------------------------
    # Find pending notifications
    # --------------------------------------------------------

    pending = [
        alert
        for alert in state["alerts"].values()
        if any(
            recipient.get("status")
            in ("pending", "failed")
            for recipient in alert.get(
                "recipients", {}
            ).values()
        )
    ]

    processed_key = None

    # --------------------------------------------------------
    # Process alerts and retries
    # --------------------------------------------------------

    if burst or pending:

        subscribers = fetch_subscribers()

        # Test Bot Password login in both dry-run and
        # approved publishing modes. This does not publish
        # anything by itself.
        if subscribers and BOT_USERNAME and BOT_PASSWORD:
            login()
            print("[LOGIN] MediaWiki API login successful")

        # Process the newest detected burst.
        if burst:

            print(
                f"[ALERT] {len(burst)} events in "
                f"rolling {WINDOW_MINUTES}-minute window; "
                f"subscribers={len(subscribers)}"
            )

            processed_key = process_alert(
                state,
                burst,
                subscribers
            )

        else:

            print(
                f"[RETRY] checking pending notifications; "
                f"subscribers={len(subscribers)}"
            )

        # Retry older alerts.
        # Skip the alert already processed above.
        for alert_key, alert in list(
            state["alerts"].items()
        ):

            if alert_key == processed_key:
                continue

            has_pending = any(
                recipient.get("status")
                in ("pending", "failed")
                for recipient in alert.get(
                    "recipients", {}
                ).values()
            )

            if alert.get("events") and has_pending:

                process_alert(
                    state,
                    alert["events"],
                    subscribers,
                    alert_key=alert_key
                )

    else:

        print(
            "[INFO] no qualifying burst "
            "or pending notifications"
        )

    # --------------------------------------------------------
    # Save state
    # --------------------------------------------------------

    state["run_history"].append({
        "at": now().isoformat(),
        "result": (
            "alert"
            if burst
            else (
                "retry"
                if pending
                else "normal"
            )
        ),
        "new_events": len(new_events),
        "retained_events": len(
            state["recent_events"]
        )
    })

    save_state(state)


# ============================================================
# Entry point
# ============================================================

if __name__ == "__main__":

    try:

        main()

    except Exception as exc:

        print(
            f"[ERROR] {exc}",
            file=sys.stderr
        )

        raise
