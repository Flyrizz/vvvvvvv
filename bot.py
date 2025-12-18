# -*- coding: utf-8 -*-
import logging
import re
import imaplib
import email
from email.header import decode_header
import asyncio
import socket
import sqlite3
from pathlib import Path
from typing import Optional, Tuple, Dict, List

import pyotp
from aiogram import Bot, Dispatcher, Router, F
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.enums import ParseMode
from aiogram.filters import Command
from aiogram.fsm.state import StatesGroup, State
from aiohttp import web
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.client.default import DefaultBotProperties

logging.basicConfig(level=logging.DEBUG)

# =============================
# In-memory stores
# =============================
account_history: Dict[int, List[dict]] = {}
email_credentials: Dict[int, Dict[str, dict]] = {}
panels: Dict[int, Tuple[int, int]] = {}  # user_id -> (chat_id, message_id)
# =============================
# SQLite persistence (accounts + IMAP creds)
# =============================
DB_PATH = Path(os.getenv("DB_PATH", str(Path(__file__).with_name("bot.db"))))
_loaded_users: set[int] = set()

def _db_connect() -> sqlite3.Connection:
    # check_same_thread=False: we may touch DB from different threads via asyncio.to_thread
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def db_init() -> None:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                tiktok_password TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                country TEXT NOT NULL DEFAULT '',
                auth TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS email_creds (
                user_id INTEGER NOT NULL,
                email TEXT NOT NULL,
                password TEXT NOT NULL DEFAULT '',
                imap_host TEXT NOT NULL DEFAULT '',
                imap_port INTEGER NOT NULL DEFAULT 993,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, email)
            )
        """)
        conn.commit()
    finally:
        conn.close()

def load_user(uid: int) -> None:
    if uid in _loaded_users:
        return
    conn = _db_connect()
    try:
        # accounts
        cur = conn.cursor()
        cur.execute("SELECT * FROM accounts WHERE user_id=? ORDER BY id ASC", (uid,))
        rows = cur.fetchall()
        account_history[uid] = []
        for r in rows:
            account_history[uid].append({
                "_id": int(r["id"]),
                "email": r["email"],
                "tiktok_password": r["tiktok_password"],
                "username": r["username"],
                "country": r["country"],
                "auth": r["auth"],
            })

        # creds
        cur.execute("SELECT * FROM email_creds WHERE user_id=? ORDER BY email ASC", (uid,))
        crows = cur.fetchall()
        email_credentials[uid] = {}
        for r in crows:
            email_credentials[uid][r["email"]] = {
                "password": r["password"],
                "imap_host": r["imap_host"],
                "imap_port": int(r["imap_port"]),
            }
        _loaded_users.add(uid)
    finally:
        conn.close()

def db_insert_account(uid: int, entry: dict) -> int:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO accounts (user_id,email,tiktok_password,username,country,auth) VALUES (?,?,?,?,?,?)",
            (uid, entry.get("email",""), entry.get("tiktok_password",""), entry.get("username",""),
             entry.get("country",""), entry.get("auth",""))
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()

def db_delete_all_accounts(uid: int) -> None:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM accounts WHERE user_id=?", (uid,))
        conn.commit()
    finally:
        conn.close()

def db_delete_account_by_id(uid: int, account_id: int) -> None:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM accounts WHERE user_id=? AND id=?", (uid, account_id))
        conn.commit()
    finally:
        conn.close()

def db_upsert_email_cred(uid: int, email_addr: str, password: str, imap_host: str, imap_port: int) -> None:
    conn = _db_connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO email_creds (user_id,email,password,imap_host,imap_port)
            VALUES (?,?,?,?,?)
            ON CONFLICT(user_id,email) DO UPDATE SET
                password=excluded.password,
                imap_host=excluded.imap_host,
                imap_port=excluded.imap_port
            """,
            (uid, email_addr, password, imap_host, int(imap_port))
        )
        conn.commit()
    finally:
        conn.close()

# Initialize DB early (import-time)
db_init()


