import asyncio
import html as html_lib
import logging
import os
import random
import re
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import quote

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    BusinessConnection,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
)

# ===== НАСТРОЙКИ =====
BOT_TOKEN = os.getenv("BOT_TOKEN") or ""

GRAM_WALLET = "UQCCM5BMWyBPnk_5hABMSDEiH68Zp3QrWL0N6-dYoeqZdc-g"  # кошелёк для приёма Gram
NANO = 10**9  # 1 Gram = 10^9 (9 знаков после запятой)
DB_PATH = "bot.db"
ADMIN_ID = 8763736944  # твой Telegram id
TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY")  # необязательно, но снимает лимиты

# Тарифы: days=None означает "навсегда"
PLANS = {
    "2w": {"title": "2 недели", "days": 14, "stars": 75, "gram": 1},
    "1m": {"title": "1 месяц", "days": 30, "stars": 150, "gram": 2},
    "life": {"title": "Навсегда", "days": None, "stars": 300, "gram": 5},
}
MSK = timezone(timedelta(hours=3))

REMIND_BEFORE = timedelta(days=2)      # за сколько до конца напоминать о продлении
REMIND_EVERY = 30 * 60                 # как часто проверять, секунд
GRAM_POLL_EVERY = 30                   # как часто проверять переводы Gram, секунд
GRAM_MAX_AGE = timedelta(days=3)       # автозачёт только для переводов не старше этого срока
# =====================

logging.basicConfig(level=logging.INFO)
if ":" not in BOT_TOKEN:
    raise SystemExit("Укажи токен: переменная окружения BOT_TOKEN или строка BOT_TOKEN в файле.")
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ===== БАЗА ДАННЫХ =====
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db() -> None:
    conn = db()
    try:
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    has_access INTEGER NOT NULL DEFAULT 0,
                    access_since TEXT
                );
                CREATE TABLE IF NOT EXISTS payments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    method TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    tx_id TEXT UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS nft_offers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    connection_id TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    text TEXT NOT NULL,
                    gift_url TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS business_connections (
                    connection_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    is_enabled INTEGER NOT NULL DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS support_msgs (
                    admin_msg_id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL
                );
                """
            )
            # Миграция старой базы. Те, кто уже купил доступ раньше, остаются "навсегда"
            # (access_until = NULL при has_access = 1 значит "без срока").
            _ensure_column(conn, "users", "access_until", "TEXT")
            _ensure_column(conn, "payments", "plan", "TEXT")
            _ensure_column(conn, "payments", "refunded", "INTEGER NOT NULL DEFAULT 0")
            _ensure_column(conn, "users", "reminded_for", "TEXT")  # для какого срока уже напомнили
            _ensure_column(conn, "users", "revoked_at", "TEXT")    # когда админ забрал доступ
            _ensure_column(conn, "nft_offers", "created_at", "INTEGER")
            _ensure_column(conn, "nft_offers", "status", "TEXT NOT NULL DEFAULT 'active'")
    finally:
        conn.close()


def access_info(user_id: int) -> tuple[bool, datetime | None]:
    """(есть ли доступ сейчас, до какого момента). until=None при доступе значит "навсегда"."""
    conn = db()
    try:
        row = conn.execute(
            "SELECT has_access, access_until FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row or not row["has_access"]:
        return False, None
    if row["access_until"] is None:
        return True, None
    until = datetime.fromisoformat(row["access_until"])
    return until > datetime.now(timezone.utc), until


def has_access(user_id: int) -> bool:
    return access_info(user_id)[0]


def is_lifetime(user_id: int) -> bool:
    active, until = access_info(user_id)
    return active and until is None


def access_text(user_id: int) -> str:
    active, until = access_info(user_id)
    if not active:
        return "Доступа нет."
    if until is None:
        return "Доступ активен: навсегда ✅"
    return f"Доступ активен до {until.astimezone(MSK):%d.%m.%Y %H:%M} (МСК) ✅"


def used_gram_txs(user_id: int) -> set[str]:
    conn = db()
    try:
        rows = conn.execute(
            "SELECT tx_id FROM payments WHERE user_id = ? AND method = 'gram'", (user_id,)
        ).fetchall()
    finally:
        conn.close()
    return {r["tx_id"] for r in rows}


def grant_access(user, plan_key: str, method: str, amount: int, tx_id: str) -> bool:
    """Записывает платёж и выдаёт/продлевает доступ. False, если этот платёж уже был записан.

    Если подписка ещё действует, новый срок прибавляется к концу текущего.
    Вечный доступ не сокращается покупкой короткого тарифа.
    """
    plan = PLANS[plan_key]
    now = datetime.now(timezone.utc)
    conn = db()
    try:
        with conn:
            try:
                conn.execute(
                    "INSERT INTO payments (user_id, method, plan, amount, tx_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (user.id, method, plan_key, amount, tx_id, now.isoformat(timespec="seconds")),
                )
            except sqlite3.IntegrityError:
                return False

            row = conn.execute(
                "SELECT has_access, access_until FROM users WHERE user_id = ?", (user.id,)
            ).fetchone()
            already_lifetime = bool(row and row["has_access"] and row["access_until"] is None)

            if plan["days"] is None or already_lifetime:
                new_until = None
            else:
                base = now
                if row and row["has_access"] and row["access_until"]:
                    current = datetime.fromisoformat(row["access_until"])
                    if current > now:
                        base = current
                new_until = (base + timedelta(days=plan["days"])).isoformat(timespec="seconds")

            conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, has_access, access_since, access_until)
                VALUES (?, ?, ?, 1, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = COALESCE(excluded.username, users.username),
                    full_name = COALESCE(excluded.full_name, users.full_name),
                    has_access = 1,
                    access_since = COALESCE(users.access_since, excluded.access_since),
                    access_until = excluded.access_until
                """,
                (user.id, user.username, user.full_name, now.isoformat(timespec="seconds"), new_until),
            )
        return True
    finally:
        conn.close()


async def notify_admin(user, plan_key: str, method: str, amount_text: str) -> None:
    """Присылает владельцу сообщение о новой оплате."""
    if not ADMIN_ID:
        return
    uname = f"@{user.username}" if user.username else "без username"
    name = user.full_name or f"id {user.id}"
    method_name = "⭐ Stars" if method == "stars" else "💎 Gram"
    text = (
        "💰 <b>Новая оплата</b>\n"
        f"Покупатель: {html_lib.escape(name)} ({html_lib.escape(uname)})\n"
        f"id: <code>{user.id}</code>\n"
        f"Тариф: {PLANS[plan_key]['title']}\n"
        f"Способ: {method_name}\n"
        f"Сумма: {amount_text}"
    )
    try:
        await bot.send_message(ADMIN_ID, text, parse_mode="HTML")
    except Exception:
        logging.exception("Не удалось отправить уведомление админу")


def ensure_user(user) -> None:
    """Запоминает каждого, кто написал боту (нужно для рассылки)."""
    conn = db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO users (user_id, username, full_name, has_access) VALUES (?, ?, ?, 0) "
                "ON CONFLICT(user_id) DO UPDATE SET "
                "username = excluded.username, full_name = excluded.full_name",
                (user.id, user.username, user.full_name),
            )
    finally:
        conn.close()


