#3.0.0
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import functools
import hashlib
import json
import os
import re
import sys
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ============================================================
# Configuration
# ============================================================

VERSION = "3.0.2"
API_URL = "https://zh.wikipedia.org/w/api.php"

USER_AGENT = os.getenv(
    "WIKI_USER_AGENT",
    f"WikiAccountWatcher/{VERSION} (https://github.com/411038-stack/wiki-account-watcher)"
)
SUBSCRIPTION_PAGE = os.getenv(
    "WIKI_SUBSCRIPTION_PAGE", "User:Foxy.bot/訂閱"
)

WINDOW_MINUTES = int(os.getenv("WIKI_WINDOW_MINUTES", "10"))
BURST_THRESHOLD = int(os.getenv("WIKI_BURST_THRESHOLD", "10"))
RETENTION_MINUTES = int(os.getenv("WIKI_RETENTION_MINUTES", "40"))
MAX_API_PAGES = int(os.getenv("WIKI_MAX_API_PAGES", "20"))
MAX_API_RETRIES = max(0, int(os.getenv("WIKI_MAX_API_RETRIES", "4")))
MAX_RETRY_WAIT_SECONDS = max(
    5, int(os.getenv("WIKI_MAX_RETRY_WAIT_SECONDS", "120"))
)

ALERT_RETENTION_DAYS = int(os.getenv("WIKI_ALERT_RETENTION_DAYS", "7"))
MAX_ALERTS = max(1, int(os.getenv("WIKI_MAX_ALERTS", "100")))
MAX_RUN_HISTORY = max(1, int(os.getenv("WIKI_MAX_RUN_HISTORY", "20")))
STATE_FILE = Path(os.getenv("WIKI_STATE_FILE", "data/state.json"))

POST_ENABLED = os.getenv("WIKI_POST_ENABLED", "1") == "1"
BOT_APPROVED = os.getenv("WIKI_BOT_APPROVED", "1") == "1"
BOT_USERNAME = os.getenv("WIKI_BOT_USERNAME", "").strip()
BOT_PASSWORD = os.getenv("WIKI_BOT_PASSWORD", "")
BOT_NAME = os.getenv(
    "WIKI_BOT_NAME_FOR_EXCLUSION", "wikiaccountwatcher"
).strip().lower()

ALLOWED_RECIPIENTS = {"就是一隻狐狸", "溿","ChemicalCatalyst", "jdjeqtic"}
TEMP_ACCOUNT_RE = re.compile(r"^~\d{4}-\d+(?:-\d+)*$")
STATE_SCHEMA_VERSION = 4

S = requests.Session()
S.headers.update({"User-Agent": USER_AGENT})

# ============================================================
# Built-in name filtering and rule cache
# ============================================================

RULE_PAGE = "User:Foxy.bot/名稱過濾器"
CACHE_FILE = STATE_FILE.parent / "name_filter_cache.json"
REFRESH_HOURS = 6
MAX_RULE_LENGTH = 200
REGEX_TIMEOUT_SECONDS = 0.05

try:
    import regex as safe_regex
except ImportError:
    safe_regex = None

REGEX_CANARIES = ("Alice", "王小明", "Bob 42")


def compile_rule(content):
    if not content:
        raise ValueError("empty pattern")
    if len(content) > MAX_RULE_LENGTH:
        raise ValueError("pattern too long")
    if safe_regex is None:
        raise ValueError("regex package unavailable")
    pattern = safe_regex.compile(content, safe_regex.IGNORECASE)
    timeout = REGEX_TIMEOUT_SECONDS
    if pattern.search("", timeout=timeout) or all(
            pattern.search(name, timeout=timeout) for name in REGEX_CANARIES):
        raise ValueError("pattern too broad")
    return pattern

HEADERS = ["分類 ID", "分類名稱", "分類類型", "分類啟用",
           "規則啟用", "比對方式", "比對內容", "優先級"]
EXCLUSION_HEADERS = [
    "排除 ID", "排除啟用", "適用分類 ID", "比對方式", "排除內容", "備註"
]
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


