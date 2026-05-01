import logging
import datetime
import asyncio
import json
import os
import gspread
from oauth2client.service_account import ServiceAccountCredentials

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, ReplyKeyboardRemove
from aiogram.utils.keyboard import ReplyKeyboardBuilder

# --- НАЛАШТУВАННЯ ---
API_TOKEN = os.getenv('API_TOKEN')
SHEET_NAME = os.getenv('SHEET_NAME', 'Budget')

# Час роботи перед автоматичним завершенням (у секундах).
# GitHub Actions вбиває job через 6 годин (21600с), завершуємось раніше.
RUN_DURATION_SECONDS = int(os.getenv('RUN_DURATION_SECONDS', 5 * 3600 + 50 * 60))  # 5ч 50хв

if not API_TOKEN:
    raise ValueError("API_TOKEN не задан! Проверь GitHub Secrets.")

google_creds_json = os.getenv('GOOGLE_CREDS')
if not google_creds_json:
    raise ValueError("GOOGLE_CREDS не задан! Проверь GitHub Secrets.")

scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds_dict = json.loads(google_creds_json)


def get_sheet():
    """Створює нове підключення до Google Sheets. Викликаємо при кожному запису,
    щоб не тримати протухле з'єднання при довгій роботі."""
    creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
    client = gspread.authorize(creds)
    return client.open(SHEET_NAME).sheet1


dp = Dispatcher()


class Expense(StatesGroup):
    amount = State()
    category = State()
    comment = State()


categories = [
    "🛒 Продукти", "🏠 Дім", "🚗 Авто", "☕️ Ресторани",
    "🐾 Тварини", "🧼 Побутові речі", "👩‍💻 Особисті Саша",
    "👨‍💻 Особисті Льоша", "🎨 Хобі", "✈️ Подорожі",
    "💼 Бізнес", "💳 Борги", "📈 Інвестиції", "🎁 Інше"
]

builder = ReplyKeyboardBuilder()
for cat in categories:
    builder.add(KeyboardButton(text=cat))
builder.adjust(2)
kb_categories = builder.as_markup(resize_keyboard=True, one_time_keyboard=True)


# --- ДОПОМІЖНА ФУНКЦІЯ ЗАПИСУ ---
async def save_expense(message: types.Message, state: FSMContext, amount: str, category: str, comment: str):
    date = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    user_name = message.from_user.full_name

    try:
        logging.info(f"Запис: {date} | {user_name} | {amount} | {category} | {comment}")
        # Свіже підключення для кожного запису
        sheet = await asyncio.to_thread(get_sheet)
        await asyncio.to_thread(sheet.append_row, [date, user_name, amount, category, comment])
        logging.info("УСПІХ! Рядок додано.")

        text = (f"✅ Записано!\n"
                f"💰 Сума: {amount} грн\n"
                f"📂 Категорія: {category}\n"
                f"📝 Коментар: {comment if comment else '-'}")
        await message.answer(text, reply_markup=ReplyKeyboardRemove())
    except Exception as e:
        logging.error(f"ПОМИЛКА GOOGLE SHEETS: {e}")
        await message.answer(f"❌ Помилка Google Sheets: {e}", reply_markup=ReplyKeyboardRemove())

    await state.clear()
    await message.answer("Чекаю на нову суму (можна з текстом, наприклад: 150 кава)...")
    await state.set_state(Expense.amount)


# --- ЛОГІКА БОТА ---
@dp.message(Command("start", "cancel"))
async def start(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "Введіть суму витрати (можна з коментарем, наприклад: 200 таксі):",
        reply_markup=ReplyKeyboardRemove()
    )
    await state.set_state(Expense.amount)


@dp.message(Expense.amount)
async def process_amount(message: types.Message, state: FSMContext):
    text = message.text.strip()
    parts = text.split(maxsplit=1)
    clean_amount = ''.join(filter(str.isdigit, parts[0]))

    if not clean_amount:
        return await message.answer("Будь ласка, почніть із суми (наприклад, '500' або '500 продукти'):")

    comment = parts[1] if len(parts) > 1 else ""
    await state.update_data(amount=clean_amount, comment=comment)

    comment_text = f"📝 Коментар: {comment}\n" if comment else ""
    await message.answer(
        f"💰 Сума: {clean_amount} грн.\n{comment_text}Оберіть категорію:",
        reply_markup=kb_categories
    )
    await state.set_state(Expense.category)


@dp.message(Expense.category)
async def process_category(message: types.Message, state: FSMContext):
    if message.text not in categories:
        return await message.answer("Будь ласка, оберіть категорію за допомогою кнопок:", reply_markup=kb_categories)

    category = message.text
    user_data = await state.get_data()
    amount = user_data['amount']
    comment = user_data.get('comment', '')

    if comment:
        await save_expense(message, state, amount, category, comment)
    else:
        await state.update_data(category=category)
        await message.answer("Напишіть коментар (або /skip):", reply_markup=ReplyKeyboardRemove())
        await state.set_state(Expense.comment)


@dp.message(Expense.comment)
async def process_comment(message: types.Message, state: FSMContext):
    comment = "" if message.text == "/skip" else (message.text or "")
    user_data = await state.get_data()
    await save_expense(message, state, user_data['amount'], user_data['category'], comment)


async def shutdown_after_timeout(bot: Bot):
    """Чекаємо RUN_DURATION_SECONDS і коректно зупиняємо polling."""
    await asyncio.sleep(RUN_DURATION_SECONDS)
    logging.info(f"Час вийшов ({RUN_DURATION_SECONDS}с). Зупиняю polling...")
    await dp.stop_polling()


async def main():
    bot = Bot(token=API_TOKEN)
    logging.info(f"Бот запущений. Працюватиме {RUN_DURATION_SECONDS} секунд.")

    # Запускаємо таймер автозавершення паралельно з polling
    timeout_task = asyncio.create_task(shutdown_after_timeout(bot))

    try:
        await dp.start_polling(bot, handle_signals=False)
    finally:
        timeout_task.cancel()
        await bot.session.close()
        logging.info("Бот зупинено коректно.")


if __name__ == '__main__':
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s | %(levelname)s | %(message)s'
    )
    asyncio.run(main())
