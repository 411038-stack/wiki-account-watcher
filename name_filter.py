#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Standalone name-filter module; main.py injects its existing API/posting functions."""
import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

RULE_PAGE = "User:Foxy.bot/名稱過濾器"
CACHE_FILE = Path("data/name_filter_cache.json")
REFRESH_HOURS = 6
MAX_RULE_LENGTH = 200
REGEX_TIMEOUT_SECONDS = 0.05

try:
    import regex as safe_regex
except ImportError:
    safe_regex = None

HEADERS = ["分類 ID", "分類名稱", "分類類型", "分類啟用",
           "規則啟用", "比對方式", "比對內容", "優先級"]
METHODS = {"keywords", "exact", "regex"}
PRIORITIES = {"normal", "high"}


def utcnow():
    return datetime.now(timezone.utc)


def _strip_cell(value):
    value = value.strip()
    value = re.sub(r"<!--.*?-->", "", value, flags=re.S)
    value = re.sub(r"<[^>]+>", "", value)
    value = value.replace(chr(39) * 3, "").replace(chr(39) * 2, "")
    return value.strip()


def _split_cells(line, marker):
    line = line.strip()
    if line.startswith(marker):
        line = line[len(marker):]
    return [_strip_cell(x) for x in re.split(r"\s*\|\|\s*", line)]


def parse_rule_page(wikitext):
    """Parse the fixed eight-column table; malformed page structure is rejected."""
    if not isinstance(wikitext, str) or "{|" not in wikitext or "|}" not in wikitext:
        raise ValueError("規則頁缺少完整的 {| ... |} 表格")
    table = wikitext[wikitext.find("{|"):wikitext.find("|}") + 2]
    rows, current, header = [], None, None
    for raw in table.splitlines():
        line = raw.strip()
        if not line or line.startswith("{|") or line.startswith("|}"):
            continue
        if line.startswith("|-"):
            if current is not None:
                rows.append(current)
            current = None
        elif line.startswith("!"):
            if header is None:
                header = [_strip_cell(x) for x in re.split(r"\s*!!\s*", line[1:].strip())]
        elif line.startswith("|"):
            cells = _split_cells(line, "|")
            if current is None:
                current = cells
            else:
                current.extend(cells)
    if current is not None:
        rows.append(current)
    if header != HEADERS:
        raise ValueError("欄位順序必須是：" + "、".join(HEADERS))

    categories, rules = {}, []
    for row_number, cells in enumerate(rows, start=1):
        if len(cells) != len(HEADERS):
            raise ValueError(f"第 {row_number} 筆規則欄位數錯誤")
        item = dict(zip(HEADERS, cells))
        cid, cname = item["分類 ID"], item["分類名稱"]
        ctype_raw = item["分類類型"].strip().casefold()
        cat_on, rule_on = item["分類啟用"].strip().upper(), item["規則啟用"].strip().upper()
        method, content = item["比對方式"].strip().casefold(), item["比對內容"].strip()
        priority = item["優先級"].strip().casefold()

        if not cid or not cname:
            raise ValueError(f"第 {row_number} 筆規則缺少分類 ID 或名稱")
        if cat_on not in {"YES", "NO"} or rule_on not in {"YES", "NO"}:
            raise ValueError(f"第 {row_number} 筆啟用欄位只能是 YES 或 NO")
        if ctype_raw in {"lta", "lta 類別"}:
            ctype = "LTA"
        elif ctype_raw in {"general", "一般", "一般過濾", "非 lta"}:
            ctype = "GENERAL"
        else:
            raise ValueError(f"第 {row_number} 筆分類類型無效")

        meta = {"category_id": cid, "category_name": cname,
                "category_type": ctype, "enabled": cat_on == "YES"}
        if cid in categories and categories[cid] != meta:
            raise ValueError(f"分類 ID {cid} 的分類資料不一致")
        categories[cid] = meta

        if cat_on == "NO" or rule_on == "NO":
            continue
        if method not in METHODS:
            print(f"[NAME-FILTER-WARN] skip row {row_number}: unknown method")
            continue
        if priority not in PRIORITIES:
            print(f"[NAME-FILTER-WARN] skip row {row_number}: invalid priority")
            continue
        if not content or len(content) > MAX_RULE_LENGTH:
            print(f"[NAME-FILTER-WARN] skip row {row_number}: empty/overlong content")
            continue
        rule = {**meta, "method": method, "content": content,
                "priority": priority, "row": row_number}
        if method == "regex":
            try:
                (safe_regex or re).compile(content, (safe_regex or re).IGNORECASE)
            except Exception as exc:
                print(f"[NAME-FILTER-WARN] skip invalid regex row {row_number}: {exc}")
                continue
        rules.append(rule)
    return {"categories": list(categories.values()), "rules": rules}