def parse_exclusion_table(wikitext, category_ids):
    """Parse the optional exclusion table; reject malformed present sections."""
    heading = "== 排除名單 =="
    if heading not in wikitext:
        return []

    section = wikitext.split(heading, 1)[1]
    next_heading = re.search(r"(?m)^==[^=].*?==\s*$", section)
    if next_heading:
        section = section[:next_heading.start()]

    start = section.find("{|")
    if start < 0:
        raise ValueError("排除名單區段缺少表格")
    end = section.find("|}", start)
    if end < 0:
        raise ValueError("排除名單表格未正確結束")

    table = section[start:end + 2]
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
                header = [
                    _strip_cell(x)
                    for x in re.split(r"\s*!!\s*", line[1:].strip())
                ]
        elif line.startswith("|"):
            cells = _split_cells(line, "|")
            if current is None:
                current = cells
            else:
                current.extend(cells)

    if current is not None:
        rows.append(current)

    if header != EXCLUSION_HEADERS:
        raise ValueError(
            "排除名單欄位順序必須是：" + "、".join(EXCLUSION_HEADERS)
        )

    category_ids = set(category_ids)
    exclusions, seen_ids = [], set()
    for row_number, cells in enumerate(rows, start=1):
        if len(cells) != len(EXCLUSION_HEADERS):
            raise ValueError(f"第 {row_number} 筆排除規則欄位數錯誤")

        item = dict(zip(EXCLUSION_HEADERS, cells))
        exclusion_id = item["排除 ID"].strip()
        enabled = item["排除啟用"].strip().upper()
        scope = item["適用分類 ID"].strip()
        method = item["比對方式"].strip().casefold()
        content = item["排除內容"].strip()

        if not exclusion_id:
            raise ValueError(f"第 {row_number} 筆排除規則缺少排除 ID")
        if exclusion_id in seen_ids:
            raise ValueError(f"排除 ID 重複：{exclusion_id}")
        seen_ids.add(exclusion_id)
        if enabled not in {"YES", "NO"}:
            raise ValueError(f"排除規則 {exclusion_id} 的啟用欄位只能是 YES 或 NO")
        if scope != "ALL" and scope not in category_ids:
            raise ValueError(f"排除規則 {exclusion_id} 指定了不存在的分類：{scope}")
        if method not in METHODS:
            raise ValueError(f"排除規則 {exclusion_id} 的比對方式無效：{method}")
        if not content or len(content) > MAX_RULE_LENGTH:
            raise ValueError(f"排除規則 {exclusion_id} 的內容為空或超過 {MAX_RULE_LENGTH} 字")

        if method == "regex" and enabled == "YES":
            try:
                compile_rule(content)
            except Exception as exc:
                print(f"[NAME-FILTER-WARN] skip exclusion {exclusion_id} "
                      f"(row {row_number}): {exc}")
                continue

        exclusions.append({
            "exclusion_id": exclusion_id,
            "enabled": enabled,
            "scope": scope,
            "method": method,
            "content": content,
            "note": item["備註"].strip(),
        })
    return exclusions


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
                compile_rule(content)
            except Exception as exc:
                print(f"[NAME-FILTER-WARN] skip regex row {row_number}: {exc}")
                continue
        rules.append(rule)
    exclusions = parse_exclusion_table(
        wikitext, {category["category_id"] for category in categories.values()}
    )
    return {
        "categories": list(categories.values()),
        "rules": rules,
        "exclusions": exclusions,
    }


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
    if (not isinstance(data.get("rules"), list)
        or not isinstance(data.get("categories"), list)
        or not isinstance(data.get("exclusions"), list)):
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
    category_ids = {category["category_id"] for category in data["categories"]}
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

    required_exclusion = {
        "exclusion_id", "enabled", "scope", "method", "content", "note"
    }
    seen_exclusion_ids = set()
    for exclusion in data["exclusions"]:
        if (not isinstance(exclusion, dict)
            or not required_exclusion.issubset(exclusion)):
            return False
        exclusion_id = exclusion["exclusion_id"]
        if (not isinstance(exclusion_id, str) or not exclusion_id
            or exclusion_id in seen_exclusion_ids):
            return False
        seen_exclusion_ids.add(exclusion_id)
        if (exclusion["enabled"] not in {"YES", "NO"}
            or (exclusion["scope"] != "ALL"
                and exclusion["scope"] not in category_ids)
            or exclusion["method"] not in METHODS
            or not isinstance(exclusion["content"], str)
            or not exclusion["content"]
            or len(exclusion["content"]) > MAX_RULE_LENGTH
            or not isinstance(exclusion["note"], str)):
            return False
        if exclusion["method"] == "regex" and exclusion["enabled"] == "YES":
            if safe_regex is None:
                return False
            try:
                safe_regex.compile(exclusion["content"], safe_regex.IGNORECASE)
            except Exception:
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
    payload = {
        "refreshed_at": utcnow().isoformat(),
        "categories": parsed["categories"],
        "rules": parsed["rules"],
        "exclusions": parsed["exclusions"],
    }
    temp = CACHE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(CACHE_FILE)
    return payload