# =============================
# IMAP domain map (расширенный)
# =============================
IMAP_DOMAIN_MAP: dict[str, list[tuple[str, int]]] = {
    # ======== Основные FirstMail-подобные сервисы ========
    "firstmail.ltd": [("imap.firstmail.ltd", 993)],
    "consfml.com": [("imap.firstmail.ltd", 993), ("imap.consfml.com", 993), ("mail.consfml.com", 993)],
    "ferstmail.com": [("imap.firstmail.ltd", 993), ("imap.ferstmail.com", 993)],
    "tubermail.com": [("imap.firstmail.ltd", 993), ("imap.tubermail.com", 993)],
    "ronaldofmail.com": [("imap.firstmail.ltd", 993), ("imap.ronaldofmail.com", 993)],
    "wildbmail.com": [("imap.firstmail.ltd", 993), ("imap.wildbmail.com", 993)],
    "eblanomail.com": [("imap.firstmail.ltd", 993), ("imap.eblanomail.com", 993)],
    "bananomail.com": [("imap.firstmail.ltd", 993), ("imap.bananomail.com", 993)],
    "bubumail.com": [("imap.firstmail.ltd", 993), ("imap.bubumail.com", 993)],
    "satoshimail.com": [("imap.firstmail.ltd", 993), ("imap.satoshimail.com", 993)],
    "pokemail.com": [("imap.firstmail.ltd", 993), ("imap.pokemail.com", 993)],
    "toromail.com": [("imap.firstmail.ltd", 993), ("imap.toromail.com", 993)],
    "trivamail.com": [("imap.firstmail.ltd", 993), ("imap.trivamail.com", 993)],

    # ======== Классические провайдеры ========
    "gmail.com": [("imap.gmail.com", 993)],
    "yahoo.com": [("imap.mail.yahoo.com", 993)],
    "outlook.com": [("imap-mail.outlook.com", 993)],
    "hotmail.com": [("imap-mail.outlook.com", 993)],
    "live.com": [("imap-mail.outlook.com", 993)],
}

class SelectAccounts(StatesGroup):
    waiting_for_accounts = State()

class EnterEmailCreds(StatesGroup):
    waiting_for_creds = State()

# ВНИМАНИЕ: сюда вставь свой токен перед запуском (не публикуй его в открытых чатах)
BOT_TOKEN = "8474988195:AAFUR3JNUgqYj5qOphEpf8fsyrJ56q6dMb4"
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
router = Router()

SEPARATOR_LINE = "------------------------------"

# =============================
# UI helpers
# =============================
def kb_home() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[+] Add accounts", callback_data="nav:add")],
        [InlineKeyboardButton(text="[List] All accounts", callback_data="nav:accounts:0")],
        [InlineKeyboardButton(text="[Me] Profile", callback_data="nav:profile")],
        [InlineKeyboardButton(text="[Mail] IMAP", callback_data="nav:email")]
    ])

def kb_profile() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[Delete] Remove all accounts", callback_data="wipe:confirm")],
        [InlineKeyboardButton(text="[Back]", callback_data="nav:home")]
    ])

def kb_add_done() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[Done]", callback_data="nav:home")]
    ])

def kb_email() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[Login] Enter creds", callback_data="nav:emailcreds")],
        [InlineKeyboardButton(text="[Rules] Domain rules", callback_data="nav:imapmaps")],
        [InlineKeyboardButton(text="[Back]", callback_data="nav:home")]
    ])

def kb_accounts(user_id: int, page: int, per_page: int = 10) -> InlineKeyboardMarkup:
    total = len(account_history.get(user_id, []))
    start = page * per_page
    end = min(start + per_page, total)
    rows = []
    for i in range(start, end):
        rows.append([InlineKeyboardButton(text=f"[{i+1}] Account", callback_data=f"nav:acc:{i}:{page}")])
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="[Prev]", callback_data=f"nav:accounts:{page-1}"))
    if end < total:
        nav_row.append(InlineKeyboardButton(text="[Next]", callback_data=f"nav:accounts:{page+1}"))
    rows.append(nav_row or [InlineKeyboardButton(text="--", callback_data="noop")])
    rows.append([InlineKeyboardButton(text="[Back to menu]", callback_data="nav:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def kb_acc(index: int, back_page: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[TOTP]", callback_data=f"totp:{index}:{back_page}"),
         InlineKeyboardButton(text="[Mail code]", callback_data=f"mailcode:{index}:{back_page}")],
        [InlineKeyboardButton(text="[Delete]", callback_data=f"delete:{index}:{back_page}")],
        [InlineKeyboardButton(text="[Back to list]", callback_data=f"nav:accounts:{back_page}")]
    ])

