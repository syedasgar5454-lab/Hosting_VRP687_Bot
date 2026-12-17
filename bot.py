"""
Telegram Bot Hosting Bot  -  SINGLE FILE version.
Chalane ke liye:  pip install -r requirements.txt  ->  .env bharo  ->  python bot.py
"""
import asyncio
import hashlib
import html
import importlib.util
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import aiohttp
import psutil
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiohttp import web
from dotenv import load_dotenv

try:
    import pwd
    import resource
except ImportError:  # Windows
    pwd = resource = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("hostbot")
esc = html.escape

# =============================================================================
# 1. CONFIG  (saari settings .env / environment se)
# =============================================================================
load_dotenv()


def _int(name, default):
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{name} number hona chahiye, mila: {raw!r}")


BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN set nahi hai. @BotFather se token lekar .env mein daalo.")
_owner = os.getenv("OWNER_ID", "").strip()
if not _owner.lstrip("-").isdigit():
    raise SystemExit("OWNER_ID set nahi hai (aapki numeric ID, @userinfobot se milti hai).")
OWNER_ID = int(_owner)
ADMIN_IDS = {OWNER_ID} | {int(x) for x in re.split(r"[,\s]+", os.getenv("ADMIN_IDS", ""))
                          if x.strip().lstrip("-").isdigit()}

BASE_DIR = Path(__file__).parent.resolve()
DATA_DIR = Path(os.getenv("DATA_DIR") or (BASE_DIR / "data")).resolve()
DB_DIR, LOGS_DIR = DATA_DIR / "db", DATA_DIR / "logs"       # sirf host ke liye
USERS_DIR, HOME_DIR = DATA_DIR / "users", DATA_DIR / "home"
for _d in (DB_DIR, LOGS_DIR, USERS_DIR, HOME_DIR):
    _d.mkdir(parents=True, exist_ok=True)

MAX_FILES_PER_USER = _int("MAX_FILES_PER_USER", 20)
MAX_RUNNING_PER_USER = _int("MAX_RUNNING_PER_USER", 2)
MEMORY_LIMIT_MB = _int("MEMORY_LIMIT_MB", 400)
UPLOAD_MAX_MB = min(_int("UPLOAD_MAX_MB", 20), 20)
MAX_AUTO_RESTARTS = _int("MAX_AUTO_RESTARTS", 5)
PORT = _int("PORT", 8080)
RENDER_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")


def is_admin(uid):
    return uid in ADMIN_IDS


# =============================================================================
# 2. DATABASE (SQLite)
# =============================================================================
_lock = threading.Lock()
_conn = sqlite3.connect(DB_DIR / "hostbot.db", check_same_thread=False)
_conn.row_factory = sqlite3.Row
_conn.executescript("""
CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, name TEXT, joined TEXT, banned INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS files (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, name TEXT NOT NULL,
    kind TEXT NOT NULL, added TEXT, UNIQUE (user_id, name));
CREATE TABLE IF NOT EXISTS running (file_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS yt_ok (user_id INTEGER PRIMARY KEY, ts TEXT);
""")
_conn.commit()


def _now():
    return datetime.now().isoformat(timespec="seconds")


def q(sql, params=(), fetch=None):
    with _lock:
        cur = _conn.execute(sql, params)
        _conn.commit()
        if fetch == "one":
            return cur.fetchone()
        if fetch == "all":
            return cur.fetchall()
        return cur.lastrowid


def touch_user(uid, name):
    q("INSERT OR IGNORE INTO users (user_id, name, joined) VALUES (?, ?, ?)", (uid, name, _now()))


def is_banned(uid):
    r = q("SELECT banned FROM users WHERE user_id = ?", (uid,), "one")
    return bool(r and r["banned"])


def set_banned(uid, banned):
    touch_user(uid, "")
    q("UPDATE users SET banned = ? WHERE user_id = ?", (1 if banned else 0, uid))


def all_user_ids():
    return [r["user_id"] for r in q("SELECT user_id FROM users WHERE banned = 0", fetch="all")]


def count_users():
    return q("SELECT COUNT(*) c FROM users", fetch="one")["c"]


def get_setting(key, default=""):
    r = q("SELECT value FROM settings WHERE key = ?", (key,), "one")
    return r["value"] if r else default


def set_setting(key, value):
    q("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def del_setting(key):
    q("DELETE FROM settings WHERE key = ?", (key,))


def _setting_int(key, default):
    try:
        return int(get_setting(key, ""))
    except (TypeError, ValueError):
        return default


def global_limits():
    """(max_files, max_running) - admin panel se badalte hain, .env sirf default hai."""
    return (_setting_int("max_files", MAX_FILES_PER_USER),
            _setting_int("max_running", MAX_RUNNING_PER_USER))


def user_limits(uid):
    """(max_files, max_running) - user ka personal limit ho to wo, warna global."""
    files, run = global_limits()
    raw = get_setting(f"ulimit:{uid}")
    if raw:
        try:
            d = json.loads(raw)
            files, run = int(d.get("files", files)), int(d.get("run", run))
        except (ValueError, TypeError, AttributeError):
            pass
    return files, run


def set_user_limit(uid, files, run=None):
    set_setting(f"ulimit:{uid}", json.dumps({"files": files, "run": global_limits()[1] if run is None else run}))


def add_file(uid, name, kind):
    q("INSERT OR IGNORE INTO files (user_id, name, kind, added) VALUES (?, ?, ?, ?)", (uid, name, kind, _now()))
    q("UPDATE files SET kind = ? WHERE user_id = ? AND name = ?", (kind, uid, name))
    return file_by_name(uid, name)["id"]


def get_file(fid):
    return q("SELECT * FROM files WHERE id = ?", (fid,), "one")


def file_by_name(uid, name):
    return q("SELECT * FROM files WHERE user_id = ? AND name = ?", (uid, name), "one")


def list_files(uid):
    return q("SELECT * FROM files WHERE user_id = ? ORDER BY name", (uid,), "all")


def count_files(uid):
    return q("SELECT COUNT(*) c FROM files WHERE user_id = ?", (uid,), "one")["c"]


def count_all_files():
    return q("SELECT COUNT(*) c FROM files", fetch="one")["c"]


def remove_file(fid):
    q("DELETE FROM running WHERE file_id = ?", (fid,))
    q("DELETE FROM files WHERE id = ?", (fid,))


def remember_running(fid):
    q("INSERT OR IGNORE INTO running (file_id) VALUES (?)", (fid,))


def forget_running(fid):
    q("DELETE FROM running WHERE file_id = ?", (fid,))


def list_running():
    return [r["file_id"] for r in q("SELECT r.file_id FROM running r JOIN files f ON f.id = r.file_id", fetch="all")]


# =============================================================================
# 3. UTILS (safe names, zip, sandbox user)
# =============================================================================
MAX_ZIP_UNCOMPRESSED = 200 * 1024 * 1024
ENTRY_NAMES = {"main.py", "bot.py", "app.py", "run.py", "start.py", "__main__.py",
               "index.js", "main.js", "bot.js", "app.js", "server.js"}

# Docker mein root se chalne par user scripts 'sandbox' user ban kar chalti hain
SANDBOX = None
if pwd and hasattr(os, "geteuid") and os.geteuid() == 0:
    try:
        _pw = pwd.getpwnam("sandbox")
        SANDBOX = (_pw.pw_uid, _pw.pw_gid)
    except KeyError:
        pass


def safe_name(name):
    name = os.path.basename((name or "file").replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._\- ]", "_", name).strip()
    if name.startswith(".") and name.lower() != ".env":
        name = name.lstrip(".")
    return (name or "file")[:60]


def chown_path(path):
    if SANDBOX:
        try:
            os.chown(path, *SANDBOX)
        except OSError:
            pass


def chown_tree(path):
    if not SANDBOX:
        return
    chown_path(path)
    for root, dirs, files in os.walk(path):
        for n in dirs + files:
            chown_path(os.path.join(root, n))


def init_dirs():
    os.chmod(DB_DIR, 0o700)
    os.chmod(LOGS_DIR, 0o700)
    chown_path(USERS_DIR)
    chown_path(HOME_DIR)


def user_dir(uid):
    d = USERS_DIR / str(uid)
    if not d.exists():
        d.mkdir(parents=True)
        chown_path(d)
    return d


def resolve_user_path(uid, rel):
    base = (USERS_DIR / str(uid)).resolve()
    p = (base / rel).resolve()
    return p if base in p.parents else None


def log_path(fid):
    return LOGS_DIR / f"{fid}.log"


def tail(path, nbytes=2500):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - nbytes))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def safe_extract(zip_path, dest):
    """Zip-slip safe extract. Ek hi top folder ho to use hata deta hai."""
    dest = Path(dest).resolve()
    names, total = [], 0
    with zipfile.ZipFile(zip_path) as zf:
        members = []
        for m in zf.infolist():
            n = m.filename.replace("\\", "/")
            if m.is_dir() or n.startswith("/") or ".." in n.split("/") or n.startswith("__MACOSX"):
                continue
            members.append((m, n))
        tops = {n.split("/")[0] for _, n in members}
        strip = len(tops) == 1 and all("/" in n for _, n in members)
        for m, n in members:
            total += m.file_size
            if total > MAX_ZIP_UNCOMPRESSED:
                raise ValueError("ZIP bahut bada hai (extract hone par 200MB se zyada)")
            rel = n.split("/", 1)[1] if strip else n
            target = (dest / rel).resolve()
            if dest not in target.parents:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(m) as src, open(target, "wb") as out:
                out.write(src.read())
            names.append(rel)
    return names