def get_rules(api_call):
    cached = _load_cache()
    if cached:
        try:
            refreshed = datetime.fromisoformat(cached["refreshed_at"].replace("Z", "+00:00"))
            if timedelta(0) <= utcnow() - refreshed < timedelta(hours=REFRESH_HOURS):
                print("[NAME-FILTER] using cache; refresh not due")
                return cached
        except Exception:
            pass
    try:
        parsed = _read_page(api_call)
        fresh = _save_cache(parsed)
        print(f"[NAME-FILTER] refreshed; categories={len(parsed['categories'])}; rules={len(parsed['rules'])}; exclusions={len(parsed['exclusions'])}; cache={CACHE_FILE}")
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


@functools.lru_cache(maxsize=256)
def _cached_compile(content):
    return safe_regex.compile(content, safe_regex.IGNORECASE)


def _matches(rule, original, normalized):
    method, content = rule["method"], rule["content"]
    if method == "keywords":
        return any(part and part in normalized
                   for part in map(normalize_name, _keyword_parts(content)))
    if method == "exact":
        return bool(normalized) and normalize_name(content) == normalized
    if method == "regex":
        try:
            if safe_regex is None:
                print("[NAME-FILTER-WARN] regex package unavailable; "
                      f"rule skipped: {content[:30]!r}")
                return False
            pattern = _cached_compile(content)
            texts = (original,) if original == normalized else (original, normalized)
            return any(pattern.search(text, timeout=REGEX_TIMEOUT_SECONDS)
                       for text in texts)
        except TimeoutError:
            print(f"[NAME-FILTER-WARN] regex timeout: {content[:30]!r}")
        except Exception as exc:
            print(f"[NAME-FILTER-WARN] regex error: {content[:30]!r}: {exc}")
    return False


def find_matches(account_name, config):
    normalized = normalize_name(account_name)
    exclusions = config.get("exclusions", [])

    # Exclusions are evaluated before ordinary rules.
    excluded_categories = set()
    for exclusion in exclusions:
        if exclusion.get("enabled") != "YES":
            continue
        if not _matches(exclusion, account_name, normalized):
            continue
        if exclusion.get("scope") == "ALL":
            return []
        excluded_categories.add(exclusion["scope"])

    grouped = {}
    for rule in config["rules"]:
        if rule["category_id"] in excluded_categories:
            continue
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

    return sorted(
        grouped.values(),
        key=lambda x: (
            0 if x["priority"] == "high" else 1,
            x["category_id"]
        )
    )



