#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import hashlib, json, os, re, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

VERSION = "2.1"
API_URL = "https://zh.wikipedia.org/w/api.php"
USER_AGENT = os.getenv("WIKI_USER_AGENT", f"WikiAccountWatcher/{VERSION} (configure contact method)")
SUBSCRIPTION_PAGE = os.getenv("WIKI_SUBSCRIPTION_PAGE", "User:Foxy.bot/訂閱")
WINDOW_MINUTES = int(os.getenv("WIKI_WINDOW_MINUTES", "10"))
BURST_THRESHOLD = int(os.getenv("WIKI_BURST_THRESHOLD", "10"))
RETENTION_MINUTES = int(os.getenv("WIKI_RETENTION_MINUTES", "40"))
MAX_API_PAGES = int(os.getenv("WIKI_MAX_API_PAGES", "20"))
STATE_FILE = Path(os.getenv("WIKI_STATE_FILE", "data/state.json"))
POST_ENABLED = os.getenv("WIKI_POST_ENABLED", "0") == "1"
BOT_APPROVED = os.getenv("WIKI_BOT_APPROVED", "0") == "1"
BOT_USERNAME = os.getenv("WIKI_BOT_USERNAME", "").strip()
BOT_PASSWORD = os.getenv("WIKI_BOT_PASSWORD", "")
BOT_NAME = os.getenv("WIKI_BOT_NAME_FOR_EXCLUSION", "wikiaccountwatcher").strip().lower()
S = requests.Session(); S.headers.update({"User-Agent": USER_AGENT})

def now(): return datetime.now(timezone.utc)
def parse_dt(value): return datetime.fromisoformat(value.replace("Z", "+00:00"))
def api(params, post=False):
    params = {**params, "format": "json", "formatversion": "2"}
    r = S.post(API_URL, data=params, timeout=40) if post else S.get(API_URL, params=params, timeout=40)
    r.raise_for_status(); data = r.json()
    if "error" in data: raise RuntimeError(f"MediaWiki API error: {data['error']}")
    return data

def fresh_state(): return {"schema_version": 2, "last_logid": None, "recent_events": [], "alerts": {}, "run_history": [], "legacy_v20_sent_alerts": {}}
def load_state():
    if not STATE_FILE.exists(): return fresh_state()
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    state.setdefault("last_logid", None); state.setdefault("recent_events", [])
    state.setdefault("alerts", {}); state.setdefault("run_history", [])
    state.setdefault("legacy_v20_sent_alerts", state.pop("sent_alerts", {}))
    state["schema_version"] = 2
    return state

def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)

def get_events(last_logid):
    base = {"action":"query", "list":"logevents", "letype":"newusers", "leprop":"ids|title|type|user|timestamp|comment", "lelimit":"max", "ledir":"older"}
    continuation, result, reached = {}, [], last_logid is None
    for _ in range(MAX_API_PAGES):
        data = api({**base, **continuation}); events = data.get("query", {}).get("logevents", [])
        if not events: break
        for event in events:
            if last_logid is not None and int(event["logid"]) <= int(last_logid): reached = True; break
            result.append(event)
        if reached: break
        continuation = data.get("continue")
        if not continuation: break
    else: raise RuntimeError("API pagination safety limit reached; checkpoint was not advanced")
    return sorted(result, key=lambda x:int(x["logid"]))

def fetch_subscribers():
    data=api({"action":"query","prop":"revisions","rvprop":"content","rvslots":"main","titles":SUBSCRIPTION_PAGE})
    pages=data.get("query",{}).get("pages",[])
    if not pages or pages[0].get("missing"): raise RuntimeError(f"Subscription page missing: {SUBSCRIPTION_PAGE}")
    revs=pages[0].get("revisions",[])
    if not revs: raise RuntimeError("Subscription page has no readable revision")
    content=revs[0].get("slots",{}).get("main",{}).get("content","")
    users={}
    for line in content.splitlines():
        m=re.search(r"\[\[\s*(?:User|使用者):([^]|#]+)",line,re.I)
        if m:
            name=m.group(1).strip().replace("_"," ")
            level=re.search(r"\balerts\s*=\s*(all|high)\b",line,re.I)
            users[name]=level.group(1).lower() if level else "all"
    return users