def kb_code(index: int, back_page: int, code_val: Optional[str]) -> InlineKeyboardMarkup:
    first_row = [
        InlineKeyboardButton(text="[Refresh]", callback_data=f"refreshcode:{index}:{back_page}"),
        InlineKeyboardButton(text="[Auto 60s]", callback_data=f"waitcode:{index}:{back_page}")
    ]
    second = [InlineKeyboardButton(text="[Back]", callback_data=f"nav:acc:{index}:{back_page}")]
    if code_val:
        first_row.insert(0, InlineKeyboardButton(text="[Copy]", callback_data=f"copy:code:{code_val}"))
    return InlineKeyboardMarkup(inline_keyboard=[first_row, second])

# =============================
# Panel helpers
# =============================
async def ensure_panel(message: Message) -> Tuple[int, int]:
    user_id = message.from_user.id
    chat_id = message.chat.id
    if user_id in panels:
        p_chat, p_msg = panels[user_id]
        try:
            await bot.edit_message_text(chat_id=p_chat, message_id=p_msg, text="")
            return p_chat, p_msg
        except Exception:
            pass
    sent = await message.answer("Loading panel...", reply_markup=kb_home())
    panels[user_id] = (sent.chat.id, sent.message_id)
    return sent.chat.id, sent.message_id

async def panel_edit(user_id: int, text: str, kb: Optional[InlineKeyboardMarkup] = None):
    if user_id not in panels:
        return
    chat_id, msg_id = panels[user_id]
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=msg_id, text=text, reply_markup=kb, parse_mode="Markdown")
    except Exception as e:
        logging.debug("panel_edit: %s", e)

# =============================
# IMAP helpers
# =============================
def _decode_hdr(value):
    if not value:
        return ""
    parts = decode_header(value)
    out = []
    for part, enc in parts:
        if isinstance(part, bytes):
            try:
                out.append(part.decode(enc or "utf-8", errors="ignore"))
            except Exception:
                out.append(part.decode("utf-8", errors="ignore"))
        else:
            out.append(part)
    return "".join(out)