def name_filter_notice(account_name, timestamp, matched):
    """Report a literal rule match, never an account identity or violation."""
    def literal(value):
        # Show rule text exactly as written without numeric character
        # references (&#...;), which AbuseFilter 323 blocks. <nowiki>
        # stops wikitext interpretation; a zero-width space after "<"
        # prevents the value itself from closing the nowiki tag.
        text = str(value).replace("\r", " ").replace("\n", " ")
        text = text.replace("<", "<\u200b")
        return "<nowiki>" + text + "</nowiki>"
    lines = [
        "== Wiki Account Watcher：出現疑似破壞者 ==",
        "* 帳號名稱：{{Unping|" + account_name + "}}",
        "* 建立時間：" + literal(timestamp or "未提供"),
        "以下僅表示名稱符合設定的文字規則，不代表帳號違規、屬於某個 LTA 或與其他帳號有關。",
    ]
    for cat in matched:
        category_name = cat["category_name"]
        if category_name.startswith("[[") and category_name.endswith("]]"):
            category_name = category_name[2:-2]
        lines.append("* 規則分類：" + literal(category_name)
                     + "（ID：" + literal(cat["category_id"]) + "）")
        lines.append("** 優先級：" + literal(cat["priority"]))
        for method in ("keywords", "exact", "regex"):
            values = cat["matched_rules"].get(method, [])
            if values:
                lines.append("** " + method + " 命中規則：" +
                             "、".join(literal(value) for value in values))
    lines.append("請依公開紀錄及社群既有程序人工查核，勿單憑名稱採取處分。")
    lines.append("--~~~~")
    return "\n".join(lines)


def run_name_filter(state, config, get_subscribers, ensure_login):
    """Evaluate queued new events; retain unprocessed records for the next run."""
    queue = state["name_filter_pending"]
    if config is None:
        print(f"[NAME-FILTER-PAUSED] pending={len(queue)}; no valid rules")
        return "paused"
    if not queue:
        print("[NAME-FILTER] no new eligible events; cache checked")
        return "no_new_eligible_events"
    subscribers = None
    checked = matched_count = deferred = 0
    for key, event in list(queue.items()):
        checked += 1
        account = account_name_from_title(event.get("title", ""))
        matches = find_matches(account, config) if account else []
        if not matches:
            queue.pop(key, None)
            continue
        matched_count += 1
        high = any(cat["priority"] == "high" for cat in matches)
        if not (POST_ENABLED and BOT_APPROVED):
            print(f"[NAME-FILTER-DRY-RUN] logid={key}; categories={len(matches)}; priority={'high' if high else 'normal'}")
            queue.pop(key, None)
            continue
        try:
            if subscribers is None:
                subscribers = get_subscribers()
            recipients = {
                name: level for name, level in subscribers.items()
                if is_allowed_recipient(name) and (level != "high" or high)
            }
            # Deterministic marker makes later runs idempotent at the talk page.
            marker = "NameFilter:" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
            complete = True
            for name in recipients:
                try:
                    ensure_login()
                    status = post_notice(name, name_filter_notice(
                        account, event.get("timestamp", ""), matches
                    ), marker)
                    print(f"[NAME-FILTER-{str(status).upper()}] logid={key}")
                except Exception as exc:
                    complete = False
                    print(f"[NAME-FILTER-RETRY-PENDING] logid={key}: {str(exc)[:160]}", file=sys.stderr)
                    # No immediate replay of a failed edit; respect blocks.
                    break
            if complete:
                queue.pop(key, None)
            else:
                deferred += 1
                break
        except Exception as exc:
            print(f"[NAME-FILTER-ERROR] {str(exc)[:160]}", file=sys.stderr)
            deferred += 1
            break
    print(f"[NAME-FILTER] checked={checked}; matches={matched_count}; pending={len(queue)}")
    return "deferred" if deferred else "executed"


# ============================================================
# Utility functions
# ============================================================

def now():
    return datetime.now(timezone.utc)


