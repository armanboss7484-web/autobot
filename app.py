from flask import Flask, jsonify, request, send_file
from telethon import TelegramClient
from telethon.sessions import StringSession
import asyncio, re, time, os, json, shutil
from pymongo import MongoClient

app = Flask(__name__)

BOT = "@PayGoeasy_bot"
BASE = "tg_users"
os.makedirs(BASE, exist_ok=True)

MONGO_URI = os.environ.get("MONGO_URI", "")
_mongo_client = None
_mongo_db = None

def _init_mongo():
    global _mongo_client, _mongo_db
    if _mongo_db is not None:
        return
    if not MONGO_URI:
        print("MONGO_URI is empty!")
        return
    try:
        print("Trying MongoDB with uri len", len(MONGO_URI))
        _mongo_client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000)
        _db = _mongo_client.get_default_database()
        if _db is None:
            _mongo_db = _mongo_client["novax"]
        else:
            _mongo_db = _db
        _mongo_db.command("ping")
        print("MongoDB connected:", _mongo_db.name)
    except Exception as e:
        print("MongoDB init error:", e)
        _mongo_db = None

_init_mongo()

_pending = {}
_client_cache = {}
_loops = {}
_active_map = {}

def _dev():
    d = request.headers.get("X-Device-Id")
    if not d and request.is_json:
        try: d = request.json.get("device_id")
        except: pass
    if not d:
        d = request.args.get("device_id")
    return (d or "default").strip()

def _col_accounts():
    _init_mongo()
    if _mongo_db is None: return None
    return _mongo_db["accounts"]

def _col_active():
    _init_mongo()
    if _mongo_db is None: return None
    return _mongo_db["active"]

def _db_save_account(device_id, phone, api_id, api_hash, sess):
    c = _col_accounts()
    if c is None: return
    try:
        c.update_one(
            {"device_id": device_id, "phone": phone},
            {"$set": {"device_id": device_id, "phone": phone,
                      "api_id": api_id, "api_hash": api_hash, "session": sess}},
            upsert=True
        )
    except Exception as e:
        print("db_save_account err:", e)

def _db_get_account(device_id, phone):
    c = _col_accounts()
    if c is None: return None
    try:
        return c.find_one({"device_id": device_id, "phone": phone})
    except Exception as e:
        print("db_get_account err:", e)
        return None

def _db_delete_account(device_id, phone):
    c = _col_accounts()
    if c is None: return
    try:
        c.delete_one({"device_id": device_id, "phone": phone})
    except Exception as e:
        print("db_delete_account err:", e)

def _db_list_accounts(device_id):
    c = _col_accounts()
    if c is None: return []
    try:
        return list(c.find({"device_id": device_id}))
    except Exception as e:
        print("db_list_accounts err:", e)
        return []

def _db_set_active(device_id, phone):
    c = _col_active()
    if c is None: return
    try:
        c.update_one({"device_id": device_id},
                     {"$set": {"device_id": device_id, "phone": phone}},
                     upsert=True)
    except Exception as e:
        print("db_set_active err:", e)

def _db_get_active(device_id):
    c = _col_active()
    if c is None: return None
    try:
        doc = c.find_one({"device_id": device_id})
        if doc is None: return None
        return doc.get("phone")
    except Exception as e:
        print("db_get_active err:", e)
        return None

def _db_clear_accounts(device_id):
    c = _col_accounts()
    if c is None: return
    try:
        c.delete_many({"device_id": device_id})
    except Exception as e:
        print("db_clear_accounts err:", e)

def _dev_dir(device_id):
    d = os.path.join(BASE, device_id.replace("/", "_"))
    os.makedirs(d, exist_ok=True)
    return d

def _active_file(device_id):
    return os.path.join(_dev_dir(device_id), "active.txt")

def _load_active(device_id):
    p = _active_file(device_id)
    if os.path.exists(p):
        try: return open(p).read().strip() or None
        except: return None
    return None

def _save_active(device_id, phone):
    try: open(_active_file(device_id), "w").write(phone or "")
    except: pass

def _phone_dir(device_id, phone):
    p = phone.replace("+", "").replace(" ", "")
    d = os.path.join(_dev_dir(device_id), p)
    os.makedirs(d, exist_ok=True)
    return d

def _sess_path(device_id, phone): return os.path.join(_phone_dir(device_id, phone), "session.txt")
def _meta_path(device_id, phone): return os.path.join(_phone_dir(device_id, phone), "meta.json")

def _save_meta(device_id, phone, api_id, api_hash):
    try:
        json.dump({"api_id": api_id, "api_hash": api_hash, "phone": phone},
                  open(_meta_path(device_id, phone), "w"))
    except: pass