def talk_text(name):
    data=api({"action":"query","prop":"revisions","rvprop":"content","rvslots":"main","titles":f"User talk:{name}"})
    pages=data.get("query",{}).get("pages",[])
    return pages[0].get("revisions",[{}])[0].get("slots",{}).get("main",{}).get("content","") if pages and pages[0].get("revisions") else ""

def opted_out(name):
    content=talk_text(name)
    for template,args in re.findall(r"\{\{\s*(nobots|bots)\b(.*?)\}\}",content,re.I|re.S):
        if template.lower()=="nobots": return True
        deny=re.search(r"\bdeny\s*=\s*([^|}]+)",args,re.I)
        if deny:
            denied={x.strip().lower() for x in re.split(r"[,;]",deny.group(1))}
            if "all" in denied or BOT_NAME in denied: return True
    return False

def login():
    if not BOT_USERNAME or not BOT_PASSWORD: raise RuntimeError("Bot credentials missing from GitHub Secrets")
    token=api({"action":"query","meta":"tokens","type":"login"})["query"]["tokens"]["logintoken"]
    result=api({"action":"login","lgname":BOT_USERNAME,"lgpassword":BOT_PASSWORD,"lgtoken":token},post=True)
    if result.get("login",{}).get("result")!="Success": raise RuntimeError(f"Bot login failed: {result.get('login')}")

def build_notice(events, alert_id):
    lines=["== Wiki Account Watcher：新帳號建立活動提醒 ==",f"最近 {WINDOW_MINUTES} 分鐘內觀察到 {len(events)} 筆新帳號建立日誌。","這是活動量提示，不代表帳號違規、彼此關聯或由同一人操作；請勿單憑此提醒採取處分。","","近期日誌："]
    for e in events[-20:]:
        title=e.get("title",""); account=title[5:] if title.startswith("User:") else title
        account=account.replace("[","&#91;").replace("]","&#93;")
        lines.append("* [[Special:Log/newusers|新帳號建立日誌]]："+chr(39)*3+account+chr(39)*3+f"（{e.get('timestamp','')}）")
    lines += ["","請依公開紀錄及社群既有程序人工查核。",f"<small>通知識別碼：{alert_id}</small>","此通知由 Wiki Account Watcher 自動產生。"]
    return "\n".join(lines)

def post_notice(name,message,alert_id):
    marker=f"<!-- WikiAccountWatcher:{alert_id} -->"
    if opted_out(name): return "skipped_opt_out"
    if marker in talk_text(name): return "already_present"
    token=api({"action":"query","meta":"tokens"})["query"]["tokens"]["csrftoken"]
    result=api({"action":"edit","title":f"User talk:{name}","appendtext":"\n\n"+message+"\n"+marker+"\n","summary":"Wiki Account Watcher：新帳號建立活動提醒","token":token,"assert":"user","maxlag":"5"},post=True)
    if result.get("edit",{}).get("result")!="Success": raise RuntimeError(f"Edit failed: {result.get('edit')}")
    return "posted"

def find_burst(events):
    ordered=sorted(events,key=lambda e:parse_dt(e["timestamp"]))
    for end in ordered:
        t=parse_dt(end["timestamp"]); start=t-timedelta(minutes=WINDOW_MINUTES)
        group=[e for e in ordered if start<=parse_dt(e["timestamp"])<=t]
        if len(group)>=BURST_THRESHOLD: return group
    return None

def find_existing_alert(state, ids):
    current=set(ids)
    for key,alert in state["alerts"].items():
        if len(current & set(alert.get("event_ids",[])))>=BURST_THRESHOLD: return key
    return None