def parse_dt(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def normalize_username(name):
    return re.sub(r"\s+", " ", name.replace("_", " ").strip())


def is_allowed_recipient(name):
    normalized = normalize_username(name)
    return normalized in {
        normalize_username(item) for item in ALLOWED_RECIPIENTS
    }


def retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except (TypeError, ValueError):
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - now()).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def api(params, post=False):
    """Rate-limit-aware MediaWiki API wrapper; uncertain POSTs are not replayed."""
    request_params = {**params, "format": "json", "formatversion": "2"}
    request_params.setdefault("maxlag", "5")
    action = str(request_params.get("action", "query"))
    waited = 0.0

    for attempt in range(MAX_API_RETRIES + 1):
        try:
            if post:
                response = S.post(API_URL, data=request_params, timeout=40)
            else:
                response = S.get(API_URL, params=request_params, timeout=40)
        except (requests.Timeout, requests.ConnectionError) as exc:
            if post or attempt >= MAX_API_RETRIES:
                raise RuntimeError(
                    f"MediaWiki API {action} request failed; "
                    "request was not automatically replayed"
                ) from exc
            delay = min(5 * (2 ** attempt), 60)
            if waited + delay > MAX_RETRY_WAIT_SECONDS:
                raise RuntimeError(
                    f"MediaWiki API {action} network retry budget exhausted"
                ) from exc
            print(
                f"[API-RETRY] action={action}; reason=network; "
                f"attempt={attempt + 1}/{MAX_API_RETRIES}; wait={delay:.1f}s"
            )
            time.sleep(delay)
            waited += delay
            continue

        status = response.status_code
        response_data = None
        if status not in (429, 503):
            try:
                response_data = response.json()
            except ValueError:
                response_data = None

        api_error = (
            response_data.get("error")
            if isinstance(response_data, dict) else None
        )
        error_code = api_error.get("code") if isinstance(api_error, dict) else None

        retryable = (
            status == 429
            or error_code in ("ratelimited", "maxlag")
            or (status == 503 and not post)
        )

        if retryable:
            if attempt >= MAX_API_RETRIES:
                detail = error_code or f"HTTP {status}"
                raise RuntimeError(
                    f"MediaWiki API {action} remained rate-limited after "
                    f"{MAX_API_RETRIES} retries ({detail}); deferred to next run"
                )
            server_delay = retry_after_seconds(
                response.headers.get("Retry-After")
            )
            delay = (
                server_delay if server_delay is not None
                else min(5 * (2 ** attempt), 60)
            )
            if waited + delay > MAX_RETRY_WAIT_SECONDS:
                raise RuntimeError(
                    f"MediaWiki API {action} asked the client to wait "
                    f"{delay:.1f}s; retry budget is {MAX_RETRY_WAIT_SECONDS}s; "
                    "request deferred to next run"
                )
            reason = error_code or f"HTTP {status}"
            print(
                f"[API-RETRY] action={action}; reason={reason}; "
                f"attempt={attempt + 1}/{MAX_API_RETRIES}; wait={delay:.1f}s"
            )
            time.sleep(delay)
            waited += delay
            continue

        if status >= 400:
            response.raise_for_status()
        if not isinstance(response_data, dict):
            raise RuntimeError(
                f"MediaWiki API {action} returned non-JSON response "
                f"(HTTP {status})"
            )
        if "error" in response_data:
            raise RuntimeError(
                f"MediaWiki API {action} error: {response_data['error']}"
            )
        return response_data

    raise RuntimeError(f"MediaWiki API {action} retry loop ended unexpectedly")


def account_name_from_title(title):
    if not isinstance(title, str):
        return ""
    if ":" in title:
        namespace, name = title.split(":", 1)
        if namespace.strip().lower() in ("user", "使用者"):
            return name.strip()
    return title.strip()


def is_temporary_account_event(event):
    target_name = account_name_from_title(event.get("title", ""))
    return bool(TEMP_ACCOUNT_RE.fullmatch(target_name))


def is_eligible_event(event):
    return (
        event.get("type") == "newusers"
        and event.get("action") == "create"
        and not is_temporary_account_event(event)
    )


# ============================================================
# State management
# ============================================================

def fresh_state():
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "last_logid": None,
        "recent_events": [],
        "alerts": {},
        "run_history": [],
        "legacy_v20_sent_alerts": {},
        "name_filter_pending": {}
    }


