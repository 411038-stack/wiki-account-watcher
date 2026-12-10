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

VERSION = "2.1.3"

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

MAX_RETRY_ATTEMPTS = int(
    os.getenv("WIKI_MAX_RETRY_ATTEMPTS", "5")
)

RETRY_COOLDOWN_SECONDS = int(
    os.getenv("WIKI_RETRY_COOLDOWN_SECONDS", "300")
)

STATE_FILE = Path(
    os.getenv("WIKI_STATE_FILE", "data/state.json")
)

POST_ENABLED = (
    os.getenv("WIKI_POST_ENABLED", "1") == "1"
)

BOT_APPROVED = (
    os.getenv("WIKI_BOT_APPROVED", "1") == "1"
)

BOT_USERNAME = os.getenv(
    "WIKI_BOT_USERNAME", ""
).strip()

BOT_PASSWORD = os.getenv(
    "WIKI_BOT_PASSWORD", ""
)

BOT_NAME = os.getenv(
    "WIKI_BOT_NAME_FOR_EXCLUSION",
    "wikiaccountwatcher"
).strip().lower()

# Hard allowlist: this program may notify this account only.
# Do not replace this with the subscription-page contents.
ALLOWED_RECIPIENTS = {
    "就是一隻狐狸"
}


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
    if not value or not isinstance(value, str):
        raise ValueError(f"Invalid timestamp value: {value!r}")
    return datetime.fromisoformat(
        value.replace("Z", "+00:00")
    )


def normalize_username(name):
    """Normalize a MediaWiki username for allowlist comparison."""
    return re.sub(r"\s+", " ", name.replace("_", " ").strip())


def is_allowed_recipient(name):
    normalized = normalize_username(name)
    return normalized in {
        normalize_username(item)
        for item in ALLOWED_RECIPIENTS
    }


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

        name = normalize_username(match.group(1))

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

    # Enforce the hard allowlist independently of the page.
    allowed_users = {
        name: level
        for name, level in users.items()
        if is_allowed_recipient(name)
    }

    blocked = sorted(
        name for name in users
        if not is_allowed_recipient(name)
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
        raise RuntimeError(
            f"Recipient blocked by hard allowlist: {name}"
        )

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


def is_opted_out_text(content):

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


def opted_out(name):

    if not is_allowed_recipient(name):
        return True

    return is_opted_out_text(talk_text(name))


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

def build_notice(events, alert_id, window_minutes=WINDOW_MINUTES):

    lines = [
        "== Wiki Account Watcher：新帳號建立活動提醒 ==",

        (
            f"最近 {window_minutes} 分鐘內觀察到 "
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

    # Defense in depth: never edit a page outside the allowlist.
    if not is_allowed_recipient(name):
        raise RuntimeError(
            f"Refusing to publish to non-allowlisted recipient: {name}"
        )

    marker = (
        f"<!-- WikiAccountWatcher:{alert_id} -->"
    )

    content = talk_text(name)

    if is_opted_out_text(content):
        return "skipped_opt_out"

    if marker in content:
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

return (
    "posted"
)