def _strip_html(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", html)

def _extract_code_from_text(text: str) -> Optional[str]:
    patterns = [
        r"(?i)(?:code|verify|verification|security|код|подтверждения|подтвердить)\D*?(\d{6})",
        r"(?i)\b(\d{6})\b"
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1)
    return None

def _search_candidates(msg: email.message.Message) -> list[str]:
    cand = []
    subj = _decode_hdr(msg.get("Subject"))
    if subj:
        cand.append(subj)
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                try:
                    payload = part.get_payload(decode=True) or b""
                    text = payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
                    if ctype == "text/html":
                        text = _strip_html(text)
                    cand.append(text)
                except Exception:
                    continue
    else:
        ctype = msg.get_content_type()
        if ctype in ("text/plain", "text/html"):
            payload = msg.get_payload(decode=True) or b""
            text = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
            if ctype == "text/html":
                text = _strip_html(text)
            cand.append(text)
    return cand

def _looks_like_tiktok(msg: email.message.Message) -> bool:
    frm = _decode_hdr(msg.get("From")).lower()
    subj = _decode_hdr(msg.get("Subject")).lower()
    hints = ["tiktok", "security", "verification", "verify", "код", "подтвержд"]
    from_hints = ["tiktok", "tiktok.com", "no-reply", "security"]
    return any(h in frm for h in from_hints) or any(h in subj for h in hints)

def is_country_code(s: str) -> bool:
    return isinstance(s, str) and len(s) == 2 and s.isupper()

def guess_imap_host(email_addr: str) -> Tuple[str, int]:
    domain = email_addr.split("@")[-1].lower()
    if domain in IMAP_DOMAIN_MAP and IMAP_DOMAIN_MAP[domain]:
        return IMAP_DOMAIN_MAP[domain][0][0], IMAP_DOMAIN_MAP[domain][0][1]
    return f"imap.{domain}", 993

def _candidate_imap_hosts(email_addr: str, imap_host: str, imap_port: int):
    domain = email_addr.split("@")[-1].lower() if "@" in email_addr else ""
    base_hosts: list[str] = []
    if imap_host:
        base_hosts.append(imap_host)
    if domain and domain in IMAP_DOMAIN_MAP:
        for h, _p in IMAP_DOMAIN_MAP[domain]:
            if h not in base_hosts:
                base_hosts.append(h)
    if domain:
        for guess in (f"imap.{domain}", f"mail.{domain}"):
            if guess not in base_hosts:
                base_hosts.append(guess)
    seen, ordered = set(), []
    for h in base_hosts:
        if h and h not in seen:
            ordered.append(h); seen.add(h)
    candidates: list[tuple[str, int, str]] = []
    for h in ordered:
        port_for_h = imap_port or 993
        if domain in IMAP_DOMAIN_MAP:
            for hh, pp in IMAP_DOMAIN_MAP[domain]:
                if hh == h:
                    port_for_h = pp; break
        candidates.append((h, port_for_h, "ssl"))
        candidates.append((h, 143, "starttls"))
    return candidates

def _fetch_latest_tiktok_code_sync(email_addr: str, password: str, imap_host: str, imap_port: int = 993, limit_check: int = 50) -> Optional[str]:
    last_err = None
    for host, port, mode in _candidate_imap_hosts(email_addr, imap_host, imap_port):
        imap = None
        try:
            if mode == "ssl":
                imap = imaplib.IMAP4_SSL(host, port)
            elif mode == "starttls":
                imap = imaplib.IMAP4(host, port)
                try:
                    imap.starttls()
                except Exception:
                    raise
            else:
                imap = imaplib.IMAP4(host, port)
            imap.login(email_addr, password)
            typ, _ = imap.select("INBOX")
            if typ != "OK":
                raise Exception("Не удалось выбрать INBOX")
            status, data = imap.search(None, "ALL")
            if status != "OK":
                raise Exception("Ошибка поиска писем")
            ids = data[0].split()
            if not ids:
                return None
            ids = ids[-limit_check:]
            ids.reverse()
            for msg_id in ids:
                status, msg_data = imap.fetch(msg_id, "(RFC822)")
                if status != "OK" or not msg_data:
                    continue
                raw = None
                for part in msg_data:
                    if isinstance(part, tuple) and part[1]:
                        raw = part[1]; break
                if not raw:
                    continue
                msg = email.message_from_bytes(raw)
                if not _looks_like_tiktok(msg):
                    continue
                for text in _search_candidates(msg):
                    code = _extract_code_from_text(text)
                    if code:
                        try:
                            imap.close(); imap.logout()
                        except Exception:
                            pass
                        return code
        except (socket.gaierror, imaplib.IMAP4.error, TimeoutError, ConnectionError, OSError) as e:
            last_err = f"{host}:{port}/{mode} -> {e}"; continue
        except Exception as e:
            last_err = f"{host}:{port}/{mode} -> {e}"; continue
        finally:
            try:
                if imap is not None:
                    imap.close(); imap.logout()
            except Exception:
                pass
    if last_err:
        raise Exception(f"IMAP недоступен. Последняя ошибка: {last_err}")
    return None

async def fetch_latest_tiktok_code(email_addr: str, password: str, imap_host: str, imap_port: int = 993) -> Optional[str]:
    return await asyncio.to_thread(_fetch_latest_tiktok_code_sync, email_addr, password, imap_host, imap_port)

async def retry_fetch_code(email_addr: str, password: str, host: str, port: int, seconds: int = 60, interval: int = 5) -> Optional[str]:
    import time
    start = time.time()
    while time.time() - start < seconds:
        try:
            code = await fetch_latest_tiktok_code(email_addr=email_addr, password=password, imap_host=host, imap_port=port)
            if code:
                return code
        except Exception:
            pass
        await asyncio.sleep(interval)
    return None

# =============================
# Render helpers
# =============================
def text_home() -> str:
    return (
        f"*Welcome!*\n{SEPARATOR_LINE}\n\n"
        f"Single-message panel. No spam.\n\n"
        f"Choose an action below."
    )

def text_profile(user_id: int) -> str:
    cnt = len(account_history.get(user_id, []))
    emails_cnt = len(email_credentials.get(user_id, {}))
    return (
        f"*Profile*\n{SEPARATOR_LINE}\n\n"
        f"Accounts saved: *{cnt}*\n"
        f"IMAP entries: *{emails_cnt}*\n\n"
        f"Actions:\n- Remove all accounts"
    )

def text_add() -> str:
    return (
        f"*Add accounts*\n{SEPARATOR_LINE}\n\n"
        f"Send lines, one per line:\n"
        f"`email|passmail|username|tiktok_password|country`\n\n"
        f"IMAP guessed automatically; you can override via creds."
    )

def text_accounts(user_id: int, page: int) -> str:
    accs = account_history.get(user_id, [])
    total = len(accs)
    if total == 0:
        return "No accounts yet. Use 'Add accounts'."
    start = page * 10
    end = min(start + 10, total)
    lines = [f"*Accounts* {start+1}-{end} of {total}", SEPARATOR_LINE, ""]
    for i in range(start, end):
        acc = accs[i]
        lines.append(f"{i+1}. `{acc['email']}` — @{acc['username']} [{acc['country']}]")
    return "\n".join(lines)

def text_acc(user_id: int, index: int) -> str:
    accs = account_history.get(user_id, [])
    if index >= len(accs):
        return "Account not found."
    acc = accs[index]
    return (
        f"*Account {index+1}*\n{SEPARATOR_LINE}\n"
        f"Email: `{acc['email']}`\n"
        f"Username: `{acc['username']}`\n"
        f"Country: `{acc['country']}`\n"
        f"TikTok Password: `{acc['tiktok_password']}`\n"
        f"Authenticator: `{acc.get('auth','')}`\n\n"
        f"Choose an action:"
    )

def text_email(user_id: int) -> str:
    creds = email_credentials.get(user_id, {})
    if not creds:
        lst = "_No IMAP creds. Use /emailcreds or load accounts with passmail._"
    else:
        lst = "\n".join(f"• `{e}` — {c['imap_host']}:{c['imap_port']}" for e, c in creds.items())
    return (
        f"*Mail (IMAP)*\n{SEPARATOR_LINE}\n\n"
        f"{lst}\n\n"
        f"- /emailcreds — add creds\n"
        f"- /imapmaps — domain rules\n"
        f"- /imapmap — add rule"
    )

def text_code(email_addr: str, code_val: Optional[str]) -> str:
    base = [f"*Mail code*", SEPARATOR_LINE, f"Email: `{email_addr}`"]
    if code_val:
        base.append(f"Code: `{code_val}`")
        base.append("_Kept here. You can copy it._")
    else:
        base.append("_Not found in recent letters._")
    return "\n".join(base)

# =============================
# Handlers
# =============================
@router.message(Command("start"))
async def h_start(message: Message):
    chat_id, msg_id = await ensure_panel(message)
    panels[message.from_user.id] = (chat_id, msg_id)
    await panel_edit(message.from_user.id, text_home(), kb_home())

@router.message(Command("menu"))
async def h_menu(message: Message):
    chat_id, msg_id = await ensure_panel(message)
    panels[message.from_user.id] = (chat_id, msg_id)
    await panel_edit(message.from_user.id, text_home(), kb_home())

@router.message(Command("ping"))
async def h_ping(message: Message):
    await message.answer("pong OK")

@router.callback_query(F.data == "nav:home")
async def nav_home(cb: CallbackQuery):
    uid = cb.from_user.id
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_home(), kb_home())
    await cb.answer()