def load_state():
    if not STATE_FILE.exists():
        return fresh_state()

    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"state.json invalid JSON (line {exc.lineno}, column {exc.colno}); "
            "original file was not overwritten"
        ) from exc

    if not isinstance(state, dict):
        raise RuntimeError("state.json root must be a JSON object")

    old_schema = int(state.get("schema_version", 2))
    if old_schema > STATE_SCHEMA_VERSION:
        raise RuntimeError(
            f"state.json schema {old_schema} is newer than this program "
            f"({STATE_SCHEMA_VERSION}); refusing to downgrade it"
        )

    state.setdefault("last_logid", None)
    state.setdefault("recent_events", [])
    state.setdefault("name_filter_pending", {})
    state.setdefault("alerts", {})
    state.setdefault("run_history", [])
    state.setdefault("legacy_v20_sent_alerts", state.pop("sent_alerts", {}))

    expected_types = {
        "recent_events": list,
        "alerts": dict,
        "run_history": list,
        "legacy_v20_sent_alerts": dict,
        "name_filter_pending": dict
    }
    for key, expected_type in expected_types.items():
        if not isinstance(state.get(key), expected_type):
            raise RuntimeError(
                f"Invalid state.json field '{key}': expected "
                f"{expected_type.__name__}, got {type(state.get(key)).__name__}"
            )

    if old_schema < 3:
        old_event_count = len(state["recent_events"])
        state["recent_events"] = []
        for alert in state["alerts"].values():
            for recipient in alert.get("recipients", {}).values():
                if recipient.get("status") in ("pending", "failed"):
                    recipient["status"] = "previewed"
                    recipient["previewed_at"] = now().isoformat()
                    recipient["migration_note"] = (
                        "Not published: legacy events predate the 2.2 filters."
                    )
        print(
            f"[MIGRATION] state schema {old_schema} -> "
            f"{STATE_SCHEMA_VERSION}; cleared unverified recent events="
            f"{old_event_count}; legacy pending alerts disabled"
        )
    elif old_schema == 3:
        for event in state["recent_events"]:
            event.setdefault("event_type", "newusers")
            event.setdefault("event_action", "create")
            event.setdefault(
                "account_name", account_name_from_title(event.get("title", ""))
            )
        print(
            "[MIGRATION] state schema 3 -> 4; retained filtered events "
            "and added event provenance"
        )

    state["schema_version"] = STATE_SCHEMA_VERSION
    return state


def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = STATE_FILE.with_suffix(".tmp")
    temporary_file.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temporary_file.replace(STATE_FILE)


# ============================================================
# Fetch new account creation events
# ============================================================

