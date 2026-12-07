#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wiki Account Watcher 2.0: scheduled subscription-based monitor."""
import hashlib, json, os, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

API_URL = "https://zh.wikipedia.org/w/api.php"
USER_AGENT = os.getenv("WIKI_USER_AGENT", "WikiAccountWatcher/2.0 (set contact method)")
SUBSCRIPTION_PAGE = os.getenv("WIKI_SUBSCRIPTION_PAGE", "Wikipedia:Wiki Account Watcher/訂閱名單")
WINDOW_MINUTES = int(os.getenv("WIKI_WINDOW_MINUTES", "10"))
BURST_THRESHOLD = int(os.getenv("WIKI_BURST_THRESHOLD", "10"))
STATE_FILE = Path(os.getenv("WIKI_STATE_FILE", "data/state.json"))
POST_ENABLED = os.getenv("WIKI_POST_ENABLED", "0") == "1"
BOT_APPROVED = os.getenv("WIKI_BOT_APPROVED", "0") == "1"
BOT_USERNAME = os.getenv("WIKI_BOT_USERNAME", "").strip()
BOT_PASSWORD = os.getenv("WIKI_BOT_PASSWORD", "")

S = requests.Session()
S.headers.update({"User-Agent": USER_AGENT})


def api(params, post=False):
    params = {**params, "format": "json", "formatversion": "2"}
    r = S.post(API_URL, data=params, timeout=40) if post else S.get(API_URL, params=params, timeout=40)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"MediaWiki API error: {data['error']}")
    return data


def now():
    return datetime.now(timezone.utc)


def dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def load_state():
    if not STATE_FILE.exists():
        return {"last_logid": None, "recent_events": [], "sent_alerts": {}}
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state.setdefault("recent_events", [])
    state.setdefault("sent_alerts", {})
    return state


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def get_events_since(last_logid):
    """Follow MediaWiki continuation until the previously seen log ID is reached."""
    base = {
        "action": "query", "list": "logevents", "letype": "newusers",
        "leprop": "ids|title|type|user|timestamp|comment", "lelimit": "max",
        "ledir": "older",
    }
    continuation, collected, reached = {}, [], last_logid is None
    while True:
        data = api({**base, **continuation})
        events = data.get("query", {}).get("logevents", [])
        if not events:
            break
        for event in events:
            if last_logid is not None and int(event["logid"]) <= int(last_logid):
                reached = True
                break
            collected.append(event)
        if reached:
            break
        continuation = data.get("continue")
        if not continuation:
            break
    return sorted(collected, key=lambda e: int(e["logid"]))


def username(event):
    title = event.get("title", "")
    return title[5:] if title.startswith("User:") else (title or "(unknown)")


def fetch_subscribers():
    data = api({
        "action": "query", "prop": "revisions", "rvprop": "content",
        "rvslots": "main", "titles": SUBSCRIPTION_PAGE,
    })
    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"Subscription page does not exist: {SUBSCRIPTION_PAGE}")
    revisions = pages[0].get("revisions", [])
    if not revisions:
        raise RuntimeError("Subscription page has no readable revision")
    content = revisions[0].get("slots", {}).get("main", {}).get("content", "")
    subscribers = {}
    for line in content.splitlines():
        m = re.search(r"\[\[\s*(?:User|使用者):([^]|#]+)", line, re.I)
        if m:
            name = m.group(1).strip().replace("_", " ")
            setting = re.search(r"alerts\s*=\s*(all|high)\b", line, re.I)
            subscribers[name] = setting.group(1).lower() if setting else "all"
    return subscribers


def opted_out(name):
    data = api({
        "action": "query", "prop": "revisions", "rvprop": "content",
        "rvslots": "main", "titles": f"User talk:{name}",
    })
    pages = data.get("query", {}).get("pages", [])
    revisions = pages[0].get("revisions", []) if pages else []
    if not revisions:
        return False
    content = revisions[0].get("slots", {}).get("main", {}).get("content", "")
    text = re.sub(r"\s+", "", content).lower()
    return "{{nobots" in text or "{{bots|deny=all" in text or "{{bots|deny=wikiaccountwatcher" in text


def login():
    if not BOT_USERNAME or not BOT_PASSWORD:
        raise RuntimeError("Bot credentials are missing from GitHub Secrets")
    token = api({"action": "query", "meta": "tokens", "type": "login"})["query"]["tokens"]["logintoken"]
    result = api({
        "action": "login", "lgname": BOT_USERNAME, "lgpassword": BOT_PASSWORD, "lgtoken": token,
    }, post=True)
    if result.get("login", {}).get("result") != "Success":
        raise RuntimeError(f"Bot login failed: {result.get('login')}")


