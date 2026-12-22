from flask import Flask, jsonify, request, send_file
from telethon import TelegramClient
from telethon.sessions import StringSession
import asyncio, re, time, os, json

app = Flask(__name__)

BOT = "@PayGoeasy_bot"
BASE = "tg_users"
os.makedirs(BASE, exist_ok=True)

_pending = {}
_client_cache = {}
_loops = {}
_active_phone = None

ACTIVE_FILE = "active_phone.txt"
def _save_active(ph):
    try: open(ACTIVE_FILE, "w").write(ph or "")
    except: pass
def _load_active():
    try: return open(ACTIVE_FILE).read().strip() or None
    except: return None

def _dir(phone):
    p = phone.replace("+", "").replace(" ", "")
    d = os.path.join(BASE, p)
    os.makedirs(d, exist_ok=True)
    return d

def _sess_path(phone): return os.path.join(_dir(phone), "session.txt")
def _meta_path(phone): return os.path.join(_dir(phone), "meta.json")

def _save_meta(phone, api_id, api_hash):
    json.dump({"api_id": api_id, "api_hash": api_hash, "phone": phone},
              open(_meta_path(phone), "w"))

def _load_meta(phone):
    p = _meta_path(phone)
    if not os.path.exists(p): return None
    try: return json.load(open(p))
    except: return None

def _get_loop(phone):
    if phone not in _loops:
        _loops[phone] = asyncio.new_event_loop()
    return _loops[phone]

def _run(phone, coro):
    return _get_loop(phone).run_until_complete(coro)

def get_client(phone):
    phone = phone.strip()
    if not phone.startswith("+"): phone = "+" + phone
    if phone in _client_cache:
        return _client_cache[phone]
    if not os.path.exists(_sess_path(phone)):
        return None
    meta = _load_meta(phone)
    if not meta: return None
    sess = open(_sess_path(phone)).read().strip()
    c = TelegramClient(StringSession(sess), int(meta["api_id"]), meta["api_hash"],
                       sequential_updates=True, flood_sleep_threshold=60)
    _client_cache[phone] = c
    return c

async def _ensure_connected(c):
    if not c.is_connected():
        await c.connect()

async def click_button(c, entity, keyword):
    async for msg in c.iter_messages(entity, limit=10):
        if msg.reply_markup and hasattr(msg.reply_markup, "rows"):
            for row in msg.reply_markup.rows:
                for btn in row.buttons:
                    if keyword.lower() in (btn.text or "").lower():
                        await msg.click(text=btn.text)
                        await asyncio.sleep(2)
                        return True
    return False