@router.callback_query(F.data == "nav:profile")
async def nav_profile(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_profile(uid), kb_profile())
    await cb.answer()

@router.callback_query(F.data == "nav:add")
async def nav_add(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_add(), kb_add_done())
    await state.set_state(SelectAccounts.waiting_for_accounts)
    await cb.answer("Waiting for account lines...")

@router.callback_query(F.data.startswith("nav:accounts:"))
async def nav_accounts(cb: CallbackQuery):
    uid = cb.from_user.id
    page = int(cb.data.split(":")[2])
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_accounts(uid, page), kb_accounts(uid, page))
    await cb.answer()

@router.callback_query(F.data.startswith("nav:acc:"))
async def nav_acc(cb: CallbackQuery):
    uid = cb.from_user.id
    _, _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_acc(uid, index), kb_acc(index, back_page))
    await cb.answer()

@router.message(SelectAccounts.waiting_for_accounts)
async def h_add_accounts(message: Message, state: FSMContext):

    uid = message.from_user.id
    text = (message.text or "").strip()
    lines = [line.strip() for line in text.splitlines() if "|" in line]
    valid = []

    for line in lines:
        parts = [p.strip() for p in line.split("|")]

        # Normalize: remove empty trailing fields
        while parts and parts[-1] == "":
            parts.pop()

        email_addr = ""
        passmail = ""
        username = ""
        tt_pass = ""
        country = ""
        auth = ""

        # Heuristics for several common formats:
        # 6 fields: email|passmail|username|tiktok_password|country|auth
        if len(parts) == 6 and is_country_code(parts[4]):
            email_addr, passmail, username, tt_pass, country, auth = parts
        # 5 fields: could be email|passmail|username|tiktok_password|country
        elif len(parts) == 5 and is_country_code(parts[4]):
            email_addr, passmail, username, tt_pass, country = parts
            auth = ""
        # 5 fields alternative: email|tiktok_password|username|country|auth
        elif len(parts) == 5 and is_country_code(parts[3]):
            # treat as email|tt_pass|username|country|auth
            email_addr, tt_pass, username, country, auth = parts
            passmail = ""
        # 4 fields: email|tiktok_password|username|country
        elif len(parts) == 4 and is_country_code(parts[3]):
            email_addr, tt_pass, username, country = parts
            passmail = ""
            auth = ""
        else:
            # Fallback: try to map by position with best-effort
            if parts and "@" in parts[0]:
                email_addr = parts[0]
            if len(parts) >= 2:
                passmail = parts[1]
            if len(parts) >= 3:
                username = parts[2]
            if len(parts) >= 4:
                tt_pass = parts[3]
            if len(parts) >= 5:
                # try to find a 2-letter country inside remaining parts
                for p in parts[4:]:
                    if is_country_code(p):
                        country = p
                        break
                # if none, take first leftover as auth
                if not country:
                    auth = parts[4]
            if len(parts) >= 6:
                auth = parts[5]

        # Basic sanity: require email + username at least
        if not email_addr or "@" not in email_addr or not username:
            # skip invalid line
            continue

        entry = {
            "email": email_addr,
            "tiktok_password": tt_pass or "",
            "username": username,
            "country": country or "",
            "auth": auth or ""
        }
        valid.append(entry)

        # If we have an explicit mail password (passmail) — store IMAP creds
        try:
            # email_credentials: dict[uid -> dict[email -> {password, imap_host, imap_port}]]
            if passmail:
                host, port = guess_imap_host(email_addr)
                email_credentials.setdefault(uid, {})[email_addr] = {
                    "password": passmail,
                    "imap_host": host,
                    "imap_port": port
                }
                try:
                    db_upsert_email_cred(uid, email_addr, passmail, host, port)
                except Exception:
                    pass
        except NameError:
            # if email_credentials is not defined in this module, ignore storing passmail
            pass

    
    # Persist accounts (SQLite + in-memory)
    load_user(uid)
    for entry in valid:
        try:
            acc_id = db_insert_account(uid, entry)
            entry["_id"] = acc_id
        except Exception:
            # If DB insert fails, still keep in-memory
            entry.setdefault("_id", 0)
    account_history.setdefault(uid, []).extend(valid)

    # Delete user message for clean chat (ignore errors)
    try:
        await bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
    except Exception:
        pass

    # Ensure panel exists
    try:
        panel_exists = uid in panels
    except NameError:
        globals().setdefault("panels", {})
        panel_exists = False

    if not panel_exists:
        sent = await message.answer("Preparing panel...")
        panels[uid] = (sent.chat.id, sent.message_id)

    # Compose header
    header = ("OK: accounts added: %d\n\n" % len(valid)) if valid else "WARN: could not parse any accounts.\n\n"

    # Render panel; use page = 0 by default
    page = 0
    try:
        await panel_edit(uid, header + text_accounts(uid, page), kb_accounts(uid, page))
    except NameError:
        # If panel functions aren't available for any reason, just send a simple message
        await message.answer(header)

    await state.clear()