def post_notice(name, message):
    if opted_out(name):
        print(f"[SKIP opt-out] User talk:{name}")
        return
    csrf = api({"action": "query", "meta": "tokens"})["query"]["tokens"]["csrftoken"]
    result = api({
        "action": "edit", "title": f"User talk:{name}", "appendtext": "\n\n" + message + "\n",
        "summary": "Wiki Account Watcher：新帳號建立活動提醒",
        "token": csrf, "assert": "user", "maxlag": "5",
    }, post=True)
    if result.get("edit", {}).get("result") != "Success":
        raise RuntimeError(f"Edit failed for {name}: {result.get('edit')}")
    print(f"[POSTED] User talk:{name}")


def make_notice(events):
    lines = [
        "== Wiki Account Watcher：新帳號建立活動提醒 ==",
        f"最近 {WINDOW_MINUTES} 分鐘內觀察到 {len(events)} 筆新帳號建立日誌。",
        "這是活動量提示，不代表帳號違規、彼此關聯或由同一人操作；請勿單憑此提醒採取處分。",
        "", "近期日誌：",
    ]
    for e in events[-20:]:
        name = username(e).replace("[", "&#91;").replace("]", "&#93;")
        lines.append("* [[Special:Log/newusers|新帳號建立日誌]]：" + chr(39) * 3 + name + chr(39) * 3 + f"（{e.get('timestamp', '')}）")
    lines.extend(["", "請依公開紀錄及社群既有程序人工查核。", "此通知由 Wiki Account Watcher 自動產生。"])
    return "\n".join(lines)


def main():
    if POST_ENABLED and not BOT_APPROVED:
        raise SystemExit("安全停止：尚未確認機器人核准，禁止自動發布。")
    state = load_state()
    if state["last_logid"] is None:
        events = get_events_since(None)
        state["last_logid"] = max((int(e["logid"]) for e in events), default=0)
        save_state(state)
        print(f"[INIT] baseline logid={state['last_logid']}; no historical alerts")
        return

    new_events = get_events_since(state["last_logid"])
    if new_events:
        state["last_logid"] = max(int(e["logid"]) for e in new_events)
        state["recent_events"].extend({
            "logid": int(e["logid"]), "title": e.get("title", ""),
            "timestamp": e.get("timestamp", ""),
        } for e in new_events)

    # Keep longer than the 15-minute schedule plus the 10-minute detection window.
    # This lets a later run detect a burst that occurred between scheduled runs.
    retention_minutes = int(os.getenv("WIKI_RETENTION_MINUTES", "40"))
    cutoff = now() - timedelta(minutes=retention_minutes)
    recent = [e for e in state["recent_events"] if e.get("timestamp") and dt(e["timestamp"]) >= cutoff]
    state["recent_events"] = recent

    # Scan rolling windows among retained events, including events from the prior run.
    ordered = sorted(recent, key=lambda e: e["timestamp"])
    burst = None
    for end in ordered:
        end_time = dt(end["timestamp"])
        candidate = [e for e in ordered if end_time - timedelta(minutes=WINDOW_MINUTES) <= dt(e["timestamp"]) <= end_time]
        if len(candidate) >= BURST_THRESHOLD:
            burst = candidate
            break
    if not burst:
        print(f"[OK] new events={len(new_events)}; no qualifying burst")
        save_state(state)
        return

    key = hashlib.sha256(",".join(str(e["logid"]) for e in sorted(burst, key=lambda x: x["logid"])).encode()).hexdigest()[:20]
    if key in state["sent_alerts"]:
        print("[INFO] burst already processed")
        save_state(state)
        return

    subscribers = fetch_subscribers()
    notice = make_notice([
        {"logid": e["logid"], "title": "User:" + e["title"].split(":", 1)[-1], "timestamp": e["timestamp"]}
        for e in burst
    ])
    print(f"[ALERT] {len(burst)} events in rolling {WINDOW_MINUTES}-minute window; subscribers={len(subscribers)}")
    if POST_ENABLED and BOT_APPROVED and subscribers:
        login()
    for name, level in subscribers.items():
        print(f"[DRY-RUN] would notify User talk:{name} (alerts={level})")
        if POST_ENABLED and BOT_APPROVED:
            post_notice(name, notice)

    state["sent_alerts"][key] = {
        "created_at": now().isoformat(), "event_count": len(burst),
        "recipients": list(subscribers), "mode": "posted" if POST_ENABLED and BOT_APPROVED else "dry-run",
    }
    if len(state["sent_alerts"]) > 500:
        for old in sorted(state["sent_alerts"], key=lambda k: state["sent_alerts"][k]["created_at"])[:-400]:
            del state["sent_alerts"][old]
    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise
