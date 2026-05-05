import logging
import datetime
import asyncio
import json
import os
import gspread
from oauth2client.service_account import ServiceAccountCredentials

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import KeyboardButton, ReplyKeyboardRemove
from aiogram.utils.keyboard import ReplyKeyboardBuilder

# --- НАЛАШТУВАННЯ ---
API_TOKEN = os.getenv('API_TOKEN')
SHEET_NAME = os.getenv('SHEET_NAME', 'Budget')

# Список дозволених user_id через кому, наприклад: "123456789,987654321"
# Свій id можна дізнатися через @userinfobot у Telegram.
ALLOWED_USERS_RAW = os.getenv('ALLOWED_USERS', '')
ALLOWED_USERS = {
    int(uid.strip()) for uid in ALLOWED_USERS_RAW.split(',') if uid.strip().isdigit()
}

# Час роботи перед автоматичним завершенням (у секундах).
# GitHub Actions вбиває job через 6 годин (21600с), завершуємось раніше.
RUN_DURATION_SECONDS = int(os.getenv('RUN_DURATION_SECONDS', 5 * 3600 + 50 * 60))  # 5ч 50хв

if not API_TOKEN:
    raise ValueError("API_TOKEN не задан! Проверь GitHub Secrets.")

if not ALLOWED_USERS:
    raise ValueError(
        "ALLOWED_USERS не задан або порожній! "
        "Додай у GitHub Secrets рядок виду '123456789,987654321' зі своїми Telegram ID."
    )

google_creds_json = os.getenv('GOOGLE_CREDS')
if not google_creds_json:
    raise ValueError("GOOGLE_CREDS не задан! Проверь GitHub Secrets.")

scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds_dict = json.loads(google_creds_json)

# Назви місяців українською
MONTHS_UA = {
    1: "Січень", 2: "Лютий", 3: "Березень", 4: "Квітень",
    5: "Травень", 6: "Червень", 7: "Липень", 8: "Серпень",
    9: "Вересень", 10: "Жовтень", 11: "Листопад", 12: "Грудень"
}


def get_sheet_for_current_month():
    """Повертає лист із назвою поточного місяця та року (наприклад, "Травень 2026").
    Якщо такого листа немає — створює його автоматично."""
    now = datetime.datetime.now()
    sheet_title = f"{MONTHS_UA[now.month]} {now.year}"

    creds = ServiceAccountCredentials.from_json_keyfile_dict(creds_dict, scope)
    client = gspread.authorize(creds)
    spreadsheet = client.open(SHEET_NAME)

    existing_titles = [ws.title for ws in spreadsheet.worksheets()]
    if sheet_title not in existing_titles:
        logging.info(f"Створюю новий лист: {sheet_title}")
        worksheet = spreadsheet.add_worksheet(title=sheet_title, rows=1000, cols=10)
        worksheet.append_row(["Дата", "Користувач", "Сума", "Категорія", "Коментар"])
    else:
        worksheet = spreadsheet.worksheet(sheet_title)

    return worksheet


dp = Dispatcher()


class Expense(StatesGroup):
    amount = State()
    category = State()
    comment = State()


categories = [
    "🛒 Їжа", "🏠 Дім", "🚌 Транспорт", "🎉 Тусіці",
    "🐾 Тварини", "👗 Одяг", "👩‍💻 Особисті Саша",
    "👨‍💻 Особисті Льоша", "🎨 Хобі", "✈️ Подорожі",
    "💊 Медицина", "🏋️ Спорт", "💼 Бізнес", "💳 Борги",
    "📈 Інвестиції", "🎁 Інше"
]

builder = ReplyKeyboardBuilder()
for cat in categories:
    builder.add(KeyboardButton(text=cat))
builder.adjust(2)
kb_categories = builder.as_markup(resize_keyboard=True, one_time_keyboard=True)


# --- ФІЛЬТР ДОСТУПУ ---
# Ігноруємо повідомлення від не-білого списку — захист від сторонніх
@dp.message(~F.from_user.id.in_(ALLOWED_USERS))
async def reject_strangers(message: types.Message):
    logging.warning(
        f"Відхилено: {message.from_user.id} ({message.from_user.full_name})"
    )
    # мовчки ігноруємо, щоб не палити бота


# --- ДОПОМІЖНА ФУНКЦІЯ ЗАПИСУ ---
async def save_expense(message: types.Message, state: FSMContext, amount: str, category: str, comment: str):
    date = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    user_name = message.from_user.full_name

    try:
        logging.info(f"Запис: {date} | {user_name} | {amount} | {category} | {comment}")
        sheet = await asyncio.to_thread(get_sheet_for_current_month)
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
async def cmd_start(message: types.Message, state: FSMContext):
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


# --- ВІДНОВЛЕННЯ СТАНУ ПРИ СТАРТІ ---
async def restore_users_state(bot: Bot, dispatcher: Dispatcher):
    """Тихо виставляє всім дозволеним користувачам стан очікування суми —
    як ніби вони щойно натиснули /start. Жодних повідомлень не шлемо,
    щоб не спамити при кожному рестарті по cron."""
    from aiogram.fsm.storage.base import StorageKey
    storage = dispatcher.storage
    bot_info = await bot.get_me()

    for user_id in ALLOWED_USERS:
        try:
            key = StorageKey(bot_id=bot_info.id, chat_id=user_id, user_id=user_id)
            ctx = FSMContext(storage=storage, key=key)
            await ctx.clear()
            await ctx.set_state(Expense.amount)
            logging.info(f"Стан відновлено для користувача {user_id}")
        except Exception as e:
            logging.warning(f"Не вдалося відновити стан для {user_id}: {e}")


async def shutdown_after_timeout():
    """Чекаємо RUN_DURATION_SECONDS і коректно зупиняємо polling."""
    await asyncio.sleep(RUN_DURATION_SECONDS)
    logging.info(f"Час вийшов ({RUN_DURATION_SECONDS}с). Зупиняю polling...")
    await dp.stop_polling()


async def main():
    bot = Bot(token=API_TOKEN)
    logging.info(
        f"Бот запущений. Дозволені користувачі: {ALLOWED_USERS}. "
        f"Працюватиме {RUN_DURATION_SECONDS} секунд."
    )

    # Тихо відновлюємо стан для всіх дозволених юзерів (без сповіщень)
    await restore_users_state(bot, dp)

    # Запускаємо таймер автозавершення паралельно з polling
    timeout_task = asyncio.create_task(shutdown_after_timeout())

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
