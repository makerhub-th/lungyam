#!/usr/bin/env python3
"""guard: watches Frigate and tells you on Telegram. Standard library only.

  guard.py          run forever
  guard.py --test   send one live picture and exit

- Person found (inside ALERT_ZONES, if set) -> photo, at once.
- Optional local model adds a caption to that photo afterwards. It only
  describes; whether to alert is decided by the Frigate zone.
- Camera or Frigate down -> one warning, a reminder every day, and a message
  when it is back.
"""
import base64, json, os, queue, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime

E = os.environ.get
FRIGATE = E("FRIGATE_URL", "http://frigate:5000")
TG = f"{E('TG_API') or 'https://api.telegram.org'}/bot{E('TG_TOKEN', '')}"
CHAT = E("TG_CHAT_ID", "")
NAME = E("CAM_NAME", "")
ZONES = {z.strip() for z in E("ALERT_ZONES", "").split(",") if z.strip()}
COOLDOWN = int(E("COOLDOWN") or 300)
DOWN_AFTER = int(E("DOWN_AFTER") or 600)
DAILY_HOUR = int(E("DAILY_HOUR")) if E("DAILY_HOUR") else None
VLM = E("VLM_URL", "")
STATE_DIR = E("STATE_DIR", "/state")
STATE = f"{STATE_DIR}/state.json"
EVERY = 5            # seconds between checks
LOOKBACK = 3600      # events older than this are never sent (long internet outage)
STARTED = time.time()
REMIND = 86400       # repeat a "down" warning this often


def log(*a):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def why(ex):
    """Error text without the URL, because the Telegram URL contains the token."""
    if isinstance(ex, urllib.error.HTTPError):
        return f"HTTP {ex.code} {ex.read()[:200].decode(errors='replace')}"
    return f"{type(ex).__name__}: {getattr(ex, 'reason', ex)}"


# --- Telegram ---------------------------------------------------------------
def tg(method, fields, photo=None):
    if photo is None:
        req = urllib.request.Request(f"{TG}/{method}", urllib.parse.urlencode(fields).encode())
    else:
        b = uuid.uuid4().hex
        body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                        for k, v in fields.items())
        body += (f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="cam.jpg"\r\n'
                 f"Content-Type: image/jpeg\r\n\r\n").encode() + photo + f"\r\n--{b}--\r\n".encode()
        req = urllib.request.Request(f"{TG}/{method}", body,
                                     {"Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["result"]


def tell(text, photo=None):
    """Return the Telegram message, or None if it could not be sent."""
    try:
        if photo:
            return tg("sendPhoto", {"chat_id": CHAT, "caption": text}, photo)
        return tg("sendMessage", {"chat_id": CHAT, "text": text})
    except Exception as ex:
        log("telegram failed:", why(ex))
        return None


# --- Frigate ----------------------------------------------------------------
def api(path, raw=False):
    with urllib.request.urlopen(f"{FRIGATE}/api/{path}", timeout=10) as r:
        return r.read() if raw else json.load(r)


def picture(cam, event=None):
    try:
        if event:
            return api(f"events/{event}/snapshot.jpg?bbox=1&h=720", raw=True)
    except Exception as ex:
        log("no snapshot for", event, why(ex))
    try:
        # Without video Frigate returns a "No frames" sign, which is not a picture
        if api("stats")["cameras"][cam].get("camera_fps", 0) > 0:
            return api(f"{cam}/latest.jpg?h=720", raw=True)
    except Exception as ex:
        log("no live picture from", cam, why(ex))
    return None


def label(cam):
    return NAME or cam


# --- Local caption (optional) -----------------------------------------------
PROMPT = """นี่คือภาพจากกล้องวงจรปิด บรรยายสิ่งที่เห็นเป็นภาษาไทย 1-2 ประโยคสั้น ๆ: มีคนกี่คน แต่งตัวอย่างไร กำลังทำอะไร ถือหรือวางอะไร
ห้ามเดาว่าเป็นใครหรือมีเจตนาอะไร ถ้าภาพมืดหรือไม่ชัดให้บอกตรง ๆ"""


def describe(img):
    body = {"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(img).decode()}},
        {"type": "text", "text": PROMPT}]}],
        "temperature": 0.1, "max_tokens": 200,
        # Without this Gemma 4 spends its tokens thinking and answers with nothing
        "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(f"{VLM}/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.load(r)["choices"][0]["message"]["content"].strip()


def describe_when_ready(img, tries=20, wait=30):
    """After a power cut the model needs minutes to load, so wait for it."""
    for left in range(tries - 1, -1, -1):
        try:
            return describe(img)
        except urllib.error.URLError as ex:          # HTTPError is a URLError too
            if left == 0 or getattr(ex, "code", 503) != 503:
                raise
        time.sleep(wait)


jobs = queue.Queue(maxsize=5)


def caption_worker():
    while True:
        message_id, text, img = jobs.get()
        t = time.time()
        try:
            words = describe_when_ready(img)
            if words:
                tg("editMessageCaption", {"chat_id": CHAT, "message_id": message_id,
                                          "caption": f"{text}\n🤖 {words}"[:1024]})
            log(f"caption {time.time() - t:.1f}s", "ok" if words else "empty")
        except Exception as ex:
            log("caption failed:", why(ex))      # the photo has already been sent


# --- Rules ------------------------------------------------------------------
def new_state():
    return {"seen": [], "last": {}, "quiet": {}, "down": {}, "daily": ""}


def load_state():
    try:
        return {**new_state(), **json.load(open(STATE, encoding="utf-8"))}
    except (OSError, ValueError):
        return new_state()