def user_from_db(user_id: int):
    conn = db()
    try:
        row = conn.execute(
            "SELECT username, full_name FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()
    return SimpleNamespace(
        id=user_id,
        username=row["username"] if row else None,
        full_name=row["full_name"] if row else None,
    )


def all_user_ids() -> list[int]:
    conn = db()
    try:
        return [r["user_id"] for r in conn.execute("SELECT user_id FROM users")]
    finally:
        conn.close()


def recompute_access(user_id: int) -> None:
    """Пересчитывает доступ по всем не возвращённым платежам (после возврата).

    Повторяет ту же логику, что и grant_access: сроки прибавляются друг к другу,
    вечный тариф перекрывает всё. Платежи до ручного /revoke не учитываются.
    """
    conn = db()
    try:
        with conn:
            u = conn.execute("SELECT revoked_at FROM users WHERE user_id = ?", (user_id,)).fetchone()
            revoked_at = u["revoked_at"] if u else None
            rows = conn.execute(
                "SELECT plan, created_at FROM payments WHERE user_id = ? AND refunded = 0 ORDER BY id",
                (user_id,),
            ).fetchall()
            active = False
            lifetime = False
            until = None
            for r in rows:
                if revoked_at and r["created_at"] <= revoked_at:
                    continue
                if r["plan"] is None:
                    days = None  # старые покупки без тарифа - навсегда
                elif r["plan"] in PLANS:
                    days = PLANS[r["plan"]]["days"]
                else:
                    continue
                active = True
                if lifetime:
                    continue
                if days is None:
                    lifetime = True
                    until = None
                    continue
                created = datetime.fromisoformat(r["created_at"])
                base = until if (until and until > created) else created
                until = base + timedelta(days=days)
            if not active:
                conn.execute(
                    "UPDATE users SET has_access = 0, access_until = NULL WHERE user_id = ?", (user_id,)
                )
            else:
                new_until = None if lifetime else until.isoformat(timespec="seconds")
                conn.execute(
                    "UPDATE users SET has_access = 1, access_until = ? WHERE user_id = ?",
                    (new_until, user_id),
                )
    finally:
        conn.close()


def revoke_access(user_id: int) -> bool:
    conn = db()
    try:
        with conn:
            cur = conn.execute(
                "UPDATE users SET has_access = 0, access_until = NULL, revoked_at = ? WHERE user_id = ?",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"), user_id),
            )
            return cur.rowcount > 0
    finally:
        conn.close()


# ===== ТЕКСТЫ И КЛАВИАТУРЫ =====
def plans_keyboard() -> InlineKeyboardMarkup:
    """Экран 1: только сроки, без цен."""
    rows = [
        [InlineKeyboardButton(text=p["title"], callback_data=f"plan:{key}")]
        for key, p in PLANS.items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plans_text(user_id: int) -> str:
    text = "<b>Выберите срок подписки:</b>"
    if has_access(user_id):
        text = f"{access_text(user_id)}\nМожно продлить, срок прибавится к текущему.\n\n{text}"
    return text


def method_keyboard(plan_key: str) -> InlineKeyboardMarkup:
    """Экран 2: цены и способ оплаты выбранного срока."""
    p = PLANS[plan_key]
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"⭐ {p['stars']} звёзд", callback_data=f"stars:{plan_key}")],
            [InlineKeyboardButton(text=f"💎 {p['gram']} Gram", callback_data=f"gram:{plan_key}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="plans")],
        ]
    )


