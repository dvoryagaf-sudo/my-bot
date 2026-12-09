import asyncio
import html as html_lib
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone

import aiohttp
from aiogram import Bot, Dispatcher, F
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
    Message,
    PreCheckoutQuery,
)

# ===== НАСТРОЙКИ =====
BOT_TOKEN = "9148669194:AAFuQ2ofEddQAfb1M_JMPjDgE0I3mhRTnPw"
GRAM_WALLET = "UQCCM5BMWyBPnk_5hABMSDEiH68Zp3QrWL0N6-dYoeqZdc-g"  # кошелёк для приёма Gram
GRAM_AMOUNT = 1 * 10**9  # ровно 1 Gram (9 знаков после запятой)
STARS_PRICE = 75
DB_PATH = "bot.db"
ADMIN_ID = 8763736944  # твой Telegram id
TONCENTER_API_KEY = os.getenv("TONCENTER_API_KEY")  # необязательно, но снимает лимиты
# =====================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


# ===== БАЗА ДАННЫХ =====
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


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
                CREATE TABLE IF NOT EXISTS business_connections (
                    connection_id TEXT PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    is_enabled INTEGER NOT NULL DEFAULT 1
                );
                """
            )
    finally:
        conn.close()


def has_access(user_id: int) -> bool:
    conn = db()
    try:
        row = conn.execute(
            "SELECT has_access FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["has_access"])
    finally:
        conn.close()


def grant_access(user, method: str, amount: int, tx_id: str) -> bool:
    """Сохраняет платёж и выдаёт доступ. False, если этот платёж уже был записан."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = db()
    try:
        with conn:
            try:
                conn.execute(
                    "INSERT INTO payments (user_id, method, amount, tx_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user.id, method, amount, tx_id, now),
                )
            except sqlite3.IntegrityError:
                return False
            conn.execute(
                """
                INSERT INTO users (user_id, username, full_name, has_access, access_since)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username = excluded.username,
                    full_name = excluded.full_name,
                    has_access = 1,
                    access_since = COALESCE(users.access_since, excluded.access_since)
                """,
                (user.id, user.username, user.full_name, now),
            )
        return True
    finally:
        conn.close()


# ===== ТЕКСТЫ И КЛАВИАТУРЫ =====
def pay_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"⭐ {STARS_PRICE} звёзд", callback_data="pay_stars")],
            [InlineKeyboardButton(text="💎 1 Gram", callback_data="pay_gram")],
        ]
    )


START_TEXT = (
    "<b>Как начать пользоваться ботом:</b>\n"
    "Отправь /dostbot - и доступ будет выдан автоматически\n\n"
    "<b>Как отправить фото подарка в чат:</b>\n\n"
    "Подключи бота в Telegram: Настройки → Telegram для бизнеса → Чат-боты.\n"
    "Затем в чате с нужным человеком отправь команду:\n\n"
    "<code>/nft ССЫЛКА_НА_НФТ</code>\n\n"
    "<b>Пример:</b>\n"
    "<code>/nft https://t.me/nft/DurovsCap-1234</code>"
)


# ===== КОМАНДЫ =====
@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(START_TEXT, parse_mode="HTML")


@dp.message(Command("dostbot"))
async def dostbot(message: Message):
    if has_access(message.from_user.id):
        await message.answer("У вас уже есть доступ ✅")
        return
    await message.answer(
        "Для продолжения нужно оплатить подписку",
        reply_markup=pay_keyboard(),
    )


@dp.message(Command("status"))
async def status(message: Message):
    if has_access(message.from_user.id):
        await message.answer("Доступ активен ✅")
    else:
        await message.answer("Доступа нет. Отправьте /dostbot, чтобы оплатить.")


# ===== ОПЛАТА ЗВЁЗДАМИ (Telegram Stars) =====
@dp.callback_query(F.data == "pay_stars")
async def pay_stars(call: CallbackQuery):
    await call.answer()
    if has_access(call.from_user.id):
        await call.message.answer("У вас уже есть доступ ✅")
        return
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title="Подписка",
        description="Доступ к боту",
        payload="subscription_stars",
        currency="XTR",
        prices=[LabeledPrice(label="Подписка", amount=STARS_PRICE)],
        provider_token="",
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    if has_access(query.from_user.id):
        await query.answer(ok=False, error_message="У вас уже есть доступ ✅")
        return
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def paid(message: Message):
    payment = message.successful_payment
    if payment.invoice_payload != "subscription_stars":
        return
    grant_access(
        message.from_user,
        method="stars",
        amount=payment.total_amount,
        tx_id=f"stars:{payment.telegram_payment_charge_id}",
    )
    await message.answer("Оплата прошла, доступ выдан! ✅")


# ===== ОПЛАТА GRAM =====
def wallet_link(base: str, user_id: int) -> str:
    """Ссылка на кошелёк с подставленным адресом, суммой 1 Gram и комментарием."""
    return (
        f"{base}/transfer/{GRAM_WALLET}"
        f"?amount={GRAM_AMOUNT}"
        f"&text={user_id}"
    )


