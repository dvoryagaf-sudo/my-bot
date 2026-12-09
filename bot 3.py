import asyncio
import logging

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

# ===== НАСТРОЙКИ =====
BOT_TOKEN = "9148669194:AAFuQ2ofEddQAfb1M_JMPjDgE0I3mhRTnPw"
GRAMM_WALLET = "UQCCM5BMWyBPnk_5hABMSDEiH68Zp3QrWL0N6-dYoeqZdc-g"  # твой кошелёк для приёма GRAM
GRAMM_AMOUNT = 1 * 10**9  # ровно 1 GRAM (у GRAM 9 знаков после запятой)
STARS_PRICE = 75
# =====================

logging.basicConfig(level=logging.INFO)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


def pay_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"⭐ {STARS_PRICE} звёзд", callback_data="pay_stars")],
            [InlineKeyboardButton(text="💎 1 GRAMM", callback_data="pay_gramm")],
        ]
    )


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
    "Команду нужно отправлять через бизнес-аккаунт Telegram в чате с продавцом."
)


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer(START_TEXT, parse_mode="HTML")


@dp.message(Command("dostbot"))
async def dostbot(message: Message):
    await message.answer(
        "Для продолжения нужно оплатить подписку",
        reply_markup=pay_keyboard(),
    )


# --- Оплата звёздами (Telegram Stars) ---
@dp.callback_query(F.data == "pay_stars")
async def pay_stars(call: CallbackQuery):
    await call.answer()
    await bot.send_invoice(
        chat_id=call.from_user.id,
        title="Подписка",
        description="Доступ к боту",
        payload="subscription_stars",
        currency="XTR",          # XTR = Telegram Stars
        prices=[LabeledPrice(label="Подписка", amount=STARS_PRICE)],
        provider_token="",       # для Stars токен провайдера пустой
    )


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    await query.answer(ok=True)


@dp.message(F.successful_payment)
async def paid(message: Message):
    # Здесь выдавай доступ / сохраняй пользователя в базу
    await message.answer("Оплата прошла, спасибо! ✅")


# --- Оплата GRAMM ---
def wallet_link(base: str, user_id: int) -> str:
    """Ссылка на кошелёк с уже подставленным адресом, суммой 1 GRAMM и комментарием."""
    return (
        f"{base}/transfer/{GRAMM_WALLET}"
        f"?amount={GRAMM_AMOUNT}"
        f"&text={user_id}"
    )


@dp.callback_query(F.data == "pay_gramm")
async def pay_gramm(call: CallbackQuery):
    await call.answer()
    uid = call.from_user.id
    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Tonkeeper", url=wallet_link("https://app.tonkeeper.com", uid))],
            [InlineKeyboardButton(text="Tonhub", url=wallet_link("https://tonhub.com", uid))],
            [InlineKeyboardButton(text="MyTonWallet", url=wallet_link("https://connect.mytonwallet.org", uid))],
        ]
    )
    await call.message.answer(
        "Выберите кошелёк для оплаты 1 GRAMM 👇\n"
        "Сумма и адрес уже подставлены.\n\n"
        "Если кошелька нет в списке, переведите вручную:\n"
        f"Адрес: <code>{GRAMM_WALLET}</code>\n"
        "Сумма: <b>1 GRAMM</b>\n"
        f"Комментарий: <code>{uid}</code>",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())