@app.route("/tg/add_number", methods=["POST"])
def tg_add_number():
    d = request.json
    phone = (d.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    try:
        api_id = int(d.get("api_id"))
    except:
        return jsonify({"ok": False, "error": "api_id সংখ্যা হতে হবে"})
    api_hash = (d.get("api_hash") or "").strip()
    if len(api_hash) < 20:
        return jsonify({"ok": False, "error": "api_hash সঠিক নয়"})
    if os.path.exists(_sess_path(phone)):
        return jsonify({"ok": True, "already": True, "phone": phone})
    _save_meta(phone, api_id, api_hash)

    lp = asyncio.new_event_loop()
    _loops[phone] = lp
    cl = TelegramClient(StringSession(), api_id, api_hash)

    async def _go():
        await cl.connect()
        sent = await cl.send_code_request(phone)
        return sent.phone_code_hash

    try:
        h = lp.run_until_complete(_go())
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    _pending[phone] = {"client": cl, "hash": h, "loop": lp}
    return jsonify({"ok": True, "phone": phone})

@app.route("/tg/verify", methods=["POST"])
def tg_verify():
    global _active_phone
    d = request.json
    phone = (d.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    code = (d.get("code") or "").strip()
    e = _pending.get(phone)
    if not e:
        return jsonify({"ok": False, "error": "আগে নাম্বার দিন"})

    lp = e["loop"]
    cl = e["client"]

    async def _go():
        await cl.sign_in(phone, code, phone_code_hash=e["hash"])
        me = await cl.get_me()
        sess = cl.session.save()
        await cl.disconnect()
        return sess, me

    try:
        sess, me = lp.run_until_complete(_go())
    except Exception as ex:
        return jsonify({"ok": False, "error": str(ex)})
    finally:
        _pending.pop(phone, None)

    open(_sess_path(phone), "w").write(sess)
    _active_phone = phone
    _save_active(phone)
    return jsonify({"ok": True, "phone": phone,
                    "name": getattr(me, "first_name", "User") or "User"})

@app.route("/tg/list")
def tg_list():
    out = []
    if os.path.exists(BASE):
        for p in os.listdir(BASE):
            ph = "+" + p
            if os.path.exists(_sess_path(ph)):
                out.append({"phone": ph, "connected": True})
    return jsonify({"accounts": out})

@app.route("/tg/remove", methods=["POST"])
def tg_remove():
    phone = (request.json.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    d = _dir(phone)
    for f in ("session.txt", "meta.json"):
        fp = os.path.join(d, f)
        if os.path.exists(fp): os.remove(fp)
    _client_cache.pop(phone, None)
    return jsonify({"ok": True})

@app.route("/tg/select", methods=["POST"])
def tg_select():
    global _active_phone
    _active_phone = (request.json.get("phone") or "").strip()
    if not _active_phone.startswith("+"): _active_phone = "+" + _active_phone
    _save_active(_active_phone)
    return jsonify({"ok": True, "active": _active_phone})

@app.route("/tg/auto_select", methods=["POST"])
def tg_auto_select():
    global _active_phone
    if _active_phone:
        return jsonify({"ok": True, "active": _active_phone})
    if os.path.exists(BASE):
        for p in os.listdir(BASE):
            ph = "+" + p
            if os.path.exists(_sess_path(ph)):
                _active_phone = ph
                _save_active(ph)
                return jsonify({"ok": True, "active": _active_phone})
    return jsonify({"ok": False, "error": "কোনো অ্যাকাউন্ট নেই"})

def _client_or_fail():
    if not _active_phone:
        return None, jsonify({"error": "কোনো নাম্বার সিলেক্ট করা নেই"})
    c = get_client(_active_phone)
    if not c:
        return None, jsonify({"error": "এই নাম্বারের session নেই"})
    return c, None

@app.route("/get_data")
def get_data():
    c, err = _client_or_fail()
    if err: return err
    async def fetch_data():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await click_button(c, entity, "Cancel")
        await asyncio.sleep(2)
        await click_button(c, entity, "Tasks")
        await asyncio.sleep(2)
        await click_button(c, entity, "Create Inst")
        await asyncio.sleep(2)
        await click_button(c, entity, "Start")
        await asyncio.sleep(4)
        async for msg in c.iter_messages(entity, limit=8):
            text = msg.text or ""
            if "Email:" in text and "Password:" in text:
                name = re.search(r"First name:\s*(.+)", text)
                login = re.search(r"Login:\s*(.+)", text)
                pwd = re.search(r"Password:\s*(.+)", text)
                mail = re.search(r"Email:\s*(.+)", text)
                if all([name, login, pwd, mail]):
                    return {"fullname": name.group(1).strip(),
                            "username": login.group(1).strip(),
                            "password": pwd.group(1).strip(),
                            "email": mail.group(1).strip()}
        return None
    result = _run(_active_phone, fetch_data())
    return jsonify({"data": result})

@app.route("/get_code")
def get_code():
    c, err = _client_or_fail()
    if err: return err
    async def fetch_code():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await click_button(c, entity, "Get code")
        await asyncio.sleep(3)
        for _ in range(5):
            async for msg in c.iter_messages(entity, limit=6):
                text = msg.text or ""
                m = re.findall(r'(?<!\d)(\d{6})(?!\d)', text)
                if m: return m[0]
            await asyncio.sleep(4)
        return None
    code = _run(_active_phone, fetch_code())
    return jsonify({"code": code})

@app.route("/get_extra_2fa_code")
def get_extra_2fa_code():
    c, err = _client_or_fail()
    if err: return err
    async def fetch_extra():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await click_button(c, entity, "Get extra email code")
        await asyncio.sleep(3)
        for _ in range(8):
            async for msg in c.iter_messages(entity, limit=6):
                text = msg.text or ""
                m = re.findall(r'(?<!\d)(\d{8})(?!\d)', text)
                if m: return m[0]
            await asyncio.sleep(4)
        return None
    code = _run(_active_phone, fetch_extra())
    return jsonify({"code": code})

@app.route("/send_2fa_key/<path:key>")
def send_2fa_key(key):
    c, err = _client_or_fail()
    if err: return err
    async def handle_key():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        clean_key = key.replace(" ", "").strip()
        await c.send_message(entity, clean_key)
        await asyncio.sleep(4)
        for _ in range(6):
            async for msg in c.iter_messages(entity, limit=6):
                text = msg.text or ""
                m = re.findall(r'(?<!\d)(\d{6})(?!\d)', text)
                if m: return m[0]
            await asyncio.sleep(3)
        return None
    code = _run(_active_phone, handle_key())
    return jsonify({"code": code})

@app.route("/cancel_task")
def cancel_task():
    c, err = _client_or_fail()
    if err: return err
    async def do_cancel():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await click_button(c, entity, "Cancel")
        await asyncio.sleep(2)
        try: await c.send_message(entity, "/start")
        except: pass
        await asyncio.sleep(2)
        return True
    ok = _run(_active_phone, do_cancel())
    return jsonify({"ok": ok})

@app.route("/confirm/<username>")
def confirm(username):
    c, err = _client_or_fail()
    if err: return err
    async def send_confirm():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await asyncio.sleep(1)
        clicked = await click_button(c, entity, "Account registered")
        if not clicked:
            await c.send_message(entity, "Account registered")
        return True
    ok = _run(_active_phone, send_confirm())
    return jsonify({"ok": ok})

@app.route("/health")
def health():
    return jsonify({"ok": True, "active": _active_phone})

@app.route("/dashboard")
def dashboard():
    return send_file("dashboard.html")

_active_phone = _load_active()

if __name__ == "__main__":
    print("Server starting...")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