def _read_page(api_call):
    data = api_call({"action": "query", "prop": "revisions",
                     "rvprop": "content", "rvslots": "main", "titles": RULE_PAGE})
    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise RuntimeError(f"規則頁不存在：{RULE_PAGE}")
    revisions = pages[0].get("revisions", [])
    if not revisions:
        raise RuntimeError("規則頁沒有可讀取版本")
    content = revisions[0].get("slots", {}).get("main", {}).get("content", "")
    return parse_rule_page(content)


def _valid_cache(data):
    if not isinstance(data, dict):
        return False
    if not isinstance(data.get("rules"), list) or not isinstance(data.get("categories"), list):
        return False
    try:
        refreshed = data["refreshed_at"]
        if not isinstance(refreshed, str):
            return False
        datetime.fromisoformat(refreshed.replace("Z", "+00:00"))
    except Exception:
        return False
    required_category = {"category_id", "category_name", "category_type", "enabled"}
    required_rule = required_category | {"method", "content", "priority", "row"}
    for category in data["categories"]:
        if not isinstance(category, dict) or not required_category.issubset(category):
            return False
        if (not isinstance(category["category_id"], str)
            or not isinstance(category["category_name"], str)
            or category["category_type"] not in {"LTA", "GENERAL"}
            or not isinstance(category["enabled"], bool)):
            return False
    for rule in data["rules"]:
        if not isinstance(rule, dict) or not required_rule.issubset(rule):
            return False
        if (rule["method"] not in METHODS
            or rule["priority"] not in PRIORITIES
            or rule["category_type"] not in {"LTA", "GENERAL"}
            or not isinstance(rule["content"], str)
            or not rule["content"] or len(rule["content"]) > MAX_RULE_LENGTH
            or not isinstance(rule["row"], int)):
            return False
    return True


def _load_cache():
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if _valid_cache(data) else None
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _save_cache(parsed):
    CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"refreshed_at": utcnow().isoformat(),
               "categories": parsed["categories"], "rules": parsed["rules"]}
    temp = CACHE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(CACHE_FILE)
    return payload


def get_rules(api_call):
    cached = _load_cache()
    if cached:
        try:
            refreshed = datetime.fromisoformat(cached["refreshed_at"].replace("Z", "+00:00"))
            if utcnow() - refreshed < timedelta(hours=REFRESH_HOURS):
                print("[NAME-FILTER] using cache; refresh not due")
                return cached
        except Exception:
            pass
    try:
        parsed = _read_page(api_call)
        fresh = _save_cache(parsed)
        print(f"[NAME-FILTER] refreshed; categories={len(parsed['categories'])}; rules={len(parsed['rules'])}")
        return fresh
    except Exception as exc:
        if cached:
            print(f"[NAME-FILTER-WARN] refresh failed; using last good cache: {exc}")
            return cached
        print(f"[NAME-FILTER-PAUSED] no valid cache; filter paused: {exc}")
        return None


def normalize_name(value):
    """Remove only agreed separators and equate full-width ASCII alphanumerics."""
    result = []
    for char in str(value):
        code = ord(char)
        if (0xFF10 <= code <= 0xFF19 or
            0xFF21 <= code <= 0xFF3A or 0xFF41 <= code <= 0xFF5A):
            char = chr(code - 0xFEE0)
        result.append(char)
    value = "".join(result).casefold()
    return re.sub(r"[ \u3000_\-.]+", "", value)


def _keyword_parts(content):
    return [x.strip() for x in re.split(r"[、,，;\n]+", content) if x.strip()]


def _matches(rule, original, normalized):
    method, content = rule["method"], rule["content"]
    if method == "keywords":
        return any(normalize_name(x) in normalized for x in _keyword_parts(content))
    if method == "exact":
        return normalize_name(content) == normalized
    if method == "regex":
        try:
            if safe_regex:
                pattern = safe_regex.compile(content, safe_regex.IGNORECASE)
                return bool(pattern.search(original, timeout=REGEX_TIMEOUT_SECONDS)
                            or pattern.search(normalized, timeout=REGEX_TIMEOUT_SECONDS))
            pattern = re.compile(content, re.IGNORECASE)
            return bool(pattern.search(original) or pattern.search(normalized))
        except TimeoutError:
            print("[NAME-FILTER-WARN] regex timeout; skipped")
        except Exception as exc:
            print(f"[NAME-FILTER-WARN] regex error: {exc}")
    return False