def _load_meta(device_id, phone):
    p = _meta_path(device_id, phone)
    if not os.path.exists(p): return None
    try: return json.load(open(p))
    except: return None

def _store_session(device_id, phone, api_id, api_hash, sess):
    try: open(_sess_path(device_id, phone), "w").write(sess)
    except: pass
    _save_meta(device_id, phone, api_id, api_hash)
    _db_save_account(device_id, phone, api_id, api_hash, sess)

def _get_session_info(device_id, phone):
    doc = _db_get_account(device_id, phone)
    if doc is not None and doc.get("session"):
        return {"session": doc["session"], "api_id": doc.get("api_id"),
                "api_hash": doc.get("api_hash"), "phone": phone}
    if os.path.exists(_sess_path(device_id, phone)):
        meta = _load_meta(device_id, phone)
        if meta is None: meta = {}
        return {"session": open(_sess_path(device_id, phone)).read().strip(),
                "api_id": meta.get("api_id"), "api_hash": meta.get("api_hash"),
                "phone": phone}
    return None

def _get_loop(key):
    if key not in _loops:
        _loops[key] = asyncio.new_event_loop()
    return _loops[key]

def _run(device_id, coro):
    return _get_loop(device_id).run_until_complete(coro)

def get_client(device_id, phone):
    phone = phone.strip()
    if not phone.startswith("+"): phone = "+" + phone
    ck = f"{device_id}:{phone}"
    if ck in _client_cache:
        return _client_cache[ck]
    info = _get_session_info(device_id, phone)
    if info is None or not info.get("session"):
        return None
    if not info.get("api_id") or not info.get("api_hash"):
        return None
    c = TelegramClient(StringSession(info["session"]), int(info["api_id"]), info["api_hash"],
                       sequential_updates=True, flood_sleep_threshold=60)
    _client_cache[ck] = c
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
    device_id = _dev()
    d = request.json
    if d is None: d = {}
    phone = (d.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    try:
        api_id = int(d.get("api_id"))
    except:
        return jsonify({"ok": False, "error": "api_id সংখ্যা হতে হবে"})
    api_hash = (d.get("api_hash") or "").strip()
    if len(api_hash) < 20:
        return jsonify({"ok": False, "error": "api_hash সঠিক নয়"})

    if _get_session_info(device_id, phone) is not None:
        _save_active(device_id, phone)
        _db_set_active(device_id, phone)
        _active_map[device_id] = phone
        return jsonify({"ok": True, "already": True, "phone": phone})

    _db_clear_accounts(device_id)
    dev_path = _dev_dir(device_id)
    for item in os.listdir(dev_path):
        full = os.path.join(dev_path, item)
        if os.path.isdir(full) and not item.startswith("."):
            shutil.rmtree(full, ignore_errors=True)

    _save_meta(device_id, phone, api_id, api_hash)

    lp = asyncio.new_event_loop()
    _loops[device_id] = lp
    cl = TelegramClient(StringSession(), api_id, api_hash)

    async def _go():
        await cl.connect()
        sent = await cl.send_code_request(phone)
        return sent.phone_code_hash

    try:
        h = lp.run_until_complete(_go())
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})
    _pending[device_id + ":" + phone] = {"client": cl, "hash": h, "loop": lp, "phone": phone}
    return jsonify({"ok": True, "phone": phone})