def process_alert(state,burst,subscribers):
    ids=[int(e["logid"]) for e in burst]
    key=find_existing_alert(state,ids) or hashlib.sha256(",".join(map(str,sorted(ids))).encode()).hexdigest()[:24]
    alert=state["alerts"].setdefault(key,{"created_at":now().isoformat(),"event_ids":ids,"event_count":len(burst),"events":burst,"recipients":{}})
    notice=build_notice(burst,key)
    for name,level in subscribers.items():
        rec=alert["recipients"].setdefault(name,{"level":level,"status":"pending","attempts":0})
        rec["level"]=level
        if rec["status"] in ("posted","already_present","skipped_opt_out"):
            print(f"[SKIP {rec['status']}] User talk:{name}"); continue
        if not (POST_ENABLED and BOT_APPROVED):
            rec["last_preview_at"]=now().isoformat()
            print(f"[DRY-RUN] would notify User talk:{name} (alerts={level}; status={rec['status']})")
            continue
        rec["attempts"]+=1; rec["last_attempt_at"]=now().isoformat()
        try:
            status=post_notice(name,notice,key); rec["status"]=status; rec.pop("last_error",None)
            print(f"[{status.upper()}] User talk:{name}")
        except Exception as exc:
            rec["status"]="failed"; rec["last_error"]=str(exc)[:500]
            print(f"[RETRY-PENDING] User talk:{name}: {exc}",file=sys.stderr)

def prune(state):
    cutoff=now()-timedelta(minutes=max(RETENTION_MINUTES,WINDOW_MINUTES)*2)
    state["recent_events"]=[e for e in state["recent_events"] if e.get("timestamp") and parse_dt(e["timestamp"])>=cutoff]
    alert_cutoff=now()-timedelta(days=7)
    state["alerts"]={k:v for k,v in state["alerts"].items() if parse_dt(v["created_at"])>=alert_cutoff or any(r.get("status") in ("pending","failed") for r in v.get("recipients",{}).values())}
    state["run_history"]=state["run_history"][-100:]

def main():
    if POST_ENABLED and not BOT_APPROVED: raise SystemExit("Safety stop: publishing requires explicit bot approval")
    state=load_state()
    if state["last_logid"] is None:
        events=get_events(None); state["last_logid"]=max((int(e["logid"]) for e in events),default=0)
        state["run_history"].append({"at":now().isoformat(),"result":"baseline","events":len(events)})
        save_state(state); print(f"[INIT] baseline logid={state['last_logid']}; no historical alerts"); return
    new=get_events(state["last_logid"])
    if new:
        state["last_logid"]=max(int(e["logid"]) for e in new)
        state["recent_events"].extend({"logid":int(e["logid"]),"title":e.get("title",""),"timestamp":e.get("timestamp","")} for e in new)
    prune(state); burst=find_burst(state["recent_events"])
    print(f"[OK] new events={len(new)}; retained events={len(state['recent_events'])}")
    pending = [a for a in state["alerts"].values()
               if any(r.get("status") in ("pending", "failed") for r in a.get("recipients", {}).values())]
    if burst or pending:
        subs=fetch_subscribers()
        if burst:
            print(f"[ALERT] {len(burst)} events in rolling {WINDOW_MINUTES}-minute window; subscribers={len(subs)}")
            process_alert(state,burst,subs)
        else:
            print(f"[RETRY] checking pending notifications; subscribers={len(subs)}")
        if POST_ENABLED and BOT_APPROVED and subs: login()
        # Retry older pending/failed recipients even when the original burst has left
        # the rolling event window. The stable marker prevents duplicate talk-page posts.
        for alert in list(state["alerts"].values()):
            if alert.get("events") and any(r.get("status") in ("pending", "failed") for r in alert.get("recipients", {}).values()):
                process_alert(state, alert["events"], subs)
    else: print("[INFO] no qualifying burst or pending notifications")
    state["run_history"].append({"at":now().isoformat(),"result":"alert" if burst else ("retry" if pending else "normal"),"new_events":len(new),"retained_events":len(state["recent_events"])})
    save_state(state)

if __name__=="__main__":
    try: main()
    except Exception as exc:
        print(f"[ERROR] {exc}",file=sys.stderr); raise