async def show(call: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Меняет текущее сообщение (чтобы кнопка «Назад» не плодила новые)."""
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=keyboard)
    except TelegramBadRequest:
        pass  # например, текст не изменился


START_TEXT = (
    "<b>Как начать пользоваться ботом:</b>\n"
    "Отправь /dostbot - и доступ будет выдан автоматически\n\n"
    "<b>Как создать оффер:</b>\n\n"
    "Отправь команду в чат с определенным человеком:\n\n"
    "<code>/nft ССЫЛКА_НА_НФТ ЦЕНА ВАЛЮТА</code>\n\n"
    "<b>Примеры:</b>\n"
    "<code>/nft https://t.me/nft/DurovsCap-1234 1000 stars</code>\n"
    "<code>/nft https://t.me/nft/DurovsCap-1234 100 gram</code>\n\n"
    "<b>Валюты:</b> stars/gram\n\n"
    "Команду нужно отправлять через бизнес-аккаунт Telegram в чате с продавцом.\n\n"
    "Полная инструкция: /help"
)


HELP_TEXT = (
    "<b>📖 Инструкция</b>\n\n"
    "<b>1. Подключение бота к аккаунту</b>\n"
    "Нужен Telegram Premium (функция Telegram Business).\n"
    "• Настройки → Telegram для бизнеса → Чат-боты\n"
    "• Введи имя этого бота и добавь его\n"
    "• Доступ к чатам: «Все личные чаты» (или выбери нужные)\n"
    "• Права: включи «Отвечать на сообщения» и «Удалять сообщения» - "
    "второе нужно, чтобы бот убирал твою команду из чата\n"
    "Когда всё готово, бот напишет «Бот подключён к вашему аккаунту ✅».\n\n"
    "<b>2. Доступ</b>\n"
    "Отправь /dostbot и выбери тариф (оплата Stars или Gram). "
    "Свой срок можно посмотреть командой /status.\n\n"
    "<b>3. Как создать оффер</b>\n"
    "Открой личный чат с нужным человеком (не чат с ботом!) и отправь:\n"
    "<code>/nft ССЫЛКА_НА_НФТ ЦЕНА ВАЛЮТА</code>\n\n"
    "<b>Примеры:</b>\n"
    "<code>/nft https://t.me/nft/PlushPepe-2367 1000 stars</code>\n"
    "<code>/nft https://t.me/nft/PlushPepe-2367 100 gram</code>\n\n"
    "• Ссылку на подарок бери в самом подарке: «Поделиться» → «Скопировать ссылку»\n"
    "• Цена - число (для stars только целое)\n"
    "• Валюта: <b>stars</b> или <b>gram</b>\n\n"
    "<b>4. Что произойдёт</b>\n"
    "Бот сам удалит твою команду и отправит в чат сообщение: карточка подарка, "
    "текст «ник предлагает вам цену… за коллекционный подарок…», строка со временем "
    "и две кнопки «Отклонить» и «Принять». Команда работает только от тебя - "
    "если её напишет собеседник, бот не отреагирует.\n\n"
    "<b>5. Кнопки</b>\n"
    "• «Принять» - сообщение сменится на «Подарок успешно продан!» с кнопкой «Передать NFT», по ней человек увидит «Ты попался на пранк»\n"
    "• «Отклонить» - кнопки в чате заменятся на «❌ Предложение отклонено», "
    "а тебе в этот бот придёт уведомление, кто отклонил\n\n"
    "<b>6. Если что-то не работает</b>\n"
    "• «Не получилось отправить сообщение» - бот покажет причину от Telegram. "
    "Проверь ссылку и права бота (пункт 1)\n"
    "• <b>PEER_FLOOD</b> - Telegram временно ограничил твой аккаунт за сообщения "
    "незнакомым. Проверь @SpamBot, подожди и не пиши многим новым людям подряд\n"
    "• Не отвечает на /nft - проверь /status, возможно, закончился срок доступа\n"
    "• Остальное - /support\n\n"
    "<i>Бот делает шуточные офферы. Не используй его, чтобы вводить людей в "
    "заблуждение или обманывать при сделках.</i>"
)


# ===== КОМАНДЫ =====
@dp.message(CommandStart())
async def start(message: Message):
    ensure_user(message.from_user)
    await message.answer(START_TEXT, parse_mode="HTML")


@dp.message(Command("help", "instruction"))
async def help_cmd(message: Message):
    await message.answer(HELP_TEXT, parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True))


@dp.message(Command("dostbot"))
async def dostbot(message: Message):
    ensure_user(message.from_user)
    uid = message.from_user.id
    if is_lifetime(uid):
        await message.answer("У вас уже есть доступ навсегда ✅")
        return
    await message.answer(plans_text(uid), parse_mode="HTML", reply_markup=plans_keyboard())


@dp.callback_query(F.data == "plans")
async def back_to_plans(call: CallbackQuery):
    await call.answer()
    uid = call.from_user.id
    if is_lifetime(uid):
        await show(call, "У вас уже есть доступ навсегда ✅", InlineKeyboardMarkup(inline_keyboard=[]))
        return
    await show(call, plans_text(uid), plans_keyboard())


@dp.callback_query(F.data.startswith("plan:"))
async def choose_plan(call: CallbackQuery):
    await call.answer()
    plan_key = call.data.split(":", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan:
        return
    if is_lifetime(call.from_user.id):
        await show(call, "У вас уже есть доступ навсегда ✅", InlineKeyboardMarkup(inline_keyboard=[]))
        return
    await show(
        call,
        f"Тариф: <b>{plan['title']}</b>\nВыберите способ оплаты 👇",
        method_keyboard(plan_key),
    )


@dp.message(Command("status"))
async def status(message: Message):
    uid = message.from_user.id
    if has_access(uid):
        await message.answer(access_text(uid))
    else:
        await message.answer("Доступа нет. Отправьте /dostbot, чтобы оплатить.")


# ===== ОПЛАТА ЗВЁЗДАМИ (Telegram Stars) =====
@dp.callback_query(F.data.startswith("stars:"))
async def pay_stars(call: CallbackQuery):
    await call.answer()
    plan_key = call.data.split(":", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan:
        return
    if is_lifetime(call.from_user.id):
        await call.message.answer("У вас уже есть доступ навсегда ✅")
        return
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title=f"Подписка: {plan['title']}",
        description="Доступ к боту",
        payload=f"sub:{plan_key}",
        currency="XTR",
        prices=[LabeledPrice(label=f"Подписка: {plan['title']}", amount=plan["stars"])],
        provider_token="",
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    payload = query.invoice_payload or ""
    plan = PLANS.get(payload[4:]) if payload.startswith("sub:") else None
    if not plan or query.total_amount != plan["stars"]:
        await query.answer(ok=False, error_message="Тариф недоступен, откройте /dostbot заново")
        return
    if is_lifetime(query.from_user.id):
        await query.answer(ok=False, error_message="У вас уже есть доступ навсегда ✅")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def paid(message: Message):
    payment = message.successful_payment
    payload = payment.invoice_payload or ""
    if not payload.startswith("sub:"):
        return
    plan_key = payload[4:]
    if plan_key not in PLANS:
        # деньги уже списаны, а тариф неизвестен - сообщаем владельцу
        logging.error("Оплата с неизвестным тарифом: %s", payload)
        if ADMIN_ID:
            try:
                await bot.send_message(
                    ADMIN_ID,
                    f"⚠️ Оплата с неизвестным тарифом {payload} от {message.from_user.id}, "
                    f"{payment.total_amount} звёзд. Нужно выдать доступ вручную.",
                )
            except Exception:
                logging.exception("Не удалось предупредить админа")
        return

    granted = grant_access(
        message.from_user,
        plan_key=plan_key,
        method="stars",
        amount=payment.total_amount,
        tx_id=f"stars:{payment.telegram_payment_charge_id}",
    )
    await message.answer(f"Оплата прошла! {access_text(message.from_user.id)}")
    if granted:
        await notify_admin(message.from_user, plan_key, "stars", f"{payment.total_amount} ⭐")


# ===== ОПЛАТА GRAM =====
def gram_comment(user_id: int, plan_key: str) -> str:
    return f"{user_id}:{plan_key}"


def wallet_link(base: str, user_id: int, plan_key: str) -> str:
    """Ссылка на кошелёк с подставленным адресом, суммой и комментарием."""
    amount = PLANS[plan_key]["gram"] * NANO
    return (
        f"{base}/transfer/{GRAM_WALLET}"
        f"?amount={amount}"
        f"&text={quote(gram_comment(user_id, plan_key))}"
    )


async def fetch_wallet_txs(pages: int = 1) -> list[dict]:
    """Последние транзакции кошелька, новые первыми. Одна страница = до 100 штук."""
    limit = 100
    headers = {"X-API-Key": TONCENTER_API_KEY} if TONCENTER_API_KEY else {}
    result: list[dict] = []
    params: dict = {"address": GRAM_WALLET, "limit": limit}
    async with aiohttp.ClientSession(headers=headers) as session:
        for page in range(pages):
            async with session.get(
                "https://toncenter.com/api/v2/getTransactions",
                params=params,
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                data = await resp.json()
            if not data.get("ok"):
                raise RuntimeError(f"toncenter error: {data}")
            raw = data.get("result", [])
            txs = raw[1:] if page > 0 else raw  # на следующих страницах первая - уже виденная
            result.extend(txs)
            if len(raw) < limit or not txs:
                break
            last = txs[-1]["transaction_id"]
            params = {"address": GRAM_WALLET, "limit": limit, "lt": last["lt"], "hash": last["hash"]}
            await asyncio.sleep(1.1)  # лимит toncenter без ключа - 1 запрос в секунду
    return result


async def find_gram_payment(user_id: int, plan_key: str) -> str | None:
    """Ищет входящий перевод нужной суммы с комментарием user_id:plan, который ещё не засчитан.
    Возвращает хэш транзакции."""
    need = PLANS[plan_key]["gram"] * NANO
    expected = gram_comment(user_id, plan_key)
    used = used_gram_txs(user_id)

    for tx in await fetch_wallet_txs(1):
        in_msg = tx.get("in_msg") or {}
        comment = (in_msg.get("message") or "").strip()
        value = int(in_msg.get("value") or 0)
        tx_hash = tx["transaction_id"]["hash"]
        if comment == expected and value >= need and f"gram:{tx_hash}" not in used:
            return tx_hash
    return None


@dp.callback_query(F.data.startswith("gram:"))
async def pay_gram(call: CallbackQuery):
    await call.answer()
    plan_key = call.data.split(":", 1)[1]
    plan = PLANS.get(plan_key)
    if not plan:
        return
    uid = call.from_user.id
    if is_lifetime(uid):
        await call.message.answer("У вас уже есть доступ навсегда ✅")
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Tonkeeper", url=wallet_link("https://app.tonkeeper.com", uid, plan_key))],
            [InlineKeyboardButton(text="Tonhub", url=wallet_link("https://tonhub.com", uid, plan_key))],
            [InlineKeyboardButton(text="MyTonWallet", url=wallet_link("https://connect.mytonwallet.org", uid, plan_key))],
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data=f"check_gram:{plan_key}")],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"plan:{plan_key}")],
        ]
    )
    await show(
        call,
        f"Тариф «{plan['title']}»: {plan['gram']} Gram 👇\n"
        "Выберите кошелёк. Сумма, адрес и комментарий уже подставлены. "
        "После перевода нажмите «Я оплатил».\n\n"
        "Если кошелька нет в списке, переведите вручную:\n"
        f"Адрес: <code>{GRAM_WALLET}</code>\n"
        f"Сумма: <b>{plan['gram']} Gram</b>\n"
        f"Комментарий: <code>{gram_comment(uid, plan_key)}</code> (обязательно!)",
        keyboard,
    )


@dp.callback_query(F.data.startswith("check_gram:"))
async def check_gram(call: CallbackQuery):
    uid = call.from_user.id
    plan_key = call.data.split(":", 1)[1]
    if plan_key not in PLANS:
        await call.answer()
        return
    if is_lifetime(uid):
        await call.answer("У вас уже есть доступ навсегда ✅", show_alert=True)
        return
    try:
        tx_hash = await find_gram_payment(uid, plan_key)
    except Exception:
        logging.exception("Ошибка проверки платежа Gram")
        await call.answer("Не удалось проверить платёж, попробуйте через минуту.", show_alert=True)
        return

    if not tx_hash:
        await call.answer(
            "Платёж пока не найден. Подождите минуту и нажмите снова. "
            "Проверьте, что указали комментарий.",
            show_alert=True,
        )
        return

    amount = PLANS[plan_key]["gram"] * NANO
    granted = grant_access(call.from_user, plan_key=plan_key, method="gram", amount=amount, tx_id=f"gram:{tx_hash}")
    await call.answer()
    await call.message.answer(f"Оплата получена! {access_text(uid)}")
    if granted:
        await notify_admin(call.from_user, plan_key, "gram", f"{PLANS[plan_key]['gram']} Gram")


# ===== КОМАНДЫ ВЛАДЕЛЬЦА =====
@dp.message(Command("myid"))
async def myid(message: Message):
    await message.answer(f"Ваш Telegram id: <code>{message.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("users"))
async def users_list(message: Message):
    if not ADMIN_ID or message.from_user.id != ADMIN_ID:
        return  # для остальных команда как будто не существует

    conn = db()
    try:
        rows = conn.execute(
            """
            SELECT u.user_id, u.username, u.full_name, u.access_since, u.access_until,
                   (SELECT method FROM payments p WHERE p.user_id = u.user_id
                    ORDER BY p.id DESC LIMIT 1) AS method
            FROM users u
            WHERE u.has_access = 1
            ORDER BY u.access_since
            """
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        await message.answer("Пока никто не купил подписку.")
        return

    now = datetime.now(timezone.utc)
    active_count = 0
    lines = []
    for i, r in enumerate(rows, 1):
        uname = f"@{r['username']}" if r["username"] else "без username"
        if r["access_until"] is None:
            term = "навсегда"
            active_count += 1
        else:
            until = datetime.fromisoformat(r["access_until"])
            if until > now:
                term = f"до {until.astimezone(MSK):%d.%m.%Y %H:%M}"
                active_count += 1
            else:
                term = "истёк"
        lines.append(f"{i}. {r['full_name'] or 'без имени'} ({uname})\n   id: {r['user_id']} | {r['method']} | {term}")

    await message.answer(f"Купили подписку: {len(rows)} (активных сейчас: {active_count})")
    chunk = ""
    for line in lines:  # Telegram не принимает сообщения длиннее 4096 символов
        if len(chunk) + len(line) > 3500:
            await message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk)


@dp.message(Command("allusers"))
async def all_users(message: Message):
    """Все, кто запускал бота (с подпиской и без), с их id."""
    if not is_admin(message.from_user.id):
        return

    conn = db()
    try:
        rows = conn.execute(
            "SELECT user_id, username, full_name, has_access, access_until "
            "FROM users ORDER BY rowid"
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        await message.answer("Пока никто не запускал бота.")
        return

    now = datetime.now(timezone.utc)
    paid = 0
    lines = []
    for i, r in enumerate(rows, 1):
        uname = f"@{r['username']}" if r["username"] else "без username"
        if r["has_access"] and (
            r["access_until"] is None or datetime.fromisoformat(r["access_until"]) > now
        ):
            mark = "✅"
            paid += 1
        else:
            mark = "—"
        lines.append(f"{i}. {r['full_name'] or 'без имени'} ({uname})\n   id: {r['user_id']} | {mark}")

    await message.answer(f"Всего запускали бота: {len(rows)} (с активной подпиской: {paid})")
    chunk = ""
    for line in lines:  # Telegram не принимает сообщения длиннее 4096 символов
        if len(chunk) + len(line) > 3500:
            await message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk)


# ===== АВТОЗАЧЁТ GRAM =====
GRAM_COMMENT_RE = re.compile(r"^(\d+):(" + "|".join(re.escape(k) for k in PLANS) + r")$")


def known_gram_txs() -> set[str]:
    conn = db()
    try:
        rows = conn.execute("SELECT tx_id FROM payments WHERE method = 'gram'").fetchall()
    finally:
        conn.close()
    return {r["tx_id"] for r in rows}


async def process_gram_payments(pages: int = 1) -> None:
    """Сам находит новые переводы с комментарием ID:тариф и выдаёт доступ."""
    txs = await fetch_wallet_txs(pages)
    known = known_gram_txs()
    cutoff = datetime.now(timezone.utc) - GRAM_MAX_AGE
    for tx in reversed(txs):  # сначала старые
        in_msg = tx.get("in_msg") or {}
        if not in_msg.get("source"):  # не входящий перевод
            continue
        m = GRAM_COMMENT_RE.match((in_msg.get("message") or "").strip())
        if not m:
            continue
        tx_hash = tx["transaction_id"]["hash"]
        if f"gram:{tx_hash}" in known:
            continue
        utime = tx.get("utime")
        if utime and datetime.fromtimestamp(int(utime), timezone.utc) < cutoff:
            continue
        user_id, plan_key = int(m.group(1)), m.group(2)
        value = int(in_msg.get("value") or 0)
        if value < PLANS[plan_key]["gram"] * NANO:
            continue
        user = user_from_db(user_id)
        if not grant_access(user, plan_key, "gram", value, f"gram:{tx_hash}"):
            continue
        known.add(f"gram:{tx_hash}")
        try:
            await bot.send_message(user_id, f"Оплата получена! {access_text(user_id)}")
        except Exception:
            logging.warning("Не удалось написать пользователю %s про оплату", user_id)
        await notify_admin(user, plan_key, "gram", f"{PLANS[plan_key]['gram']} Gram (автоматически)")


async def gram_loop() -> None:
    first = True  # при старте смотрим глубже, чтобы не потерять переводы, пока бот был выключен
    while True:
        try:
            await process_gram_payments(pages=5 if first else 1)
            first = False
        except Exception:
            logging.exception("Ошибка автопроверки Gram")
        await asyncio.sleep(GRAM_POLL_EVERY)


# ===== НАПОМИНАНИЯ О ПРОДЛЕНИИ =====
async def send_expiry_reminders() -> None:
    now = datetime.now(timezone.utc)
    conn = db()
    try:
        rows = conn.execute(
            "SELECT user_id, access_until, reminded_for FROM users "
            "WHERE has_access = 1 AND access_until IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔄 Продлить", callback_data="plans")]]
    )
    for r in rows:
        until = datetime.fromisoformat(r["access_until"])
        if not (now < until <= now + REMIND_BEFORE):
            continue
        if r["reminded_for"] == r["access_until"]:
            continue  # про этот срок уже напоминали
        text = (
            f"⏰ Подписка заканчивается {until.astimezone(MSK):%d.%m.%Y в %H:%M} (МСК).\n"
            "Продлите заранее - новый срок прибавится к текущему."
        )
        try:
            await bot.send_message(r["user_id"], text, reply_markup=keyboard)
        except TelegramForbiddenError:
            pass  # человек заблокировал бота, повторять не будем
        except Exception:
            logging.exception("Не удалось отправить напоминание %s", r["user_id"])
            continue  # попробуем в следующий проход
        conn = db()
        try:
            with conn:
                conn.execute(
                    "UPDATE users SET reminded_for = ? WHERE user_id = ?",
                    (r["access_until"], r["user_id"]),
                )
        finally:
            conn.close()
        await asyncio.sleep(0.05)


async def reminders_loop() -> None:
    while True:
        try:
            await send_expiry_reminders()
        except Exception:
            logging.exception("Ошибка рассылки напоминаний")
        await asyncio.sleep(REMIND_EVERY)


# ===== АДМИН-КОМАНДЫ =====
def is_admin(user_id: int | None) -> bool:
    return bool(ADMIN_ID) and user_id == ADMIN_ID


def plans_hint() -> str:
    return ", ".join(f"{k} ({p['title']})" for k, p in PLANS.items())


def amount_text(method: str, amount: int) -> str:
    if method == "stars":
        return f"{amount} ⭐"
    if method == "gram":
        return f"{amount / NANO:g} Gram"
    return "вручную"


@dp.message(Command("grant"))
async def cmd_grant(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in PLANS:
        await message.answer(f"Использование: /grant ID ТАРИФ\nТарифы: {plans_hint()}")
        return
    uid, plan_key = int(parts[0]), parts[1]
    grant_access(user_from_db(uid), plan_key, "manual", 0, f"manual:{uuid.uuid4().hex}")
    await message.answer(f"Выдано: {PLANS[plan_key]['title']} для {uid}.\n{access_text(uid)}")
    try:
        await bot.send_message(uid, f"Вам выдан доступ. {access_text(uid)}")
    except Exception:
        await message.answer("(человеку написать не удалось - возможно, он не запускал бота)")


@dp.message(Command("revoke"))
async def cmd_revoke(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer("Использование: /revoke ID")
        return
    if revoke_access(int(arg)):
        await message.answer(f"Доступ у {arg} отключён.")
    else:
        await message.answer("Такого пользователя нет в базе.")


@dp.message(Command("payments"))
async def cmd_payments(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip()
    if not arg.isdigit():
        await message.answer("Использование: /payments ID")
        return
    conn = db()
    try:
        rows = conn.execute(
            "SELECT id, method, plan, amount, created_at, refunded FROM payments "
            "WHERE user_id = ? ORDER BY id DESC LIMIT 15",
            (int(arg),),
        ).fetchall()
    finally:
        conn.close()
    if not rows:
        await message.answer("Платежей нет.")
        return
    lines = []
    for r in rows:
        when = datetime.fromisoformat(r["created_at"]).astimezone(MSK)
        title = PLANS[r["plan"]]["title"] if r["plan"] in PLANS else "-"
        mark = " (возвращён)" if r["refunded"] else ""
        lines.append(
            f"#{r['id']} | {title} | {amount_text(r['method'], r['amount'])} | {when:%d.%m.%Y %H:%M}{mark}"
        )
    await message.answer("\n".join(lines) + "\n\nВернуть звёзды: /refund НОМЕР")


@dp.message(Command("refund"))
async def cmd_refund(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        await message.answer("Использование: /refund НОМЕР_ПЛАТЕЖА\nНомера смотри в /payments ID")
        return
    conn = db()
    try:
        row = conn.execute("SELECT * FROM payments WHERE id = ?", (int(arg),)).fetchone()
    finally:
        conn.close()
    if not row:
        await message.answer("Платёж не найден.")
        return
    if row["refunded"]:
        await message.answer("Этот платёж уже возвращён.")
        return
    if row["method"] != "stars":
        await message.answer(
            "Автоматически возвращаются только звёзды. Gram верни переводом из кошелька, "
            f"а потом забери доступ: /revoke {row['user_id']}"
        )
        return
    title = PLANS[row["plan"]]["title"] if row["plan"] in PLANS else "-"
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Вернуть", callback_data=f"refund_yes:{row['id']}"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="refund_no"),
            ]
        ]
    )
    await message.answer(
        f"Вернуть платёж #{row['id']}?\n"
        f"Пользователь: {row['user_id']}\n"
        f"Тариф: {title}, {row['amount']} ⭐\n"
        "После возврата доступ пересчитается.",
        reply_markup=keyboard,
    )


@dp.callback_query(F.data == "refund_no")
async def refund_no(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    await call.message.edit_text("Отменено.")


@dp.callback_query(F.data.startswith("refund_yes:"))
async def refund_yes(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    pid = int(call.data.split(":", 1)[1])
    conn = db()
    try:
        row = conn.execute("SELECT * FROM payments WHERE id = ?", (pid,)).fetchone()
    finally:
        conn.close()
    if not row or row["refunded"] or row["method"] != "stars":
        await call.message.edit_text("Платёж не найден или уже возвращён.")
        return
    charge_id = row["tx_id"].split(":", 1)[1]
    try:
        await bot.refund_star_payment(
            user_id=row["user_id"], telegram_payment_charge_id=charge_id
        )
    except Exception as e:
        logging.exception("Ошибка возврата звёзд")
        await call.message.edit_text(f"Не удалось вернуть звёзды: {e}")
        return
    conn = db()
    try:
        with conn:
            conn.execute("UPDATE payments SET refunded = 1 WHERE id = ?", (pid,))
    finally:
        conn.close()
    recompute_access(row["user_id"])
    status_line = access_text(row["user_id"])
    await call.message.edit_text(
        f"✅ Возвращено {row['amount']} ⭐ пользователю {row['user_id']}.\n{status_line}"
    )
    try:
        await bot.send_message(
            row["user_id"], f"Платёж на {row['amount']} ⭐ возвращён. {status_line}"
        )
    except Exception:
        pass


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message.from_user.id):
        return
    conn = db()
    try:
        pays = conn.execute(
            "SELECT method, amount, created_at FROM payments "
            "WHERE refunded = 0 AND method IN ('stars', 'gram')"
        ).fetchall()
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        holders = [r["user_id"] for r in conn.execute("SELECT user_id FROM users WHERE has_access = 1")]
    finally:
        conn.close()

    now = datetime.now(timezone.utc)
    today = now.astimezone(MSK).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    periods = [
        ("Сегодня", today),
        ("7 дней", now - timedelta(days=7)),
        ("30 дней", now - timedelta(days=30)),
        ("Всё время", None),
    ]
    lines = ["📊 Выручка (без возвратов и ручных выдач)"]
    for title, since in periods:
        count = stars = gram = 0
        for p in pays:
            if since and datetime.fromisoformat(p["created_at"]) < since:
                continue
            count += 1
            if p["method"] == "stars":
                stars += p["amount"]
            else:
                gram += p["amount"]
        parts = []
        if stars:
            parts.append(f"{stars} ⭐")
        if gram:
            parts.append(f"{gram / NANO:g} Gram")
        lines.append(f"{title}: оплат {count}" + (" - " + " + ".join(parts) if parts else ""))
    active = sum(1 for uid in holders if has_access(uid))
    lines.append(f"\nЛюдей в базе: {total_users}, с активной подпиской: {active}")
    await message.answer("\n".join(lines))


pending_broadcasts: dict[int, str] = {}


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message, command: CommandObject):
    if not is_admin(message.from_user.id):
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("Использование: /broadcast ТЕКСТ\nПеред отправкой я попрошу подтверждение.")
        return
    if len(text) > 3800:
        await message.answer("Слишком длинный текст, сократи.")
        return
    pending_broadcasts[message.from_user.id] = text
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Отправить", callback_data="bc_yes"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="bc_no"),
            ]
        ]
    )
    await message.answer(
        f"Рассылка для {len(all_user_ids())} чел. Текст:\n\n{text}", reply_markup=keyboard
    )


@dp.callback_query(F.data == "bc_no")
async def broadcast_no(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    pending_broadcasts.pop(call.from_user.id, None)
    await call.answer()
    await call.message.edit_text("Рассылка отменена.")


@dp.callback_query(F.data == "bc_yes")
async def broadcast_yes(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer()
    text = pending_broadcasts.pop(call.from_user.id, None)
    if not text:
        await call.message.edit_text("Текст рассылки потерян, отправь /broadcast заново.")
        return
    await call.message.edit_text("Рассылка идёт...")
    ok = fail = 0
    for uid in all_user_ids():
        try:
            await bot.send_message(uid, text)
            ok += 1
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after)
            try:
                await bot.send_message(uid, text)
                ok += 1
            except Exception:
                fail += 1
        except Exception:
            fail += 1  # заблокировал бота или удалил аккаунт
        await asyncio.sleep(0.05)  # не выходим за лимиты Telegram
    await call.message.edit_text(f"Рассылка завершена. Доставлено: {ok}, не доставлено: {fail}.")


# ===== ПОДДЕРЖКА =====
support_waiting: set[int] = set()  # кто сейчас пишет обращение


def save_support_msg(admin_msg_id: int, user_id: int) -> None:
    conn = db()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO support_msgs (admin_msg_id, user_id) VALUES (?, ?)",
                (admin_msg_id, user_id),
            )
    finally:
        conn.close()


def support_user_for(admin_msg_id: int) -> int | None:
    conn = db()
    try:
        row = conn.execute(
            "SELECT user_id FROM support_msgs WHERE admin_msg_id = ?", (admin_msg_id,)
        ).fetchone()
    finally:
        conn.close()
    return row["user_id"] if row else None


@dp.message(Command("support"), F.chat.type == "private")
async def cmd_support(message: Message):
    ensure_user(message.from_user)
    support_waiting.add(message.from_user.id)
    await message.answer(
        "Напишите ваш вопрос одним сообщением (можно приложить фото или скриншот).\n"
        "Отмена: /cancel"
    )


@dp.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message):
    if message.from_user.id in support_waiting:
        support_waiting.discard(message.from_user.id)
        await message.answer("Отменено.")


def _is_support_msg(m: Message) -> bool:
    return (
        bool(m.from_user)
        and m.from_user.id in support_waiting
        and not (m.text or "").startswith("/")
    )


@dp.message(F.chat.type == "private", _is_support_msg)
async def support_message(message: Message):
    user = message.from_user
    support_waiting.discard(user.id)
    uname = f"@{user.username}" if user.username else "без username"
    name = user.full_name or f"id {user.id}"
    try:
        header = await bot.send_message(
            ADMIN_ID,
            "📩 <b>Обращение в поддержку</b>\n"
            f"От: {html_lib.escape(name)} ({html_lib.escape(uname)})\n"
            f"id: <code>{user.id}</code>\n\n"
            "Чтобы ответить, сделай Reply на это или на следующее сообщение.",
            parse_mode="HTML",
        )
        copied = await bot.copy_message(ADMIN_ID, message.chat.id, message.message_id)
        save_support_msg(header.message_id, user.id)
        save_support_msg(copied.message_id, user.id)
    except Exception:
        logging.exception("Не удалось переслать обращение админу")
        await message.answer("Не удалось отправить сообщение, попробуйте позже: /support")
        return
    await message.answer("Сообщение отправлено ✅ Ответ придёт сюда. Чтобы написать ещё: /support")


def _is_admin_reply(m: Message) -> bool:
    return (
        bool(m.from_user)
        and is_admin(m.from_user.id)
        and m.reply_to_message is not None
        and not (m.text or "").startswith("/")
    )


@dp.message(F.chat.type == "private", _is_admin_reply)
async def support_answer(message: Message):
    uid = support_user_for(message.reply_to_message.message_id)
    if uid is None:
        return  # reply на что-то другое, не на обращение
    try:
        await bot.send_message(uid, "💬 Ответ поддержки:")
        await bot.copy_message(uid, message.chat.id, message.message_id)
        await message.answer("Отправлено ✅")
    except TelegramForbiddenError:
        await message.answer("Не доставлено: человек заблокировал бота.")
    except Exception:
        logging.exception("Не удалось отправить ответ поддержки")
        await message.answer("Не удалось отправить ответ.")


@dp.message(Command("reply"))
async def cmd_reply(message: Message, command: CommandObject):
    """Запасной вариант: /reply ID текст - написать человеку без reply."""
    if not is_admin(message.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer("Использование: /reply ID ТЕКСТ")
        return
    try:
        await bot.send_message(int(parts[0]), f"💬 Ответ поддержки:\n\n{parts[1]}")
        await message.answer("Отправлено ✅")
    except Exception:
        await message.answer("Не удалось отправить (человек не запускал бота или заблокировал его).")


# ===== TELEGRAM BUSINESS: /nft =====
NFT_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me)/nft/([A-Za-z0-9_]+-\d+)", re.IGNORECASE)

# как человек может написать валюту -> как показываем в подписи
CURRENCIES = {
    "stars": "stars", "star": "stars", "start": "stars", "starz": "stars", "xtr": "stars",
    "звезд": "stars", "звёзд": "stars", "звезды": "stars", "звёзды": "stars",
    "звезда": "stars", "звёзда": "stars", "⭐": "stars", "⭐️": "stars",
    "gram": "gram", "grams": "gram", "gr": "gram",
    "грам": "gram", "грамм": "gram", "грамов": "gram", "граммов": "gram",
}


def parse_offer(args: str) -> tuple[str, str, str] | None:
    """Из '/nft ССЫЛКА ЦЕНА ВАЛЮТА' достаёт (slug подарка, цена, валюта) или None."""
    m = NFT_RE.search(args)
    if not m:
        return None
    rest = (args[: m.start()] + " " + args[m.end():]).strip()
    p = re.search(r"(\d+(?:[.,]\d+)?)\s*([^\d\s]+)", rest)
    if not p:
        return None
    cur = CURRENCIES.get(p.group(2).lower())
    if not cur:
        return None
    num = p.group(1).replace(",", ".")
    if len(num) > 12 or float(num) <= 0:
        return None
    if cur == "stars" and "." in num:  # звёзды бывают только целые
        return None
    if "." in num:
        num = num.rstrip("0").rstrip(".")
    return m.group(1), num, cur


def save_connection(connection_id: str, user_id: int, is_enabled: bool) -> None:
    conn = db()
    try:
        with conn:
            conn.execute(
                "INSERT INTO business_connections (connection_id, user_id, is_enabled) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(connection_id) DO UPDATE SET "
                "user_id = excluded.user_id, is_enabled = excluded.is_enabled",
                (connection_id, user_id, int(is_enabled)),
            )
    finally:
        conn.close()


async def get_connection_owner(connection_id: str) -> int | None:
    conn = db()
    try:
        row = conn.execute(
            "SELECT user_id FROM business_connections WHERE connection_id = ?",
            (connection_id,),
        ).fetchone()
    finally:
        conn.close()
    if row:
        return row["user_id"]
    try:  # связи нет в базе (например, бот был выключен) - спрашиваем у Telegram
        bc = await bot.get_business_connection(connection_id)
    except Exception:
        logging.exception("Не удалось получить business connection")
        return None
    save_connection(bc.id, bc.user.id, bc.is_enabled)
    return bc.user.id


async def get_gift_info(slug: str) -> tuple[list[str], str]:
    """Картинки подарка (в порядке попыток) и его название со страницы t.me/nft/..."""
    name, _, number = slug.rpartition("-")
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
    title = f"{spaced} #{number}"  # запасное название, если страница не открылась
    images: list[str] = []
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://t.me/nft/{slug}",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                page = await resp.text()
        img = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        if img:
            images.append(html_lib.unescape(img.group(1)))
        ttl = re.search(r'<meta property="og:title" content="([^"]+)"', page)
        if ttl:
            found = html_lib.unescape(ttl.group(1)).strip()
            if re.search(r"#\d+$", found):
                title = found
    except Exception:
        logging.exception("Не удалось загрузить страницу подарка")
    images.append(f"https://nft.fragment.com/gift/{slug.lower()}.large.jpg")
    return images, title


@dp.business_connection()
async def on_business_connection(bc: BusinessConnection):
    save_connection(bc.id, bc.user.id, bc.is_enabled)
    if bc.is_enabled:
        try:
            await bot.send_message(
                bc.user.id,
                "Бот подключён к вашему аккаунту ✅\n"
                "В чате с человеком отправьте: /nft ССЫЛКА_НА_НФТ",
            )
        except Exception:
            pass


OFFER_TTL = 24 * 60 * 60  # оффер «живёт» 24 часа


def offer_deadline(created_at: int) -> int:
    return created_at + OFFER_TTL - 30  # старт с «23ч 59м», как в настоящем оффере


def time_left_label(created_at: int, now: int | None = None) -> str:
    now = int(time.time()) if now is None else now
    rem = max(0, offer_deadline(created_at) - now)
    return f"⏳ Действует ещё {rem // 3600}ч {(rem % 3600) // 60}м"


def nft_joke_keyboard(owner_id: int, offer_id: int, created_at: int | None = None) -> InlineKeyboardMarkup:
    """Сверху живой таймер, ниже «Отклонить» и «Принять»."""
    rows = []
    if created_at:
        rows.append([InlineKeyboardButton(text=time_left_label(created_at), callback_data="nft_time")])
    rows.append([
        InlineKeyboardButton(text="⊗ Отклонить", callback_data=f"nft_no:{owner_id}:{offer_id}"),
        InlineKeyboardButton(text="✓ Принять", callback_data=f"nft_yes:{offer_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


DECLINED_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="❌ Предложение отклонено", callback_data="nft_done")]]
)
EXPIRED_MARKUP = InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="⌛ Предложение истекло", callback_data="nft_expired")]]
)


PRANK_ALERT = "Ты попался на пранк, это все была шутка 😂😂"
SOLD_MARKUP_TMPL = lambda offer_id: InlineKeyboardMarkup(
    inline_keyboard=[[InlineKeyboardButton(text="Передать NFT", callback_data=f"nft_send:{offer_id}")]]
)


def _offer_row(offer_id: int):
    conn = db()
    try:
        return conn.execute("SELECT * FROM nft_offers WHERE id = ?", (offer_id,)).fetchone()
    finally:
        conn.close()


def _offer_gift_link(row) -> str:
    m = re.search(r'<a href="[^"]+">.+?</a>', row["text"])
    return m.group(0) if m else html_lib.escape(row["gift_url"])


@dp.callback_query(F.data.startswith("nft_yes"))
async def nft_yes(call: CallbackQuery):
    parts = (call.data or "").split(":")
    row = _offer_row(int(parts[1])) if len(parts) > 1 and parts[1].isdigit() else None
    if not row or not row["message_id"]:
        await call.answer("Это шутка 😂", show_alert=True)  # старые сообщения
        return
    if row["status"] != "active":
        await call.answer()
        return
    await call.answer()
    if not set_offer_status(row["id"], "accepted", only_if_active=True):
        return
    try:
        await bot.edit_message_text(
            text=f"🎁 Подарок: {_offer_gift_link(row)} успешно продан!",
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            business_connection_id=row["connection_id"],
            parse_mode="HTML",
            reply_markup=SOLD_MARKUP_TMPL(row["id"]),
            link_preview_options=LinkPreviewOptions(
                url=row["gift_url"], prefer_large_media=True, show_above_text=True
            ),
        )
    except Exception:
        logging.exception("Не удалось изменить сообщение оффера")


@dp.callback_query(F.data.startswith("nft_send:"))
async def nft_send(call: CallbackQuery):
    await call.answer(PRANK_ALERT, show_alert=True)
    try:
        row = _offer_row(int(call.data.split(":", 1)[1]))
    except ValueError:
        return
    if not row or not row["message_id"] or row["status"] == "joked":
        return
    set_offer_status(row["id"], "joked")
    try:
        await bot.edit_message_text(
            text=(
                f"🎁 Подарок: {_offer_gift_link(row)} успешно продан!\n\n"
                "😂 Это был пранк, ничего не продано и ничего передавать не нужно."
            ),
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            business_connection_id=row["connection_id"],
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
            link_preview_options=LinkPreviewOptions(
                url=row["gift_url"], prefer_large_media=True, show_above_text=True
            ),
        )
    except Exception:
        logging.exception("Не удалось раскрыть пранк в сообщении")


@dp.callback_query(F.data == "nft_time")
async def nft_time(call: CallbackQuery):
    await call.answer("Предложение действует 24 часа")


def set_offer_status(offer_id: int, status: str, only_if_active: bool = False) -> bool:
    conn = db()
    try:
        with conn:
            sql = "UPDATE nft_offers SET status = ? WHERE id = ?"
            if only_if_active:
                sql += " AND status = 'active'"
            cur = conn.execute(sql, (status, offer_id))
            return cur.rowcount > 0
    finally:
        conn.close()


async def edit_offer_markup(row, markup: InlineKeyboardMarkup) -> None:
    """Меняем ТОЛЬКО кнопки: так у сообщения не появляется пометка «изменено»."""
    await bot.edit_message_reply_markup(
        chat_id=row["chat_id"],
        message_id=row["message_id"],
        business_connection_id=row["connection_id"],
        reply_markup=markup,
    )


@dp.callback_query(F.data.startswith("nft_no"))
async def nft_no(call: CallbackQuery):
    parts = (call.data or "").split(":")
    try:
        owner_id = int(parts[1])
        offer_id = int(parts[2])
    except (IndexError, ValueError):
        await call.answer("Предложение отклонено ❌", show_alert=True)
        return

    conn = db()
    try:
        row = conn.execute("SELECT * FROM nft_offers WHERE id = ?", (offer_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row["message_id"]:
        await call.answer("Предложение отклонено ❌", show_alert=True)
        return
    if row["status"] != "active":
        await call.answer(
            "Предложение истекло ⌛" if row["status"] == "expired" else "Предложение уже отклонено ❌"
        )
        return

    await call.answer("Предложение отклонено ❌", show_alert=True)
    if not set_offer_status(offer_id, "declined", only_if_active=True):
        return

    try:
        await edit_offer_markup(row, DECLINED_MARKUP)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            logging.exception("Не удалось обновить кнопки оффера")
    except Exception:
        logging.exception("Не удалось обновить кнопки оффера")

    # и отдельно пишем владельцу в личку с ботом
    if call.from_user.id != owner_id:
        u = call.from_user
        who = f"@{u.username}" if u.username else html_lib.escape(u.full_name or "Пользователь")
        try:
            await bot.send_message(
                owner_id, f"❌ {who} отклонил(а) ваше предложение", parse_mode="HTML"
            )
        except Exception:
            logging.exception("Не удалось уведомить владельца об отклонении")


@dp.callback_query(F.data == "nft_expired")
async def nft_expired(call: CallbackQuery):
    await call.answer("Предложение истекло ⌛")


async def nft_timer_loop():
    """Раз в минуту обновляет таймер на кнопке; по истечении 24ч гасит кнопки."""
    while True:
        await asyncio.sleep(60)
        try:
            conn = db()
            try:
                rows = conn.execute(
                    "SELECT * FROM nft_offers WHERE status = 'active' "
                    "AND message_id IS NOT NULL AND created_at IS NOT NULL"
                ).fetchall()
            finally:
                conn.close()

            now = int(time.time())
            for row in rows:
                expired = now >= offer_deadline(row["created_at"])
                try:
                    if expired:
                        markup = EXPIRED_MARKUP
                    else:
                        owner_id = await get_connection_owner(row["connection_id"])
                        if owner_id is None:
                            set_offer_status(row["id"], "dead")
                            continue
                        markup = nft_joke_keyboard(owner_id, row["id"], row["created_at"])
                    await edit_offer_markup(row, markup)
                    if expired:
                        set_offer_status(row["id"], "expired")
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramBadRequest as e:
                    if "not modified" in str(e).lower():
                        if expired:
                            set_offer_status(row["id"], "expired")
                    else:  # сообщение удалили / чат недоступен - больше не трогаем
                        set_offer_status(row["id"], "dead")
                except TelegramForbiddenError:
                    set_offer_status(row["id"], "dead")
                except Exception:
                    logging.exception("Ошибка обновления таймера оффера")
                await asyncio.sleep(0.5)
        except Exception:
            logging.exception("Ошибка в цикле таймера офферов")


@dp.callback_query(F.data == "nft_done")
async def nft_done(call: CallbackQuery):
    await call.answer("Предложение уже отклонено ❌")


@dp.business_message(Command("nft"))
async def nft_command(message: Message, command: CommandObject):
    # реагируем только на команды владельца аккаунта, а не собеседника
    owner_id = await get_connection_owner(message.business_connection_id)
    if owner_id is None or message.from_user.id != owner_id:
        return

    if not has_access(owner_id):
        try:
            await bot.send_message(
                owner_id,
                "Чтобы пользоваться /nft, нужен доступ (или срок подписки закончился). "
                "Отправьте /dostbot",
            )
        except Exception:
            pass
        return

    parsed = parse_offer(command.args or "")
    if not parsed:
        await bot.send_message(
            owner_id,
            "Не понял команду. Формат:\n/nft ССЫЛКА_НА_НФТ ЦЕНА ВАЛЮТА\n\n"
            "Примеры:\n/nft https://t.me/nft/DurovsCap-1234 1000 stars\n"
            "/nft https://t.me/nft/DurovsCap-1234 100 gram\n\nВалюты: stars/gram",
        )
        return

    slug, price, cur = parsed
    _, title = await get_gift_info(slug)
    gift_url = f"https://t.me/nft/{slug}"
    user = message.from_user
    who = html_lib.escape(user.username or user.full_name or "Пользователь")  # без @, обычным жирным текстом
    created = int(time.time())
    text = (
        f"<b>{who}</b> предлагает вам цену <b>{price} {cur}</b> за коллекционный подарок "
        f'<a href="{gift_url}">{html_lib.escape(title)}</a>\n\n'
        f"Предложение действует ещё 23ч {random.randint(40, 59)}м."
    )

    conn = db()
    try:
        with conn:
            cur_ = conn.execute(
                "INSERT INTO nft_offers (connection_id, chat_id, text, gift_url, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (message.business_connection_id, message.chat.id, text, gift_url, created),
            )
            offer_id = cur_.lastrowid
    finally:
        conn.close()

    try:
        # обычная карточка Telegram для ссылки t.me/nft/... (картинка подарка + кнопка «Показать подарок»)
        sent = await bot.send_message(
            chat_id=message.chat.id,
            text=text,
            parse_mode="HTML",
            business_connection_id=message.business_connection_id,
            reply_markup=nft_joke_keyboard(owner_id, offer_id),
            link_preview_options=LinkPreviewOptions(
                url=gift_url,
                prefer_large_media=True,
                show_above_text=True,
            ),
        )
    except Exception as e:
        logging.exception("Не удалось отправить оффер")
        await bot.send_message(
            owner_id,
            "Не получилось отправить сообщение. Проверьте ссылку и права бота.\n\n"
            f"Причина от Telegram:\n{str(e)[:500]}",
            parse_mode=None,
        )
        return

    conn = db()
    try:
        with conn:
            conn.execute("UPDATE nft_offers SET message_id = ? WHERE id = ?", (sent.message_id, offer_id))
    finally:
        conn.close()

    try:  # убираем саму команду из чата, чтобы осталась только карточка (если у бота есть право)
        await bot.delete_business_messages(
            business_connection_id=message.business_connection_id,
            message_ids=[message.message_id],
        )
    except Exception:
        pass


async def setup_commands():
    """Меню команд: обычным людям - только общие, тебе - ещё /users и /myid."""
    public = [
        BotCommand(command="start", description="Начать"),
        BotCommand(command="help", description="Инструкция"),
        BotCommand(command="dostbot", description="Доступ к боту"),
        BotCommand(command="status", description="Мой доступ"),
        BotCommand(command="support", description="Написать в поддержку"),
    ]
    await bot.set_my_commands(public, scope=BotCommandScopeDefault())
    if ADMIN_ID:
        admin = public + [
            BotCommand(command="users", description="Люди купившие подписку"),
            BotCommand(command="allusers", description="Все, кто запускал бота"),
            BotCommand(command="stats", description="Выручка и статистика"),
            BotCommand(command="grant", description="Выдать доступ: ID тариф"),
            BotCommand(command="revoke", description="Забрать доступ: ID"),
            BotCommand(command="payments", description="Платежи человека: ID"),
            BotCommand(command="refund", description="Вернуть звёзды: номер платежа"),
            BotCommand(command="broadcast", description="Рассылка всем"),
            BotCommand(command="reply", description="Ответить человеку: ID текст"),
            BotCommand(command="myid", description="Мой айди"),
        ]
        await bot.set_my_commands(admin, scope=BotCommandScopeChat(chat_id=ADMIN_ID))


async def main():
    init_db()
    await setup_commands()
    tasks = [
        asyncio.create_task(reminders_loop()),
        asyncio.create_task(gram_loop()),
    ]
    try:
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()


if __name__ == "__main__":
    asyncio.run(main())