@app.route("/tg/verify", methods=["POST"])
def tg_verify():
    device_id = _dev()
    d = request.json
    if d is None: d = {}
    phone = (d.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    api_id = d.get("api_id")
    api_hash = d.get("api_hash")
    code = (d.get("code") or "").strip()
    key = device_id + ":" + phone
    e = _pending.get(key)
    if e is None:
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
        _pending.pop(key, None)

    _store_session(device_id, phone, int(api_id), str(api_hash), sess)
    _active_map[device_id] = phone
    _save_active(device_id, phone)
    _db_set_active(device_id, phone)
    return jsonify({"ok": True, "phone": phone,
                    "name": getattr(me, "first_name", "User") or "User"})

@app.route("/tg/list")
def tg_list():
    device_id = _dev()
    out = []
    seen = set()
    for doc in _db_list_accounts(device_id):
        ph = doc.get("phone")
        if ph is not None and ph not in seen:
            seen.add(ph)
            out.append({"phone": ph, "connected": True})
    dev_path = _dev_dir(device_id)
    if os.path.exists(dev_path):
        for p in os.listdir(dev_path):
            if p.startswith("."): continue
            full = os.path.join(dev_path, p)
            if not os.path.isdir(full): continue
            ph = "+" + p
            if ph not in seen and os.path.exists(_sess_path(device_id, ph)):
                seen.add(ph)
                out.append({"phone": ph, "connected": True})
    return jsonify({"accounts": out})

@app.route("/tg/remove", methods=["POST"])
def tg_remove():
    device_id = _dev()
    d = request.json
    if d is None: d = {}
    phone = d.get("phone") or ""
    phone = phone.strip()
    if not phone.startswith("+"): phone = "+" + phone
    pdir = _phone_dir(device_id, phone)
    shutil.rmtree(pdir, ignore_errors=True)
    _client_cache.pop(f"{device_id}:{phone}", None)
    _db_delete_account(device_id, phone)
    if _load_active(device_id) == phone:
        _save_active(device_id, "")
    if _active_map.get(device_id) == phone:
        _active_map.pop(device_id, None)
    return jsonify({"ok": True})

@app.route("/tg/set_active", methods=["POST"])
def tg_set_active():
    device_id = _dev()
    d = request.json
    if d is None: d = {}
    phone = (d.get("phone") or "").strip()
    if not phone.startswith("+"): phone = "+" + phone
    _active_map[device_id] = phone
    _save_active(device_id, phone)
    _db_set_active(device_id, phone)
    return jsonify({"ok": True, "active": phone})

@app.route("/tg/select", methods=["POST"])
def tg_select():
    return tg_set_active()

def _resolve_active(device_id):
    ph = _active_map.get(device_id)
    if ph is None:
        ph = _load_active(device_id)
    if ph is None:
        ph = _db_get_active(device_id)
    if ph is not None:
        _active_map[device_id] = ph
        return ph
    for doc in _db_list_accounts(device_id):
        phone = doc.get("phone")
        if phone is not None:
            _active_map[device_id] = phone
            _save_active(device_id, phone)
            _db_set_active(device_id, phone)
            return phone
    dev_path = _dev_dir(device_id)
    if os.path.exists(dev_path):
        for p in os.listdir(dev_path):
            full = os.path.join(dev_path, p)
            if not os.path.isdir(full): continue
            phone = "+" + p
            if os.path.exists(_sess_path(device_id, phone)):
                _active_map[device_id] = phone
                _save_active(device_id, phone)
                _db_set_active(device_id, phone)
                return phone
    return None

@app.route("/tg/auto_select", methods=["POST"])
def tg_auto_select():
    device_id = _dev()
    ph = _resolve_active(device_id)
    if ph is not None:
        return jsonify({"ok": True, "active": ph})
    return jsonify({"ok": False, "error": "কোনো অ্যাকাউন্ট নেই"})

def _client_or_fail():
    device_id = _dev()
    phone = _resolve_active(device_id)
    if phone is None:
        return None, device_id, None, jsonify({"error": "কোনো নাম্বার সিলেক্ট করা নেই"})
    c = get_client(device_id, phone)
    if c is None:
        return None, device_id, phone, jsonify({"error": "এই নাম্বারের session নেই"})
    return c, device_id, phone, None

@app.route("/get_data")
def get_data():
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
    async def fetch_data():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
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
    result = _run(device_id, fetch_data())
    return jsonify({"data": result})

@app.route("/get_code")
def get_code():
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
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
    code = _run(device_id, fetch_code())
    return jsonify({"code": code})

@app.route("/get_extra_2fa_code")
def get_extra_2fa_code():
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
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
    code = _run(device_id, fetch_extra())
    return jsonify({"code": code})

@app.route("/send_2fa_key/<path:key>")
def send_2fa_key(key):
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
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
    code = _run(device_id, handle_key())
    return jsonify({"code": code})

@app.route("/cancel_task")
def cancel_task():
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
    async def do_cancel():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await click_button(c, entity, "Cancel")
        await asyncio.sleep(2)
        try: await c.send_message(entity, "/start")
        except: pass
        await asyncio.sleep(2)
        return True
    ok = _run(device_id, do_cancel())
    return jsonify({"ok": ok})

@app.route("/confirm/<username>")
def confirm(username):
    c, device_id, phone, err = _client_or_fail()
    if err is not None: return err
    async def send_confirm():
        await _ensure_connected(c)
        entity = await c.get_entity(BOT)
        await asyncio.sleep(1)
        clicked = await click_button(c, entity, "Account registered")
        if not clicked:
            await c.send_message(entity, "Account registered")
        return True
    ok = _run(device_id, send_confirm())
    return jsonify({"ok": ok})

@app.route("/health")
def health():
    _init_mongo()
    device_id = _dev()
    phone = _resolve_active(device_id)
    return jsonify({"ok": True, "active": phone or "", "mongo": _mongo_db is not None})

@app.route("/dashboard")
def dashboard():
    return send_file("dashboard.html")

if __name__ == "__main__":
    print("Server starting...")
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