def get_events(last_logid):
    base = {
        "action": "query",
        "list": "logevents",
        "leaction": "newusers/create",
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
            if last_logid is not None and int(event["logid"]) <= int(last_logid):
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
            "API pagination safety limit reached; checkpoint was not advanced"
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
        raise RuntimeError(f"Subscription page missing: {SUBSCRIPTION_PAGE}")
    revisions = pages[0].get("revisions", [])
    if not revisions:
        raise RuntimeError("Subscription page has no readable revision")

    content = revisions[0].get("slots", {}).get("main", {}).get("content", "")
    users = {}
    for line in content.splitlines():
        match = re.search(r"\[\[\s*(?:User|使用者):([^]|#]+)", line, re.I)
        if not match:
            continue
        name = normalize_username(match.group(1))
        level = re.search(r"\balerts\s*=\s*(all|high)\b", line, re.I)
        users[name] = level.group(1).lower() if level else "all"

    allowed_users = {
        name: level for name, level in users.items()
        if is_allowed_recipient(name)
    }
    for name in sorted(name for name in users if not is_allowed_recipient(name)):
        print(f"[BLOCKED-RECIPIENT] User talk:{name} (not in hard allowlist)")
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
    return pages[0]["revisions"][0].get("slots", {}).get("main", {}).get("content", "")


def opted_out_from_content(name, content):
    if not is_allowed_recipient(name):
        return True
    templates = re.findall(
        r"\{\{\s*(nobots|bots)\b(.*?)\}\}", content, re.I | re.S
    )
    for template, arguments in templates:
        if template.lower() == "nobots":
            return True
        deny = re.search(r"\bdeny\s*=\s*([^|}]+)", arguments, re.I)
        if deny:
            denied = {
                item.strip().lower() for item in re.split(r"[,;]", deny.group(1))
            }
            if "all" in denied or BOT_NAME in denied:
                return True
    return False


def opted_out(name):
    return opted_out_from_content(name, talk_text(name))


# ============================================================
# Bot login
# ============================================================

def login():
    if not BOT_USERNAME or not BOT_PASSWORD:
        raise RuntimeError("Bot credentials missing from GitHub Secrets")
    token = api({
        "action": "query", "meta": "tokens", "type": "login"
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
        "== Wiki Account Watcher：帳號建立數量異常 ==",
        (
            f"最近 {WINDOW_MINUTES} 分鐘內觀察到 "
            f"{len(events)} 筆符合條件的帳號建立日誌。"
        ),
        (
            "這是活動量提示，不代表帳號違規、彼此關聯"
            "或由同一人操作；請勿單憑此提醒採取處分。"
        ),
        "",
        "近期日誌："
    ]

    for event in events[-20:]:
        account = account_name_from_title(event.get("title", ""))
        account = account.replace("[", "&#91;").replace("]", "&#93;")

        lines.append(
            "* [[Special:Log/newusers|新帳號建立日誌]]："
            + chr(39) * 3 + account + chr(39) * 3
            + f"（{event.get('timestamp', '')}）"
        )

    lines += [
        "",
        "請依公開紀錄及社群既有程序人工查核。",
        f"<small>通知識別碼：{alert_id}</small>",
        "此通知由 Wiki Account Watcher 自動產生。",
        "",
        "--~~~~"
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
    existing_content = talk_text(name)
    if opted_out_from_content(name, existing_content):
        return "skipped_opt_out"
    if marker in existing_content:
        return "already_present"

    token = api({
        "action": "query", "meta": "tokens"
    })["query"]["tokens"]["csrftoken"]

    result = api({
        "action": "edit",
        "title": f"User talk:{name}",
        "appendtext": "\n\n" + message + "\n" + marker + "\n",
        "summary": "Wiki Account Watcher：自動通知",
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
    ordered = sorted(events, key=lambda event: parse_dt(event["timestamp"]))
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
        name: level for name, level in subscribers.items()
        if is_allowed_recipient(name)
    }
    ids = [int(event["logid"]) for event in burst]
    if alert_key is None:
        key = find_existing_alert(state, ids) or hashlib.sha256(
            ",".join(map(str, sorted(ids))).encode()
        ).hexdigest()[:24]
    else:
        key = alert_key

    alert = state["alerts"].setdefault(key, {
        "created_at": now().isoformat(),
        "event_ids": ids,
        "event_count": len(burst),
        "events": burst,
        "recipients": {}
    })
    notice = build_notice(burst, key)

    for name, level in subscribers.items():
        if not is_allowed_recipient(name):
            print(f"[BLOCKED-RECIPIENT] User talk:{name}")
            continue
        recipient = alert["recipients"].setdefault(
            name, {"level": level, "status": "pending", "attempts": 0}
        )
        recipient["level"] = level
        if recipient.get("status") in (
            "previewed", "posted", "already_present", "skipped_opt_out"
        ):
            print(f"[SKIP {recipient['status']}] User talk:{name}")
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
            print(f"[RETRY-PENDING] User talk:{name}: {exc}", file=sys.stderr)
    return key


# ============================================================
# Data retention
# ============================================================

def prune(state):
    event_cutoff = now() - timedelta(
        minutes=max(RETENTION_MINUTES, WINDOW_MINUTES) * 2
    )
    state["recent_events"] = [
        event for event in state["recent_events"]
        if event.get("timestamp") and parse_dt(event["timestamp"]) >= event_cutoff
    ]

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
    pending_cutoff = now() - timedelta(days=max(1, ALERT_RETENTION_DAYS))
    state["name_filter_pending"] = {
        key: event for key, event in state["name_filter_pending"].items()
        if event.get("timestamp") and parse_dt(event["timestamp"]) >= pending_cutoff
    }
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
    if not STATE_FILE.exists():
        save_state(state)
        print(f"[INIT] created {STATE_FILE}")

    # Refresh even on the baseline run and when there are no new accounts.
    config = None
    try:
        config = get_rules(api)
    except Exception as exc:
        print(f"[NAME-FILTER-ERROR] cache refresh failed: {exc}", file=sys.stderr)

    if state["last_logid"] is None:
        events = get_events(None)
        state["last_logid"] = max(
            (int(event["logid"]) for event in events), default=0
        )
        state["run_history"].append({
            "at": now().isoformat(),
            "result": "baseline",
            "events": len(events),
            "name_filter": "cache_ready" if config is not None else "paused"
        })
        prune(state)
        save_state(state)
        print(
            f"[INIT] baseline logid={state['last_logid']}; "
            "no historical alerts"
        )
        return

    fetched_events = get_events(state["last_logid"])
    if fetched_events:
        state["last_logid"] = max(
            int(event["logid"]) for event in fetched_events
        )

    eligible_events = [
        event for event in fetched_events if is_eligible_event(event)
    ]
    if eligible_events:
        state["recent_events"].extend({
            "logid": int(event["logid"]),
            "title": event.get("title", ""),
            "account_name": account_name_from_title(event.get("title", "")),
            "timestamp": event.get("timestamp", ""),
            "event_type": event.get("type", ""),
            "event_action": event.get("action", ""),
            "log_user": event.get("user", "")
        } for event in eligible_events)

    for event in eligible_events:
        # A minimal queue preserves events if rule retrieval fails.
        state["name_filter_pending"].setdefault(str(event["logid"]), {
            "title": event.get("title", ""),
            "timestamp": event.get("timestamp", "")
        })

    prune(state)
    # Persist the checkpoint and queue together before any notification work.
    save_state(state)
    burst = find_burst(state["recent_events"])
    print(
        f"[OK] fetched create events={len(fetched_events)}; "
        f"eligible non-temporary events={len(eligible_events)}; "
        f"retained eligible events={len(state['recent_events'])}"
    )

    pending = [
        alert for alert in state["alerts"].values()
        if any(
            recipient.get("status") in ("pending", "failed")
            for recipient in alert.get("recipients", {}).values()
        )
    ]

    # Shared login guard. It is defined regardless of whether a burst exists,
    # because the name filter can run independently of burst detection.
    login_state = {"done": False}

    def ensure_login():
        if not login_state["done"]:
            login()
            login_state["done"] = True
            print("[LOGIN] MediaWiki API login successful")

    subscribers = None

    def get_subscribers():
        nonlocal subscribers
        if subscribers is None:
            subscribers = fetch_subscribers()
        return subscribers

    processed_key = None

    if burst or pending:
        subscribers = get_subscribers()
        if POST_ENABLED and BOT_APPROVED and subscribers:
            ensure_login()

        if burst:
            print(
                f"[ALERT] {len(burst)} eligible events in rolling "
                f"{WINDOW_MINUTES}-minute window; "
                f"subscribers={len(subscribers)}"
            )
            processed_key = process_alert(state, burst, subscribers)
        else:
            print(
                f"[RETRY] checking pending notifications; "
                f"subscribers={len(subscribers)}"
            )

        for alert_key, alert in list(state["alerts"].items()):
            if alert_key == processed_key:
                continue
            has_pending = any(
                recipient.get("status") in ("pending", "failed")
                for recipient in alert.get("recipients", {}).values()
            )
            if alert.get("events") and has_pending:
                process_alert(
                    state, alert["events"], subscribers, alert_key=alert_key
                )
    else:
        print("[INFO] no qualifying burst or pending notifications")

    # Name filtering runs even when the burst threshold is not reached.
    name_filter_result = "error"
    try:
        name_filter_result = run_name_filter(state, config, get_subscribers, ensure_login)
    except Exception as exc:
        print(f"[NAME-FILTER-ERROR] execution failed: {exc}", file=sys.stderr)

    state["run_history"].append({
        "at": now().isoformat(),
        "result": "alert" if burst else ("retry" if pending else "normal"),
        "new_events": len(fetched_events),
        "eligible_events": len(eligible_events),
        "filter": "newusers/create;exclude-temporary",
        "name_filter": name_filter_result,
        "retained_events": len(state["recent_events"])
    })
    prune(state)
    save_state(state)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        raise