def find_matches(account_name, config):
    normalized = normalize_name(account_name)
    grouped = {}
    for rule in config["rules"]:
        if not _matches(rule, account_name, normalized):
            continue
        item = grouped.setdefault(rule["category_id"], {
            "category_id": rule["category_id"],
            "category_name": rule["category_name"],
            "category_type": rule["category_type"],
            "priority": "normal",
            "matched_rules": {"keywords": [], "exact": [], "regex": []},
        })
        if rule["priority"] == "high":
            item["priority"] = "high"
        item["matched_rules"][rule["method"]].append(rule["content"])
    return sorted(grouped.values(),
                  key=lambda x: (0 if x["priority"] == "high" else 1, x["category_id"]))


def build_notice(account_name, timestamp, matched):
    lta = [x for x in matched if x["category_type"] == "LTA"]
    general = [x for x in matched if x["category_type"] == "GENERAL"]
    if lta:
        links = " 或 ".join(f"[[LTA:{x['category_name']}]]" for x in lta)
        first = f"* [[User:{account_name}]] — 疑似 LTA：{links}"
    else:
        first = f"* [[User:{account_name}]]（非 LTA）— 疑似擾亂者"
    lines = ["== Foxy.bot 通知：==", first,
             f"**建立時間：** {timestamp or '未提供'}"]
    for cat in matched:
        if cat["category_type"] == "GENERAL":
            lines.append(f"**一般分類：** {cat['category_name']}（ID：{cat['category_id']}）")
        else:
            lines.append(f"**分類：** [[LTA:{cat['category_name']}]]（ID：{cat['category_id']}）")
        lines.append(f"**優先級：** {cat['priority']}")
        for method in ("keywords", "exact", "regex"):
            values = cat["matched_rules"][method]
            if values:
                lines.append(f"**{method} 命中規則：** " + "、".join(values))
    if general and lta:
        lines.append("**其他一般分類：** " + "、".join(x["category_name"] for x in general))
    lines.append("--~~~~")
    return "\n".join(lines)


def run(events, api_call, fetch_subscribers, login, post_notice, post_enabled=False):
    """Check only newly eligible events passed from main.py."""
    if not events:
        return
    config = get_rules(api_call)
    if not config:
        return
    notified = {}  # process-local dedup; never persists across runs
    subscribers = None
    login_done = False

    for event in events:
        name = event.get("account_name") or event.get("title", "").split(":", 1)[-1]
        if not name:
            continue
        matches = find_matches(name, config)
        if not matches:
            continue
        key = name.casefold()
        seen = notified.setdefault(key, set())
        fresh = [x for x in matches if x["category_id"] not in seen]
        if not fresh:
            continue
        seen.update(x["category_id"] for x in fresh)

        if subscribers is None:
            try:
                subscribers = fetch_subscribers()
            except Exception as exc:
                print(f"[NAME-FILTER-ERROR] cannot load subscribers: {exc}")
                return
        high = any(x["priority"] == "high" for x in fresh)
        message = build_notice(name, event.get("timestamp", ""), fresh)
        digest = hashlib.sha256(
            (name + "|" + "|".join(x["category_id"] for x in fresh)
             + "|" + event.get("timestamp", "")).encode("utf-8")
        ).hexdigest()[:24]

        for recipient, level in subscribers.items():
            if level == "high" and not high:
                continue
            if not post_enabled:
                print(f"[NAME-FILTER-DISABLED] matched {name}; posting switch is off")
                break
            if not login_done:
                try:
                    login()
                    login_done = True
                except Exception as exc:
                    print(f"[NAME-FILTER-ERROR] login failed: {exc}")
                    return
            marker_id = "NameFilter:" + digest
            try:
                status = post_notice(recipient, message, marker_id)
                print(f"[NAME-FILTER-{str(status).upper()}] User talk:{recipient}")
            except Exception as first_error:
                print(f"[NAME-FILTER-RETRY] first attempt failed for {recipient}: {first_error}")
                time.sleep(60)
                try:
                    status = post_notice(recipient, message, marker_id)
                    print(f"[NAME-FILTER-{str(status).upper()}] User talk:{recipient}")
                except Exception as second_error:
                    print(f"[NAME-FILTER-FAILED] second attempt failed for {recipient}: {second_error}")