def find_entries(names):
    code = [n for n in names if n.lower().endswith((".py", ".js")) and "node_modules/" not in n]
    entries = [n for n in code if Path(n).name.lower() in ENTRY_NAMES]
    if not entries and code:
        depth = min(n.count("/") for n in code)
        entries = [n for n in code if n.count("/") == depth]
    return entries[:10]


def child_env():
    """Sirf zaroori variables - BOT_TOKEN jaise host secrets script ko nahi milte."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
    env.update({"HOME": str(HOME_DIR), "PYTHONUNBUFFERED": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1",
                "npm_config_cache": str(HOME_DIR / ".npm")})
    return env


def demote(limits=True, address_space=True):
    def _fn():
        if limits and resource:
            try:
                if address_space:
                    mem = MEMORY_LIMIT_MB * 1024 * 1024
                    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
                resource.setrlimit(resource.RLIMIT_FSIZE, (100 * 1024 * 1024,) * 2)
                resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            except (ValueError, OSError):
                pass
        if SANDBOX:
            os.setgroups([])
            os.setgid(SANDBOX[1])
            os.setuid(SANDBOX[0])
    return _fn


# =============================================================================
# 4. RUNNER (scripts chalana / rokna / auto-restart)
# =============================================================================
IMPORT_TO_PIP = {
    "telebot": "pyTelegramBotAPI", "telegram": "python-telegram-bot", "pyrogram": "pyrogram",
    "tgcrypto": "TgCrypto", "telethon": "Telethon", "PIL": "Pillow", "cv2": "opencv-python-headless",
    "bs4": "beautifulsoup4", "yaml": "PyYAML", "dotenv": "python-dotenv", "Crypto": "pycryptodome",
    "Cryptodome": "pycryptodomex", "jwt": "PyJWT", "dateutil": "python-dateutil", "discord": "discord.py",
    "yt_dlp": "yt-dlp", "sklearn": "scikit-learn", "websocket": "websocket-client", "serial": "pyserial",
}
STDLIB = set(sys.stdlib_module_names)


@dataclass
class Proc:
    proc: subprocess.Popen
    log: object
    user_id: int
    started: float = field(default_factory=time.time)
    restarts: int = 0


procs = {}          # file_id -> Proc
_starting = set()
notify = None       # async fn(user_id, text)


def is_running(fid):
    p = procs.get(fid)
    return bool(p and p.proc.poll() is None)


def running_count(uid):
    return sum(1 for fid in procs if is_running(fid) and procs[fid].user_id == uid)


def all_running():
    return [fid for fid in procs if is_running(fid)]


def _find_upwards(start, filename, uid):
    root = (USERS_DIR / str(uid)).resolve()
    d = start.resolve()
    while d == root or root in d.parents:
        if (d / filename).is_file():
            return d / filename
        if d == root:
            break
        d = d.parent
    return None


def _run_as_sandbox(cmd, cwd, timeout):
    return subprocess.run(cmd, cwd=str(cwd), env=child_env(), capture_output=True, text=True,
                          timeout=timeout, preexec_fn=demote(limits=False))


def _imports(path):
    mods = set()
    try:
        for m in re.finditer(r"^\s*(?:import|from)\s+([A-Za-z0-9_]+)", path.read_text(errors="ignore"), re.M):
            mods.add(m.group(1))
    except OSError:
        pass
    return mods


def prepare(path, uid):
    """Blocking: pip/npm install. asyncio.to_thread se chalao."""
    notes = []
    try:
        if path.suffix.lower() == ".py":
            req = _find_upwards(path.parent, "requirements.txt", uid)
            if req:
                marker = req.parent / f".deps_{hashlib.sha1(req.read_bytes()).hexdigest()[:10]}"
                if not marker.exists():
                    r = _run_as_sandbox([sys.executable, "-m", "pip", "install", "--user", "--quiet",
                                         "--break-system-packages", "-r", str(req)], path.parent, 600)
                    if r.returncode == 0:
                        marker.write_text("ok")
                        chown_path(marker)
                        notes.append("requirements.txt install ho gayi")
                    else:
                        notes.append("requirements.txt install FAIL: " + (r.stderr or "")[-400:])
            local = {p.stem for p in path.parent.glob("*.py")} | {p.name for p in path.parent.iterdir() if p.is_dir()}
            for mod in sorted(_imports(path)):
                if mod in STDLIB or mod in local or mod == "__future__":
                    continue
                if importlib.util.find_spec(mod) is None:
                    pkg = IMPORT_TO_PIP.get(mod, mod)
                    r = _run_as_sandbox([sys.executable, "-m", "pip", "install", "--user", "--quiet",
                                         "--break-system-packages", pkg], path.parent, 300)
                    notes.append(f"{pkg}: " + ("installed" if r.returncode == 0 else "install FAIL"))
        elif path.suffix.lower() == ".js":
            pkg = _find_upwards(path.parent, "package.json", uid)
            if pkg and not (pkg.parent / "node_modules").exists():
                r = _run_as_sandbox(["npm", "install", "--omit=dev", "--no-audit", "--no-fund"], pkg.parent, 600)
                notes.append("npm install ok" if r.returncode == 0 else "npm install FAIL: " + (r.stderr or "")[-400:])
    except Exception as e:  # noqa: BLE001
        notes.append(f"dependency step error: {e}")
    return notes


async def start_script(fid, append=False):
    """Returns (ok, message)."""
    f = get_file(fid)
    if not f or f["kind"] not in ("py", "js"):
        return False, "Ye file run nahi ho sakti."
    uid = f["user_id"]
    if is_running(fid) or fid in _starting:
        return False, "Script pehle se chal rahi hai."
    max_run = user_limits(uid)[1]
    if not is_admin(uid) and running_count(uid) >= max_run:
        return False, f"Ek saath maximum {max_run} scripts chal sakti hain. Pehle koi ek stop karo."
    path = resolve_user_path(uid, f["name"])
    if not path or not path.is_file():
        return False, "File server par nahi mili (redeploy ke baad hat gayi?). Dobara upload karo."

    _starting.add(fid)
    try:
        lp = log_path(fid)
        if not append:
            lp.write_bytes(b"")
        logf = open(lp, "ab")
        try:
            for n in await asyncio.to_thread(prepare, path, uid):
                logf.write(f"[host] {n}\n".encode())
            logf.flush()
            if f["kind"] == "py":
                cmd, dm = [sys.executable, "-u", str(path)], demote(True, True)
            else:
                cmd, dm = ["node", f"--max-old-space-size={MEMORY_LIMIT_MB}", str(path)], demote(True, False)
            proc = subprocess.Popen(cmd, cwd=str(path.parent), stdout=logf, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, env=child_env(), preexec_fn=dm,
                                    start_new_session=True)
        except Exception as e:  # noqa: BLE001
            logf.close()
            return False, f"Start nahi hui: {e}"
        procs[fid] = Proc(proc=proc, log=logf, user_id=uid)
        remember_running(fid)
        log.info("Started %s (file %s, pid %s)", f["name"], fid, proc.pid)
        return True, f"Script start ho gayi (PID {proc.pid})."
    finally:
        _starting.discard(fid)


def _kill(p):
    try:
        parent = psutil.Process(p.proc.pid)
        group = parent.children(recursive=True) + [parent]
    except psutil.NoSuchProcess:
        group = []
    for x in group:
        try:
            x.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(group, timeout=3)
    for x in alive:
        try:
            x.kill()
        except psutil.Error:
            pass
    try:
        p.proc.wait(timeout=2)
        p.log.close()
    except Exception:  # noqa: BLE001
        pass


async def stop_script(fid, forget=True):
    p = procs.pop(fid, None)
    if forget:
        forget_running(fid)
    if not p:
        return False
    await asyncio.to_thread(_kill, p)
    return True


def stop_all():
    """Shutdown par scripts band, par 'running' flag DB mein rehta hai (restart ke baad wapas chalane ke liye)."""
    for p in list(procs.values()):
        _kill(p)
    procs.clear()


async def restore():
    for fid in list_running():
        ok, msg = await start_script(fid, append=True)
        log.info("Restore file %s: %s", fid, msg)
        if not ok and "nahi mili" in msg:
            forget_running(fid)
        await asyncio.sleep(1)


async def watchdog():
    """Crash hui scripts ko dobara chalata hai (lagataar MAX_AUTO_RESTARTS baar tak)."""
    while True:
        await asyncio.sleep(15)
        for fid, p in list(procs.items()):
            try:
                code = p.proc.poll()
                if code is None:
                    continue
                procs.pop(fid, None)
                try:
                    p.log.write(f"\n[host] script exit ho gayi (code {code})\n".encode())
                    p.log.close()
                except Exception:  # noqa: BLE001
                    pass
                restarts = 0 if time.time() - p.started > 120 else p.restarts
                f = get_file(fid)
                if not f:
                    continue
                if restarts >= MAX_AUTO_RESTARTS:
                    forget_running(fid)
                    if notify:
                        await notify(p.user_id, f"⚠️ <b>{esc(f['name'])}</b> baar-baar crash ho rahi hai, "
                                                "isliye auto-restart band kar diya. Logs dekho aur dobara run karo.")
                    continue
                ok, _ = await start_script(fid, append=True)
                if ok:
                    procs[fid].restarts = restarts + 1
                else:
                    forget_running(fid)
            except Exception:  # noqa: BLE001
                log.exception("watchdog error for file %s", fid)


# =============================================================================
# 5. USER HANDLERS
# =============================================================================
user_router = Router()
ALLOWED_EXT = {".py", ".js", ".zip", ".txt", ".json"}  # + .env


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def menu_kb(uid=None):
    rows = [[("📁 My Files", "files"), ("🟢 Running", "running")],
            [("📤 Upload kaise karein", "howto"), ("ℹ️ Help", "help")]]
    if uid is not None and is_admin(uid):
        rows.append([("🛠 Admin Panel", "adm:home")])
    return kb(*rows)


async def edit(c, text, markup=None):
    try:
        await c.message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


def own_file(c):
    try:
        f = get_file(int(c.data.split(":", 1)[1]))
    except (ValueError, IndexError):
        return None
    return f if f and f["user_id"] == c.from_user.id else None


def panel(f, note=""):
    runnable = f["kind"] in ("py", "js")
    running = is_running(f["id"])
    text = (f"📄 <b>{esc(f['name'])}</b>\nType: <code>{f['kind']}</code>\n"
            + (f"Status: {'🟢 Running' if running else '🔴 Stopped'}\n" if runnable else "")
            + (f"\n{note}" if note else ""))
    rows = []
    if runnable:
        rows.append([("🛑 Stop", f"stop:{f['id']}") if running else ("▶️ Run", f"run:{f['id']}"),
                     ("📋 Logs", f"logs:{f['id']}")])
        rows.append([("🔄 Refresh", f"f:{f['id']}"), ("🗑 Delete", f"del:{f['id']}")])
    else:
        rows.append([("🗑 Delete", f"del:{f['id']}")])
    rows.append([("📁 My Files", "files"), ("🏠 Menu", "menu")])
    return text, kb(*rows)


def files_view(uid, only_running=False):
    files = list_files(uid)
    if only_running:
        files = [f for f in files if is_running(f["id"])]
    rows = []
    for f in files[:50]:
        icon = "🟢" if is_running(f["id"]) else ("📄" if f["kind"] in ("py", "js") else "🗂")
        rows.append([(f"{icon} {f['name']}"[:60], f"f:{f['id']}")])
    rows.append([("🏠 Menu", "menu")])
    title = "🟢 <b>Running scripts</b>" if only_running else "📁 <b>Aapki files</b>"
    if len(rows) == 1:
        title += "\n\nAbhi kuch nahi hai." if only_running else "\n\nAbhi koi file nahi. Mujhe .py, .js ya .zip bhejo."
    return title, kb(*rows)


def welcome(name, uid=None):
    max_files, max_run = user_limits(uid) if uid else global_limits()
    return (f"👋 <b>Namaste {esc(name or 'dost')}!</b>\n\n"
            "Main ek <b>Bot Hosting</b> bot hoon. Apna bot ka code (.py / .js / .zip) bhejo, main use 24/7 chalaunga.\n\n"
            f"• Maximum {max_files} files, ek saath {max_run} scripts\n"
            "• Libraries apne aap install hoti hain\n• Crash hone par auto-restart\n\nNeeche se shuru karo 👇")


HOWTO = ("📤 <b>Upload kaise karein</b>\n\n"
         "1️⃣ <b>Single file:</b> <code>.py</code> ya <code>.js</code> file bhejo.\n"
         "2️⃣ <b>Project:</b> sab files ka <code>.zip</code> bhejo (main.py / bot.py / index.js entry file hogi).\n"
         "3️⃣ <b>Token/secrets:</b> code mein daalo, ya <code>.env</code> file bhejo.\n"
         "4️⃣ Libraries ke liye <code>requirements.txt</code> bhejo.\n"
         "5️⃣ <b>My Files</b> se file kholo → ▶️ Run.\n\n"
         "⚠️ Apne hosted bot ka token <b>alag</b> hona chahiye (is host bot ka nahi).")


@user_router.message(Command("start"))
async def cmd_start(m: Message):
    await m.answer(welcome(m.from_user.first_name, m.from_user.id), reply_markup=menu_kb(m.from_user.id))


@user_router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(HOWTO + "\n\n<b>Commands:</b> /start /files /help", reply_markup=menu_kb(m.from_user.id))


@user_router.message(Command("files"))
async def cmd_files(m: Message):
    text, markup = files_view(m.from_user.id)
    await m.answer(text, reply_markup=markup)


@user_router.callback_query(F.data == "menu")
async def cb_menu(c: CallbackQuery):
    await edit(c, welcome(c.from_user.first_name, c.from_user.id), menu_kb(c.from_user.id))
    await c.answer()


@user_router.callback_query(F.data.in_({"howto", "help"}))
async def cb_howto(c: CallbackQuery):
    await edit(c, HOWTO, kb([("🏠 Menu", "menu")]))
    await c.answer()


@user_router.callback_query(F.data == "files")
async def cb_files(c: CallbackQuery):
    text, markup = files_view(c.from_user.id)
    await edit(c, text, markup)
    await c.answer()


@user_router.callback_query(F.data == "running")
async def cb_running(c: CallbackQuery):
    text, markup = files_view(c.from_user.id, only_running=True)
    await edit(c, text, markup)
    await c.answer()


@user_router.callback_query(F.data.startswith("f:"))
async def cb_file(c: CallbackQuery):
    f = own_file(c)
    if not f:
        return await c.answer("File nahi mili.", show_alert=True)
    text, markup = panel(f)
    await edit(c, text, markup)
    await c.answer()


@user_router.callback_query(F.data.startswith("run:"))
async def cb_run(c: CallbackQuery):
    f = own_file(c)
    if not f:
        return await c.answer("File nahi mili.", show_alert=True)
    await c.answer("Starting...")
    await edit(c, f"⏳ <b>{esc(f['name'])}</b>\nDependencies check karke start kar raha hoon...")
    ok, msg = await start_script(f["id"])
    text, markup = panel(f, ("✅ " if ok else "❌ ") + esc(msg))
    await edit(c, text, markup)


@user_router.callback_query(F.data.startswith("stop:"))
async def cb_stop(c: CallbackQuery):
    f = own_file(c)
    if not f:
        return await c.answer("File nahi mili.", show_alert=True)
    await stop_script(f["id"])
    await c.answer("Stopped ✅")
    text, markup = panel(f, "🛑 Script stop kar di gayi.")
    await edit(c, text, markup)


@user_router.callback_query(F.data.startswith("logs:"))
async def cb_logs(c: CallbackQuery):
    f = own_file(c)
    if not f:
        return await c.answer("File nahi mili.", show_alert=True)
    raw = tail(log_path(f["id"]), 2500).strip() or "(abhi koi output nahi)"
    body = esc(raw)
    while len(body) > 3400:
        raw = raw[len(raw) // 4:]
        body = esc(raw)
    status = "🟢 Running" if is_running(f["id"]) else "🔴 Stopped"
    await edit(c, f"📋 <b>{esc(f['name'])}</b> — {status}\n\n<pre>{body}</pre>",
               kb([("🔄 Refresh", f"logs:{f['id']}"), ("⬅️ Back", f"f:{f['id']}")]))
    await c.answer()


@user_router.callback_query(F.data.startswith("del:"))
async def cb_delete(c: CallbackQuery):
    f = own_file(c)
    if not f:
        return await c.answer("File nahi mili.", show_alert=True)
    await stop_script(f["id"])
    path = resolve_user_path(f["user_id"], f["name"])
    if path and path.is_file():
        path.unlink()
    log_path(f["id"]).unlink(missing_ok=True)
    remove_file(f["id"])
    await c.answer("Delete ho gayi 🗑")
    text, markup = files_view(c.from_user.id)
    await edit(c, text, markup)


@user_router.message(F.document)
async def on_document(m: Message, bot: Bot):
    uid, doc = m.from_user.id, m.document
    name = safe_name(doc.file_name)
    ext = Path(name).suffix.lower()
    if not (name.lower() == ".env" or ext in ALLOWED_EXT):
        return await m.answer("❌ Sirf <code>.py .js .zip</code> (aur requirements.txt, package.json, .env, .json, .txt) "
                              "files support hoti hain.")
    if doc.file_size and doc.file_size > UPLOAD_MAX_MB * 1024 * 1024:
        return await m.answer(f"❌ File {UPLOAD_MAX_MB}MB se badi hai.")
    max_files = user_limits(uid)[0]
    if (ext != ".zip" and not file_by_name(uid, name) and not is_admin(uid)
            and count_files(uid) >= max_files):
        return await m.answer(f"❌ Limit puri ho gayi ({max_files} files). Kuch files delete karo.")

    status = await m.answer("⏳ Download ho raha hai...")
    folder = user_dir(uid)
    try:
        if ext == ".zip":
            await _handle_zip(bot, m, status, folder, name, doc)
        else:
            old, note = file_by_name(uid, name), ""
            if old and is_running(old["id"]):
                await stop_script(old["id"])
                note = "\n\n⚠️ Purana version chal raha tha, use stop kar diya. Naya chalane ke liye ▶️ Run dabao."
            dest = folder / name
            await bot.download(doc, destination=dest)
            chown_path(dest)
            kind = "py" if ext == ".py" else "js" if ext == ".js" else "data"
            fid = add_file(uid, name, kind)
            text, markup = panel(get_file(fid), "✅ Upload ho gayi!" + note)
            await status.edit_text(text, reply_markup=markup)
    except Exception as e:  # noqa: BLE001
        log.exception("upload fail")
        await status.edit_text(f"❌ Upload fail: {esc(str(e))}")


async def _handle_zip(bot, m, status, folder, name, doc):
    uid = m.from_user.id
    tmp = folder / f".upload_{doc.file_unique_id}.zip"
    await bot.download(doc, destination=tmp)
    try:
        if not zipfile.is_zipfile(tmp):
            return await status.edit_text("❌ Ye valid ZIP file nahi hai.")
        proj = safe_name(Path(name).stem)[:30] or "project"
        max_files = user_limits(uid)[0]
        others = sum(1 for f in list_files(uid) if not f["name"].startswith(proj + "/"))
        if not is_admin(uid) and others >= max_files:
            return await status.edit_text(f"❌ Limit puri ho gayi ({max_files} files). Kuch files delete karo.")
        for f in list_files(uid):  # purana project saaf karo
            if f["name"].startswith(proj + "/"):
                await stop_script(f["id"])
                log_path(f["id"]).unlink(missing_ok=True)
                remove_file(f["id"])
        proj_dir = folder / proj
        shutil.rmtree(proj_dir, ignore_errors=True)
        proj_dir.mkdir()
        try:
            names = await asyncio.to_thread(safe_extract, tmp, proj_dir)
        except Exception:
            shutil.rmtree(proj_dir, ignore_errors=True)
            raise
        chown_tree(proj_dir)
    finally:
        tmp.unlink(missing_ok=True)

    rows, listed = [], []
    entries = find_entries(names)
    if not is_admin(uid):
        entries = entries[:max(1, max_files - others)]   # limit se zyada entry register nahi hogi
    for rel in entries:
        reg = f"{proj}/{rel}"
        fid = add_file(uid, reg, "py" if rel.endswith(".py") else "js")
        rows.append([(f"📄 {reg}"[:60], f"f:{fid}")])
        listed.append(reg)
    rows.append([("📁 My Files", "files"), ("🏠 Menu", "menu")])
    if listed:
        text = (f"✅ <b>ZIP extract ho gayi</b> — {len(names)} files\n\nRun karne layak files:\n"
                + "\n".join(f"• <code>{esc(x)}</code>" for x in listed) + "\n\nFile chuno aur ▶️ Run dabao.")
    else:
        text = f"✅ ZIP extract ho gayi ({len(names)} files), par koi .py/.js file nahi mili."
    await status.edit_text(text, reply_markup=kb(*rows))


@user_router.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    await m.answer("Mujhe apna bot ka code <b>.py / .js / .zip</b> file ke roop mein bhejo, ya /start dabao.")


# =============================================================================
# 6. ADMIN COMMANDS (sirf ADMIN_IDS)
# =============================================================================
admin_router = Router()
admin_router.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin_router.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))
STARTED = datetime.now()


def _uid(command: CommandObject):
    arg = (command.args or "").strip().split()
    return int(arg[0]) if arg and arg[0].lstrip("-").isdigit() else None


def stats_text():
    vm = psutil.virtual_memory()
    return (f"📊 <b>Stats</b>\n\n👥 Users: {count_users()}\n📁 Files: {count_all_files()}\n"
            f"🟢 Running: {len(all_running())}\n🔒 Locked: {'yes' if get_setting('locked') == '1' else 'no'}\n\n"
            f"⏱ Uptime: {str(datetime.now() - STARTED).split('.')[0]}\n"
            f"🖥 CPU: {psutil.cpu_percent(interval=0.3)}% · RAM: {vm.percent}%\n"
            f"🛡 Sandbox user: {'on' if SANDBOX else 'off'}")


@admin_router.message(Command("stats"))
async def cmd_stats(m: Message):
    await m.answer(stats_text())


@admin_router.message(Command("running"))
async def cmd_running(m: Message):
    lines = []
    for fid in all_running():
        f = get_file(fid)
        if f:
            lines.append(f"• <code>{f['user_id']}</code> — {esc(f['name'])}")
    await m.answer("🟢 <b>Running</b>\n" + "\n".join(lines[:60]) if lines else "Koi script nahi chal rahi.")


@admin_router.message(Command("ban"))
async def cmd_ban(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid is None:
        return await m.answer("Use: /ban &lt;user_id&gt;")
    if is_admin(uid):
        return await m.answer("Admin ko ban nahi kar sakte.")
    set_banned(uid, True)
    for f in list_files(uid):
        await stop_script(f["id"])
    await m.answer(f"🚫 {uid} ban ho gaya, uski scripts band.")


@admin_router.message(Command("unban"))
async def cmd_unban(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid is None:
        return await m.answer("Use: /unban &lt;user_id&gt;")
    set_banned(uid, False)
    await m.answer(f"✅ {uid} unban ho gaya.")


@admin_router.message(Command("stopuser"))
async def cmd_stopuser(m: Message, command: CommandObject):
    uid = _uid(command)
    if uid is None:
        return await m.answer("Use: /stopuser &lt;user_id&gt;")
    n = 0
    for f in list_files(uid):
        n += 1 if await stop_script(f["id"]) else 0
    await m.answer(f"🛑 {n} scripts band ki.")


@admin_router.message(Command("lock"))
async def cmd_lock(m: Message):
    set_setting("locked", "1")
    await m.answer("🔒 Bot lock ho gaya (sirf admins use kar sakte hain).")


@admin_router.message(Command("unlock"))
async def cmd_unlock(m: Message):
    set_setting("locked", "0")
    await m.answer("🔓 Bot unlock ho gaya.")


@admin_router.message(Command("broadcast"))
async def cmd_broadcast(m: Message, command: CommandObject):
    text = (command.args or "").strip()
    if not text:
        return await m.answer("Use: /broadcast &lt;message&gt;")
    ids = all_user_ids()
    await m.answer(f"📣 {len(ids)} users ko bhej raha hoon...")
    ok = fail = 0
    for uid in ids:
        try:
            await m.bot.send_message(uid, text, parse_mode=None)
            ok += 1
        except Exception:  # noqa: BLE001
            fail += 1
        await asyncio.sleep(0.05)
    await m.answer(f"✅ Sent: {ok} · ❌ Failed: {fail}")


@admin_router.message(Command("restart"))
async def cmd_restart(m: Message):
    if m.from_user.id != OWNER_ID:
        return await m.answer("❌ Sirf owner.")
    await m.answer("🔄 Restart ho raha hoon... scripts apne aap wapas chalu ho jayengi.")
    stop_all()
    os.execv(sys.executable, [sys.executable] + sys.argv)


# =============================================================================
# 7. FORCE-JOIN GATE (Telegram channels + YouTube)  -  sab admin panel se manage hota hai
# =============================================================================
JOIN_SEED = [x.strip() for x in os.getenv("JOIN_CHANNELS", "").split(",") if x.strip()]
JOIN_RECHECK_SEC = _int("JOIN_RECHECK_SEC", 300)   # verify ke baad itne sec tak dobara check nahi
YT_MIN_WAIT_SEC = 8        # YouTube verify: pehli dabane ke itne sec baad hi dobara verify chalega
JOIN_CHANNELS = []         # [{"title", "chat", "url"}]
_join_ok = {}              # uid -> last successful telegram check time
_yt_ok = set()             # jin users ne YouTube confirm kar diya
_yt_seen = {}              # uid -> pehli baar Verify dabane ka time


def norm_url(s, tg=False):
    """Link ko saaf karta hai. Galat ho to None."""
    s = (s or "").strip()
    if tg and s.startswith("@") and re.fullmatch(r"@[A-Za-z0-9_]{4,}", s):
        s = "https://t.me/" + s[1:]
    if re.match(r"^(t\.me|telegram\.me|youtube\.com|www\.youtube\.com|m\.youtube\.com|youtu\.be)/", s, re.I):
        s = "https://" + s
    return s if re.fullmatch(r"https?://\S+", s) else None


def _chat_key(s):
    return int(s) if s.lstrip("-").isdigit() else s


def save_join():
    set_setting("join_channels", json.dumps(JOIN_CHANNELS))


def _seed_channels():
    items = [(c, "") for c in JOIN_SEED]
    for i in range(1, 11):
        c = os.getenv(f"JOIN_CHANNEL_{i}", "").strip()
        if c:
            items.append((c, os.getenv(f"JOIN_CHANNEL_{i}_URL", "").strip()))
    out = []
    for c, url in items:
        url = norm_url(url, tg=True) if url else ""
        if c.startswith("@"):
            out.append({"title": c, "chat": c, "url": url or f"https://t.me/{c[1:]}"})
        elif c.lstrip("-").isdigit() and url:
            out.append({"title": f"Channel {len(out) + 1}", "chat": int(c), "url": url})
        else:
            log.warning("Seed channel %s skip: private ID ke saath invite link (JOIN_CHANNEL_n_URL) bhi do", c)
    return out


def load_gate():
    """Start par DB se load. DB khaali ho to sirf pehli baar .env se seed."""
    global JOIN_CHANNELS
    raw = get_setting("join_channels")
    if raw:
        JOIN_CHANNELS = json.loads(raw)
    else:
        JOIN_CHANNELS = _seed_channels()
        if JOIN_CHANNELS:
            save_join()
    if get_setting("yt_url", None) is None:
        yt = norm_url(os.getenv("YOUTUBE_URL", ""))
        set_setting("yt_url", yt or "")
        set_setting("yt_on", "1" if yt else "0")
    _yt_ok.update(r["user_id"] for r in q("SELECT user_id FROM yt_ok", fetch="all"))


def yt_url():
    return get_setting("yt_url")


def yt_active():
    return get_setting("yt_on") == "1" and bool(yt_url())


def yt_confirm(uid):
    q("INSERT OR IGNORE INTO yt_ok (user_id, ts) VALUES (?, ?)", (uid, _now()))
    _yt_ok.add(uid)


def yt_reset():
    """YouTube link badla/hataya to sab users ko dobara subscribe confirm karna padega."""
    q("DELETE FROM yt_ok")
    _yt_ok.clear()
    _yt_seen.clear()


async def join_missing(bot, uid):
    """Wo channels jin mein user member nahi hai. (Bot ko channel mein admin hona zaroori hai.)"""
    missing = []
    for ch in JOIN_CHANNELS:
        try:
            cm = await bot.get_chat_member(ch["chat"], uid)
            ok = cm.status in ("member", "administrator", "creator") or (
                cm.status == "restricted" and getattr(cm, "is_member", False))
            if not ok:
                missing.append(ch)
        except Exception as e:  # noqa: BLE001
            log.warning("get_chat_member fail (%s): %s - bot ko channel mein admin banao", ch["chat"], e)
    return missing


def join_text(missing=(), need_yt=False):
    t = "🔐 <b>Bot use karne se pehle ye karo:</b>\n\n"
    n = 0
    for ch in JOIN_CHANNELS:
        n += 1
        t += f"{n}. {'❌' if ch in missing else '✅'} Telegram: <b>{esc(ch['title'])}</b> join karo\n"
    if yt_active():
        n += 1
        t += f"{n}. {'❌' if need_yt else '✅'} <b>YouTube</b> channel subscribe karo\n"
    return t + "\nSab karne ke baad neeche <b>✅ Verify</b> dabao."


def join_kb():
    rows = [[InlineKeyboardButton(text=f"📢 Join {ch['title'][:40]}", url=ch["url"])]
            for ch in JOIN_CHANNELS if ch.get("url")]
    if yt_active():
        rows.append([InlineKeyboardButton(text="▶️ YouTube Subscribe", url=yt_url())])
    rows.append([InlineKeyboardButton(text="✅ Verify", callback_data="verify")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@user_router.callback_query(F.data == "verify")
async def cb_verify(c: CallbackQuery, bot: Bot):
    uid = c.from_user.id
    missing = await join_missing(bot, uid)
    if missing:
        await c.answer("❌ Abhi ye channel join nahi kiye: " + ", ".join(x["title"] for x in missing),
                       show_alert=True)
        return await edit(c, join_text(missing, yt_active() and uid not in _yt_ok), join_kb())
    _join_ok[uid] = time.time()
    if yt_active() and uid not in _yt_ok:
        # YouTube ka subscription Telegram bot check nahi kar sakta -> user ke confirm par bharosa.
        # Pehli baar dabane par sirf yaad dilata hai, kuch seconds baad dobara dabane par confirm hota hai.
        first = _yt_seen.get(uid)
        if not first or time.time() - first > 600:
            _yt_seen[uid] = time.time()
            await c.answer("▶️ Pehle YouTube channel Subscribe karo, phir dobara ✅ Verify dabao.", show_alert=True)
            return await edit(c, join_text([], True), join_kb())
        if time.time() - first < YT_MIN_WAIT_SEC:
            return await c.answer("⏳ Pehle YouTube par subscribe karo, phir Verify dabao.", show_alert=True)
        yt_confirm(uid)
    await c.answer("✅ Verify ho gaya!")
    await edit(c, welcome(c.from_user.first_name, uid), menu_kb(uid))


# =============================================================================
# 7b. ADMIN PANEL (button wala)  -  /admin
# =============================================================================
admin_pending = {}   # admin uid -> (action, extra)  : admin ka agla text message kis kaam ke liye hai


def home_view():
    files, run = global_limits()
    yt = "ON ✅" if yt_active() else "OFF ❌"
    text = ("🛠 <b>Admin Panel</b>\n\n"
            f"📢 Telegram channels: <b>{len(JOIN_CHANNELS)}</b>\n▶️ YouTube: <b>{yt}</b>\n"
            f"📁 Files per user: <b>{files}</b> · 🟢 Running per user: <b>{run}</b>\n"
            f"🔒 Bot locked: <b>{'yes' if get_setting('locked') == '1' else 'no'}</b>\n\n"
            "Commands: /stats /running /ban /unban /stopuser /broadcast /restart")
    locked = get_setting("locked") == "1"
    return text, kb([("📢 Channels", "adm:ch"), ("▶️ YouTube", "adm:yt")],
                    [("📁 File Limits", "adm:lim"), ("📊 Stats", "adm:stats")],
                    [("🔓 Unlock bot" if locked else "🔒 Lock bot", "adm:lock"), ("🏠 User Menu", "menu")])


def ch_view():
    if JOIN_CHANNELS:
        lines = [f"{i}. <b>{esc(ch['title'])}</b>\n    <code>{esc(str(ch['chat']))}</code>\n    {esc(ch['url'])}"
                 for i, ch in enumerate(JOIN_CHANNELS, 1)]
        text = "📢 <b>Telegram Join Channels</b>\n\n" + "\n\n".join(lines)
    else:
        text = "📢 <b>Telegram Join Channels</b>\n\nAbhi koi channel set nahi hai."
    rows = []
    for i in range(len(JOIN_CHANNELS)):
        rows.append([(f"✏️ Link {i + 1}", f"adm:chedit:{i}"), (f"🗑 Remove {i + 1}", f"adm:chdel:{i}")])
    rows.append([("➕ Channel add karo", "adm:chadd")])
    rows.append([("⬅️ Back", "adm:home")])
    return text, kb(*rows)


def yt_view():
    link = yt_url()
    text = ("▶️ <b>YouTube Subscribe</b>\n\n"
            f"Status: <b>{'ON ✅' if yt_active() else 'OFF ❌'}</b>\n"
            f"Link: {esc(link) if link else '(set nahi hai)'}\n"
            f"Confirm kar chuke users: <b>{len(_yt_ok)}</b>")
    rows = [[("✏️ Link set / change", "adm:yturl")]]
    if link:
        rows.append([("🔴 OFF karo" if yt_active() else "🟢 ON karo", "adm:yttog"), ("🗑 Link hatao", "adm:ytdel")])
    rows.append([("⬅️ Back", "adm:home")])
    return text, kb(*rows)


def lim_view():
    files, run = global_limits()
    n = q("SELECT COUNT(*) c FROM settings WHERE key LIKE 'ulimit:%'", fetch="one")["c"]
    text = ("📁 <b>File Limits</b>\n\nHar user ke liye (global):\n"
            f"• Max files: <b>{files}</b>\n• Ek saath running scripts: <b>{run}</b>\n\n"
            f"👤 Personal limit wale users: <b>{n}</b>\n(Admin par koi limit nahi.)")
    return text, kb([("➖", "adm:lim:f-"), (f"📁 Files: {files}", "adm:noop"), ("➕", "adm:lim:f+")],
                    [("➖", "adm:lim:r-"), (f"🟢 Running: {run}", "adm:noop"), ("➕", "adm:lim:r+")],
                    [("👤 Kisi user ka personal limit", "adm:ulim")],
                    [("⬅️ Back", "adm:home")])


async def add_channel(bot, args):
    """Returns (ok, message). Bot us channel mein admin hona chahiye."""
    if not args:
        return False, ("Channel ID/username bhejo:\n<code>@channel</code>\n"
                       "Private ke liye: <code>-100123456 https://t.me/+invitelink</code>")
    try:
        info = await bot.get_chat(_chat_key(args[0]))
        me = await bot.get_chat_member(info.id, bot.id)
    except Exception as e:  # noqa: BLE001
        return False, (f"❌ Channel nahi mila / bot channel mein nahi hai: {esc(str(e))}\n"
                       "Pehle bot ko channel mein <b>admin</b> banao.")
    if me.status != "administrator":
        return False, "❌ Bot us channel mein admin nahi hai. Admin banao aur dobara add karo."
    uname = "@" + info.username.lower() if info.username else None
    if any(ch["chat"] == info.id or (uname and str(ch["chat"]).lower() == uname) for ch in JOIN_CHANNELS):
        return False, "Ye channel pehle se list mein hai."
    url = norm_url(args[1], tg=True) if len(args) > 1 else (f"https://t.me/{info.username}" if info.username else None)
    if not url:
        return False, ("❌ Link sahi nahi / ye private channel hai — invite link bhi do:\n"
                       f"<code>{info.id} https://t.me/+xxxx</code>")
    JOIN_CHANNELS.append({"title": info.title or str(info.id), "chat": info.id, "url": url})
    save_join()
    _join_ok.clear()
    return True, f"✅ <b>{esc(info.title or '')}</b> add ho gaya. Total {len(JOIN_CHANNELS)} channel."


def _bounded(text, lo, hi):
    return int(text) if text.lstrip("-").isdigit() and lo <= int(text) <= hi else None


@admin_router.message(Command("admin"))
async def cmd_admin(m: Message):
    admin_pending.pop(m.from_user.id, None)
    text, markup = home_view()
    await m.answer(text, reply_markup=markup)


@admin_router.callback_query(F.data.startswith("adm:"))
async def cb_admin(c: CallbackQuery):
    admin_id = c.from_user.id
    admin_pending.pop(admin_id, None)
    parts = c.data.split(":")
    act, arg = parts[1], (parts[2] if len(parts) > 2 else "")
    cancel = lambda back: kb([("❌ Cancel", back)])  # noqa: E731
    answered = False

    if act == "noop":
        return await c.answer()
    if act == "home":
        await edit(c, *home_view())
    elif act == "stats":
        await edit(c, stats_text(), kb([("🔄 Refresh", "adm:stats"), ("⬅️ Back", "adm:home")]))
    elif act == "lock":
        set_setting("locked", "0" if get_setting("locked") == "1" else "1")
        await edit(c, *home_view())
    # ---- Telegram channels
    elif act == "ch":
        await edit(c, *ch_view())
    elif act == "chadd":
        admin_pending[admin_id] = ("addch", None)
        await edit(c, "➕ <b>Channel add</b>\n\nAb channel bhejo:\n<code>@channel</code>\n\n"
                      "Private channel ho to ID aur invite link:\n<code>-100123456 https://t.me/+invitelink</code>\n\n"
                      "⚠️ Pehle bot ko us channel mein <b>admin</b> banao.", cancel("adm:ch"))
    elif act == "chedit" and arg.isdigit() and int(arg) < len(JOIN_CHANNELS):
        ch = JOIN_CHANNELS[int(arg)]
        admin_pending[admin_id] = ("editch", int(arg))
        await edit(c, f"✏️ <b>{esc(ch['title'])}</b>\n\nPurana link: {esc(ch['url'])}\n\n"
                      "Ab naya link bhejo (https://t.me/... ya @username):", cancel("adm:ch"))
    elif act == "chdel" and arg.isdigit() and int(arg) < len(JOIN_CHANNELS):
        ch = JOIN_CHANNELS[int(arg)]
        await edit(c, f"🗑 <b>{esc(ch['title'])}</b> ko join-list se hatana hai?",
                   kb([("✅ Haan, hatao", f"adm:chdelok:{arg}"), ("❌ Nahi", "adm:ch")]))
    elif act == "chdelok" and arg.isdigit() and int(arg) < len(JOIN_CHANNELS):
        JOIN_CHANNELS.pop(int(arg))
        save_join()
        _join_ok.clear()
        await c.answer("Hata diya 🗑")
        answered = True
        await edit(c, *ch_view())
    # ---- YouTube
    elif act == "yt":
        await edit(c, *yt_view())
    elif act == "yturl":
        admin_pending[admin_id] = ("yturl", None)
        await edit(c, "✏️ Naya <b>YouTube channel link</b> bhejo:\n<code>https://youtube.com/@yourchannel</code>\n\n"
                      "ℹ️ Link badalne par sab users ko dobara subscribe confirm karna padega.", cancel("adm:yt"))
    elif act == "yttog":
        if not yt_url():
            return await c.answer("Pehle YouTube link set karo.", show_alert=True)
        set_setting("yt_on", "0" if yt_active() else "1")
        await edit(c, *yt_view())
    elif act == "ytdel":
        set_setting("yt_url", "")
        set_setting("yt_on", "0")
        yt_reset()
        await c.answer("YouTube link hata diya 🗑")
        answered = True
        await edit(c, *yt_view())
    # ---- Limits
    elif act == "lim":
        if arg:
            files, run = global_limits()
            if arg == "f+":
                set_setting("max_files", str(min(files + 1, 1000)))
            elif arg == "f-":
                set_setting("max_files", str(max(files - 1, 0)))
            elif arg == "r+":
                set_setting("max_running", str(min(run + 1, 100)))
            elif arg == "r-":
                set_setting("max_running", str(max(run - 1, 0)))
        await edit(c, *lim_view())
    elif act == "ulim":
        admin_pending[admin_id] = ("ulimit", None)
        await edit(c, "👤 <b>Personal limit</b>\n\nFormat bhejo:\n<code>user_id files</code>\n"
                      "<code>user_id files running</code>\n<code>user_id reset</code> (global limit par wapas)\n\n"
                      "Example: <code>123456789 5 2</code>", cancel("adm:lim"))
    if not answered:
        await c.answer()


def _is_pending(m: Message):
    return m.from_user.id in admin_pending and bool(m.text) and not m.text.startswith("/")


@admin_router.message(F.text, _is_pending)
async def on_admin_input(m: Message, bot: Bot):
    action, extra = admin_pending[m.from_user.id]
    text = m.text.strip()
    if action == "addch":
        ok, msg = await add_channel(bot, text.split())
        if not ok:
            return await m.answer(msg + "\n\nDobara bhejo, ya /admin se bahar niklo.")
        admin_pending.pop(m.from_user.id, None)
        await m.answer(msg)
        return await send_view(m, ch_view())
    if action == "editch":
        url = norm_url(text, tg=True)
        if not url or not re.match(r"https?://(t|telegram)\.me/", url, re.I) or extra >= len(JOIN_CHANNELS):
            return await m.answer("❌ Sahi link bhejo (https://t.me/... ya @username), ya /admin se bahar niklo.")
        JOIN_CHANNELS[extra]["url"] = url
        save_join()
        admin_pending.pop(m.from_user.id, None)
        await m.answer("✅ Link badal diya.")
        return await send_view(m, ch_view())
    if action == "yturl":
        url = norm_url(text)
        if not url or not re.search(r"(youtube\.com|youtu\.be)", url, re.I):
            return await m.answer("❌ Sahi YouTube link bhejo (https://youtube.com/@...), ya /admin se bahar niklo.")
        set_setting("yt_url", url)
        set_setting("yt_on", "1")
        yt_reset()
        admin_pending.pop(m.from_user.id, None)
        await m.answer("✅ YouTube link set ho gaya aur ON hai.")
        return await send_view(m, yt_view())
    if action == "ulimit":
        p = text.split()
        if not p or not p[0].isdigit():
            return await m.answer("❌ Format: <code>user_id files [running]</code> ya <code>user_id reset</code>")
        uid = int(p[0])
        if len(p) == 2 and p[1].lower() == "reset":
            del_setting(f"ulimit:{uid}")
            msg = f"✅ {uid} ka personal limit hata diya (global limit lagega)."
        else:
            files = _bounded(p[1], 0, 1000) if len(p) > 1 else None
            run = _bounded(p[2], 0, 100) if len(p) > 2 else None
            if files is None or (len(p) > 2 and run is None):
                return await m.answer("❌ Files 0-1000 aur running 0-100 ke beech number do.")
            set_user_limit(uid, files, run)
            f2, r2 = user_limits(uid)
            msg = f"✅ {uid}: max files <b>{f2}</b>, running <b>{r2}</b>"
        admin_pending.pop(m.from_user.id, None)
        await m.answer(msg)
        return await send_view(m, lim_view())


async def send_view(m, view):
    await m.answer(view[0], reply_markup=view[1])


# ---- Commands (panel ke saath-saath chalte rehte hain)
@admin_router.message(Command("channels"))
async def cmd_channels(m: Message):
    text, markup = ch_view()
    await m.answer(text, reply_markup=markup)


@admin_router.message(Command("addchannel"))
async def cmd_addchannel(m: Message, command: CommandObject, bot: Bot):
    ok, msg = await add_channel(bot, (command.args or "").split())
    await m.answer(msg)


@admin_router.message(Command("delchannel"))
async def cmd_delchannel(m: Message, command: CommandObject):
    i = _uid(command)
    if i is None or not 1 <= i <= len(JOIN_CHANNELS):
        return await m.answer("Use: /delchannel &lt;number&gt;  (number /channels mein dikhta hai)")
    ch = JOIN_CHANNELS.pop(i - 1)
    save_join()
    _join_ok.clear()
    await m.answer(f"🗑 <b>{esc(ch['title'])}</b> join-gate se remove ho gaya.")


@admin_router.message(Command("setyoutube"))
async def cmd_setyoutube(m: Message, command: CommandObject):
    arg = (command.args or "").strip()
    if arg.lower() in ("off", "remove", "delete"):
        set_setting("yt_url", "")
        set_setting("yt_on", "0")
        yt_reset()
        return await m.answer("🗑 YouTube link hata diya.")
    url = norm_url(arg)
    if not url or not re.search(r"(youtube\.com|youtu\.be)", url, re.I):
        return await m.answer("Use: /setyoutube https://youtube.com/@channel  (hatane ke liye: /setyoutube off)")
    set_setting("yt_url", url)
    set_setting("yt_on", "1")
    yt_reset()
    await m.answer("✅ YouTube link set ho gaya aur ON hai.")


@admin_router.message(Command("setfiles"))
async def cmd_setfiles(m: Message, command: CommandObject):
    n = _bounded((command.args or "").strip(), 0, 1000)
    if n is None:
        return await m.answer("Use: /setfiles &lt;0-1000&gt;")
    set_setting("max_files", str(n))
    await m.answer(f"✅ Har user ke liye max files: <b>{n}</b>")


@admin_router.message(Command("setrun"))
async def cmd_setrun(m: Message, command: CommandObject):
    n = _bounded((command.args or "").strip(), 0, 100)
    if n is None:
        return await m.answer("Use: /setrun &lt;0-100&gt;")
    set_setting("max_running", str(n))
    await m.answer(f"✅ Har user ke liye ek saath running scripts: <b>{n}</b>")


@admin_router.message(Command("userlimit"))
async def cmd_userlimit(m: Message, command: CommandObject):
    p = (command.args or "").split()
    if not p or not p[0].isdigit():
        return await m.answer("Use: /userlimit &lt;user_id&gt; &lt;files&gt; [running]  ya  /userlimit &lt;user_id&gt; reset")
    uid = int(p[0])
    if len(p) == 2 and p[1].lower() == "reset":
        del_setting(f"ulimit:{uid}")
        return await m.answer(f"✅ {uid} ka personal limit hata diya.")
    files = _bounded(p[1], 0, 1000) if len(p) > 1 else None
    run = _bounded(p[2], 0, 100) if len(p) > 2 else None
    if files is None or (len(p) > 2 and run is None):
        return await m.answer("❌ Files 0-1000 aur running 0-100 ke beech number do.")
    set_user_limit(uid, files, run)
    f2, r2 = user_limits(uid)
    await m.answer(f"✅ {uid}: max files <b>{f2}</b>, running <b>{r2}</b>")


# =============================================================================
# 7c. BAN / LOCK + JOIN + YOUTUBE CHECK (har update par)
# =============================================================================
class Gate(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user and not user.is_bot:
            touch_user(user.id, user.full_name)
            if not is_admin(user.id):
                if is_banned(user.id):
                    return await self._say(event, "🚫 Aapko is bot se ban kar diya gaya hai.")
                if get_setting("locked") == "1":
                    return await self._say(event, "🔒 Bot abhi temporarily locked hai. Baad mein try karo.")
                is_verify = isinstance(event, CallbackQuery) and event.data == "verify"
                if not is_verify:
                    missing = []
                    if JOIN_CHANNELS and time.time() - _join_ok.get(user.id, 0) > JOIN_RECHECK_SEC:
                        missing = await join_missing(data["bot"], user.id)
                        if not missing:
                            _join_ok[user.id] = time.time()
                    need_yt = yt_active() and user.id not in _yt_ok
                    if missing or need_yt:
                        return await self._gate(event, missing, need_yt)
        return await handler(event, data)

    @staticmethod
    async def _gate(event, missing, need_yt):
        text, markup = join_text(missing, need_yt), join_kb()
        if isinstance(event, CallbackQuery):
            await event.answer("Pehle channel join karo 🔐", show_alert=True)
            try:
                await event.message.edit_text(text, reply_markup=markup)
            except TelegramBadRequest:
                pass
        else:
            await event.answer(text, reply_markup=markup)

    @staticmethod
    async def _say(event, text):
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        else:
            await event.answer(text)


# =============================================================================
# 8. WEB SERVER (Render health check) + MAIN
# =============================================================================
async def start_web():
    app = web.Application()

    async def health(_):
        return web.Response(text="ok")

    async def home(_):
        up = str(datetime.now() - STARTED).split(".")[0]
        return web.Response(text=f"<h2>🤖 Hosting Bot is running</h2><p>Uptime: {up}<br>Users: {count_users()} · "
                                 f"Running: {len(all_running())}</p>", content_type="text/html")

    app.router.add_get("/", home)
    app.router.add_get("/health", health)
    r = web.AppRunner(app)
    await r.setup()
    await web.TCPSite(r, "0.0.0.0", PORT).start()
    log.info("Web server port %s par chal raha hai", PORT)


async def keep_alive():
    """Render free plan ko sone se bachane ke liye khud ko ping karta hai."""
    if not RENDER_URL:
        return
    await asyncio.sleep(60)
    while True:
        try:
            async with aiohttp.ClientSession() as s:
                await s.get(RENDER_URL + "/health", timeout=aiohttp.ClientTimeout(total=20))
        except Exception as e:  # noqa: BLE001
            log.warning("keep-alive fail: %s", e)
        await asyncio.sleep(600)


async def main():
    global notify
    init_dirs()
    load_gate()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.outer_middleware(Gate())
    dp.callback_query.outer_middleware(Gate())
    dp.include_router(admin_router)   # admin pehle
    dp.include_router(user_router)

    async def _notify(uid, text):
        try:
            await bot.send_message(uid, text)
        except Exception:  # noqa: BLE001
            pass
    notify = _notify

    me = await bot.get_me()
    log.info("Bot @%s start ho raha hai (sandbox user: %s)", me.username, "on" if SANDBOX else "off")
    await bot.delete_webhook(drop_pending_updates=True)
    tasks = [asyncio.create_task(t) for t in (start_web(), keep_alive(), restore(), watchdog())]
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for t in tasks:
            t.cancel()
        stop_all()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