def save_state(st):
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(STATE + ".tmp", STATE)


def health(st, key, ok, now, bad_text, good_text):
    """Warn after DOWN_AFTER, remind every REMIND, and say when it is back."""
    d = st["down"].get(key)
    if ok:
        if d and d["told"] and not tell(good_text):
            return                                # keep it, so "back" is retried
        st["down"].pop(key, None)
        return
    d = st["down"].setdefault(key, {"since": now, "told": 0})
    if now - d["since"] >= DOWN_AFTER and now - d["told"] >= REMIND:
        since = datetime.fromtimestamp(d["since"]).strftime("%d/%m %H:%M")
        if tell(f"{bad_text}\nตั้งแต่ {since}"):
            d["told"] = now
            log("DOWN", key)


def people(st, events, now):
    for e in sorted(events, key=lambda e: e["start_time"]):
        if e["id"] in st["seen"]:
            continue
        if ZONES and not ZONES & set(e.get("zones") or []):
            if e.get("end_time"):                 # finished without entering a zone
                st["seen"].append(e["id"])
            continue                              # still moving: look again next time
        cam = e["camera"]
        if now - st["last"].get(cam, 0) < COOLDOWN:
            st["seen"].append(e["id"])
            st["quiet"][cam] = st["quiet"].get(cam, 0) + 1
            continue
        more = st["quiet"].get(cam, 0)
        text = f"🚶 พบคน · {label(cam)} · {datetime.fromtimestamp(e['start_time']):%d/%m %H:%M:%S}"
        if more:
            text += f"\n(อีก {more} ครั้งในช่วงที่เงียบไว้)"
        img = picture(cam, e["id"])
        msg = tell(text, img)
        if not msg:
            return                                # no internet: try again next time
        st["seen"].append(e["id"])
        st["last"][cam] = now
        st["quiet"].pop(cam, None)
        log("ALERT", cam, e["id"], f"{time.time() - e['start_time']:.1f}s after first seen")
        if VLM and img:
            try:
                jobs.put_nowait((msg["message_id"], text, img))
            except queue.Full:
                log("caption skipped: model is too slow")


def daily(st, stats, now):
    t = datetime.fromtimestamp(now)
    today = t.strftime("%Y-%m-%d")
    if now - STARTED < 120:
        return                                    # cameras are still connecting
    if DAILY_HOUR is None or t.hour != DAILY_HOUR or st["daily"] == today:
        return
    live = sum(1 for c in stats["cameras"].values() if c.get("camera_fps", 0) > 0)
    if tell(f"👮 ลุงยามยังเฝ้าอยู่ · กล้องมีภาพ {live}/{len(stats['cameras'])} ตัว\n"
            "ถ้าวันไหนไม่ได้รับข้อความนี้ แปลว่าเครื่องหรือเน็ตมีปัญหา"):
        st["daily"] = today


def config_warnings(cfg):
    out = []
    known = set()
    for cam, c in cfg["cameras"].items():
        known |= set(c.get("zones") or {})
        if not c.get("detect", {}).get("enabled"):
            out.append(f"กล้อง {cam} ปิด detect อยู่ จะไม่เจอคนเลย")
    if ZONES - known:
        out.append(f"ไม่มีโซนชื่อ {', '.join(sorted(ZONES - known))} ใน Frigate จะไม่มีการเตือน")
    return out


def tick(st, now):
    bad = "🚨 ระบบกล้อง (Frigate) ไม่ตอบ ตอนนี้ไม่มีอะไรเฝ้าบ้าน"
    good = "✅ ระบบกล้อง (Frigate) กลับมาแล้ว"
    try:
        stats, cfg = api("stats"), api("config")
        events = api(f"events?label=person&limit=100&after={now - LOOKBACK:.0f}")
    except Exception as ex:
        log("frigate not answering:", why(ex))
        return health(st, "frigate", False, now, bad, good)
    health(st, "frigate", True, now, bad, good)
    for cam, c in cfg["cameras"].items():
        if c.get("enabled", True):
            fps = stats["cameras"].get(cam, {}).get("camera_fps", 0)
            health(st, cam, fps > 0, now,
                   f"⚠️ {label(cam)} ไม่มีภาพ (ไฟดับ เน็ตหลุด หรือกล้องถูกถอด?)",
                   f"✅ {label(cam)} กลับมามีภาพแล้ว")
    warn = config_warnings(cfg)
    if warn != st.get("warned", []) and (not warn or tell("⚠️ ตั้งค่าไม่ครบ\n" + "\n".join(warn))):
        st["warned"] = warn
    people(st, events or [], now)
    daily(st, stats, now)
    st["seen"] = st["seen"][-500:]


def main():
    if sys.argv[1:] == ["--test"]:
        for cam in api("stats")["cameras"]:
            img = picture(cam)
            if not img or not tell(f"🧪 ทดสอบลุงยาม · {label(cam)} · ภาพสด", img):
                sys.exit(f"TEST FAILED: {'no picture from ' + cam if not img else 'could not send to Telegram'}")
            print("sent", cam)
        return
    if VLM:
        threading.Thread(target=caption_worker, daemon=True).start()
    st = load_state()
    log("guard started · zones:", ",".join(sorted(ZONES)) or "(whole picture)", "· caption:", "on" if VLM else "off")
    while True:
        try:
            tick(st, time.time())
            save_state(st)
        except Exception as ex:
            log("loop error:", why(ex))
        open(f"{STATE_DIR}/alive", "w").close()
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