@router.callback_query(F.data == "nav:email")
async def nav_email(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    panels[uid] = (cb.message.chat.id, cb.message.message_id)
    await panel_edit(uid, text_email(uid), kb_email())
    await cb.answer()

@router.callback_query(F.data == "wipe:confirm")
async def wipe_confirm(cb: CallbackQuery):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="[Yes, delete all]", callback_data="wipe:yes")],
        [InlineKeyboardButton(text="[Cancel]", callback_data="nav:profile")]
    ])
    await panel_edit(cb.from_user.id, "Are you sure? This cannot be undone.", kb)
    await cb.answer()

@router.callback_query(F.data == "wipe:yes")
async def wipe_yes(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    db_delete_all_accounts(uid)
    account_history[uid] = []
    await panel_edit(uid, "All accounts removed.", kb_home())
    await cb.answer("Done")

@router.callback_query(F.data.startswith("totp:"))
async def h_totp(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    accs = account_history.get(uid, [])
    if index >= len(accs):
        await cb.answer("Account not found.", show_alert=True); return
    acc = accs[index]
    try:
        if not acc.get("auth"):
            await cb.answer("No Authenticator secret.", show_alert=True); return
        code = pyotp.TOTP(acc["auth"]).now()
        txt = text_acc(uid, index) + "\n\nTOTP: `%s`" % code
        await panel_edit(uid, txt, kb_acc(index, back_page))
        await cb.answer("Code updated")
    except Exception as e:
        await cb.answer("Error: %s" % e, show_alert=True)

@router.callback_query(F.data.startswith("mailcode:"))
async def h_mailcode(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    accs = account_history.get(uid, [])
    if index >= len(accs):
        await cb.answer("Account not found.", show_alert=True); return
    acc = accs[index]
    email_addr = acc["email"]
    creds = email_credentials.get(uid, {}).get(email_addr)
    if not creds:
        host, port = guess_imap_host(email_addr)
        creds = {"password": "", "imap_host": host, "imap_port": port}
    await cb.answer("Searching...")
    try:
        code_val = await fetch_latest_tiktok_code(email_addr=email_addr, password=creds["password"], imap_host=creds["imap_host"], imap_port=creds["imap_port"])
        await panel_edit(uid, text_code(email_addr, code_val), kb_code(index, back_page, code_val))
    except Exception as e:
        await panel_edit(uid, "IMAP error:\n`%s`\n\n" % e + text_acc(uid, index), kb_acc(index, back_page))

@router.callback_query(F.data.startswith("refreshcode:"))
async def h_refresh(cb: CallbackQuery):
    uid = cb.from_user.id
    _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    accs = account_history.get(uid, [])
    if index >= len(accs):
        await cb.answer("Account not found.", show_alert=True); return
    acc = accs[index]
    email_addr = acc["email"]
    creds = email_credentials.get(uid, {}).get(email_addr)
    if not creds:
        host, port = guess_imap_host(email_addr)
        creds = {"password": "", "imap_host": host, "imap_port": port}
    await cb.answer("Refreshing...")
    code_val = await fetch_latest_tiktok_code(email_addr=email_addr, password=creds["password"], imap_host=creds["imap_host"], imap_port=creds["imap_port"])
    await panel_edit(uid, text_code(email_addr, code_val), kb_code(index, back_page, code_val))

@router.callback_query(F.data.startswith("waitcode:"))
async def h_wait(cb: CallbackQuery):
    uid = cb.from_user.id
    _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    accs = account_history.get(uid, [])
    if index >= len(accs):
        await cb.answer("Account not found.", show_alert=True); return
    acc = accs[index]
    email_addr = acc["email"]
    creds = email_credentials.get(uid, {}).get(email_addr)
    if not creds:
        host, port = guess_imap_host(email_addr)
        creds = {"password": "", "imap_host": host, "imap_port": port}
    await cb.answer("Auto for 60s...")
    code_val = await retry_fetch_code(email_addr=email_addr, password=creds["password"], host=creds["imap_host"], port=creds["imap_port"], seconds=60, interval=5)
    await panel_edit(uid, text_code(email_addr, code_val), kb_code(index, back_page, code_val))

@router.callback_query(F.data.startswith("copy:code:"))
async def h_copy(cb: CallbackQuery):
    code_val = cb.data.split(":")[2]
    await cb.answer("Code: %s" % code_val, show_alert=True)

@router.callback_query(F.data.startswith("delete:"))
async def h_delete(cb: CallbackQuery):
    uid = cb.from_user.id
    load_user(uid)
    _, idx, back_page = cb.data.split(":")
    index = int(idx); back_page = int(back_page)
    if uid not in account_history or index >= len(account_history[uid]):
        await cb.answer("Cannot delete.", show_alert=True); return
    acc_id = int(account_history[uid][index].get('_id', 0) or 0)
    if acc_id:
        try:
            db_delete_account_by_id(uid, acc_id)
        except Exception:
            pass
    del account_history[uid][index]
    await panel_edit(uid, text_accounts(uid, back_page), kb_accounts(uid, back_page))
    await cb.answer("Deleted")

# =============================
# Entry point
# =============================
async def _run_polling():
    dp.include_router(router)
    me = await bot.get_me()
    logging.info("Bot started (polling) as @%s (id=%s)", me.username, me.id)
    allowed = dp.resolve_used_update_types()
    await dp.start_polling(bot, allowed_updates=allowed, drop_pending_updates=True)

def _guess_webhook_base_url() -> str | None:
    # Railway provides RAILWAY_PUBLIC_DOMAIN like: example.up.railway.app
    domain = os.getenv("WEBHOOK_DOMAIN") or os.getenv("RAILWAY_PUBLIC_DOMAIN")
    if not domain:
        return None
    if domain.startswith("http://") or domain.startswith("https://"):
        return domain.rstrip("/")
    return f"https://{domain}"

async def _run_webhook():
    dp.include_router(router)

    webhook_path = os.getenv("WEBHOOK_PATH", "/webhook")
    if not webhook_path.startswith("/"):
        webhook_path = "/" + webhook_path

    base_url = _guess_webhook_base_url()
    if not base_url:
        raise RuntimeError("WEBHOOK_DOMAIN/RAILWAY_PUBLIC_DOMAIN is not set, can't run webhook mode")

    webhook_url = f"{base_url}{webhook_path}"

    secret = os.getenv("WEBHOOK_SECRET")  # optional
    host = os.getenv("WEB_SERVER_HOST", "0.0.0.0")
    port = int(os.getenv("PORT", os.getenv("WEB_SERVER_PORT", "8080")))

    async def on_startup(_app: web.Application) -> None:
        me = await bot.get_me()
        logging.info("Bot started (webhook) as @%s (id=%s)", me.username, me.id)
        await bot.set_webhook(url=webhook_url, secret_token=secret)

    async def on_shutdown(_app: web.Application) -> None:
        # remove webhook and close session gracefully
        try:
            await bot.delete_webhook(drop_pending_updates=True)
        finally:
            await bot.session.close()

    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    # Register webhook handler
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret).register(app, path=webhook_path)
    setup_application(app, dp, bot=bot)

    logging.info("Webhook URL: %s (path=%s)", webhook_url, webhook_path)
    web.run_app(app, host=host, port=port)

async def main():
    # If Railway domain exists (or WEBHOOK_DOMAIN is provided) -> run webhook, else -> polling
    if _guess_webhook_base_url():
        await _run_webhook()
    else:
        await _run_polling()

if __name__ == "__main__":
if __name__ == "__main__":
    import asyncio, os
    if os.name == "nt":
        try:
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        except Exception as e:
            logging.warning("Failed to set WindowsSelectorEventLoopPolicy: %s", e)
    asyncio.run(main())