async def find_gram_payment(user_id: int) -> str | None:
    """Ищет входящий перевод >= 1 Gram с комментарием = user_id. Возвращает хэш транзакции."""
    headers = {"X-API-Key": TONCENTER_API_KEY} if TONCENTER_API_KEY else {}
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(
            "https://toncenter.com/api/v2/getTransactions",
            params={"address": GRAM_WALLET, "limit": 50},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            data = await resp.json()

    for tx in data.get("result", []):
        in_msg = tx.get("in_msg") or {}
        comment = (in_msg.get("message") or "").strip()
        value = int(in_msg.get("value") or 0)
        if comment == str(user_id) and value >= GRAM_AMOUNT:
            return tx["transaction_id"]["hash"]
    return None


@dp.callback_query(F.data == "pay_gram")
async def pay_gram(call: CallbackQuery):
    await call.answer()
    uid = call.from_user.id
    if has_access(uid):
        await call.message.answer("У вас уже есть доступ ✅")
        return
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Tonkeeper", url=wallet_link("https://app.tonkeeper.com", uid))],
            [InlineKeyboardButton(text="Tonhub", url=wallet_link("https://tonhub.com", uid))],
            [InlineKeyboardButton(text="MyTonWallet", url=wallet_link("https://connect.mytonwallet.org", uid))],
            [InlineKeyboardButton(text="✅ Я оплатил", callback_data="check_gram")],
        ]
    )
    await call.message.answer(
        "Выберите кошелёк для оплаты 1 Gram 👇\n"
        "Сумма и адрес уже подставлены. После перевода нажмите «Я оплатил».\n\n"
        "Если кошелька нет в списке, переведите вручную:\n"
        f"Адрес: <code>{GRAM_WALLET}</code>\n"
        "Сумма: <b>1 Gram</b>\n"
        f"Комментарий: <code>{uid}</code> (обязательно!)",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


@dp.callback_query(F.data == "check_gram")
async def check_gram(call: CallbackQuery):
    uid = call.from_user.id
    if has_access(uid):
        await call.answer("У вас уже есть доступ ✅", show_alert=True)
        return
    try:
        tx_hash = await find_gram_payment(uid)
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

    grant_access(call.from_user, method="gram", amount=GRAM_AMOUNT, tx_id=f"gram:{tx_hash}")
    await call.answer()
    await call.message.answer("Оплата получена, доступ выдан! ✅")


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
            SELECT u.user_id, u.username, u.full_name, u.access_since,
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

    lines = []
    for i, r in enumerate(rows, 1):
        uname = f"@{r['username']}" if r["username"] else "без username"
        when = (r["access_since"] or "")[:16].replace("T", " ")
        lines.append(f"{i}. {r['full_name']} ({uname})\n   id: {r['user_id']} | {r['method']} | {when} UTC")

    await message.answer(f"Купили подписку: {len(rows)}")
    chunk = ""
    for line in lines:  # Telegram не принимает сообщения длиннее 4096 символов
        if len(chunk) + len(line) > 3500:
            await message.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    if chunk:
        await message.answer(chunk)


# ===== TELEGRAM BUSINESS: /nft =====
NFT_RE = re.compile(r"https?://t\.me/nft/([A-Za-z0-9_]+-\d+)")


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


async def get_gift_image_url(slug: str) -> str:
    """Берёт картинку подарка со страницы t.me/nft/..., запасной вариант - fragment."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"https://t.me/nft/{slug}",
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                page = await resp.text()
        m = re.search(r'<meta property="og:image" content="([^"]+)"', page)
        if m:
            return html_lib.unescape(m.group(1))
    except Exception:
        logging.exception("Не удалось загрузить страницу подарка")
    return f"https://nft.fragment.com/gift/{slug.lower()}.large.jpg"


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


@dp.business_message(Command("nft"))
async def nft_command(message: Message, command: CommandObject):
    # реагируем только на команды владельца аккаунта, а не собеседника
    owner_id = await get_connection_owner(message.business_connection_id)
    if owner_id is None or message.from_user.id != owner_id:
        return

    if not has_access(owner_id):
        try:
            await bot.send_message(
                owner_id, "Чтобы пользоваться /nft, нужен доступ. Отправьте /dostbot"
            )
        except Exception:
            pass
        return

    m = NFT_RE.search(command.args or "")
    if not m:
        await bot.send_message(
            owner_id,
            "Не понял ссылку. Пример:\n/nft https://t.me/nft/DurovsCap-1234",
        )
        return

    slug = m.group(1)
    name, _, number = slug.rpartition("-")
    photo_url = await get_gift_image_url(slug)
    try:
        await bot.send_photo(
            chat_id=message.chat.id,
            photo=photo_url,
            caption=f"🎁 {name} #{number}\nhttps://t.me/nft/{slug}",
            business_connection_id=message.business_connection_id,
        )
    except Exception:
        logging.exception("Не удалось отправить фото подарка")
        await bot.send_message(
            owner_id, "Не получилось отправить фото. Проверьте ссылку и права бота."
        )


async def setup_commands():
    """Меню команд: обычным людям - только общие, тебе - ещё /users и /myid."""
    public = [
        BotCommand(command="start", description="Начать"),
        BotCommand(command="dostbot", description="Доступ к боту"),
        BotCommand(command="status", description="Мой доступ"),
    ]
    await bot.set_my_commands(public, scope=BotCommandScopeDefault())
    if ADMIN_ID:
        admin = public + [
            BotCommand(command="users", description="Люди купившие подписку"),
            BotCommand(command="myid", description="Мой айди"),
        ]
        await bot.set_my_commands(admin, scope=BotCommandScopeChat(chat_id=ADMIN_ID))


async def main():
    init_db()
    await setup_commands()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
