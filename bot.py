import os
import json
import logging
import tempfile
from datetime import datetime

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    ContextTypes,
)
import openai
import gspread
from google.oauth2.service_account import Credentials

# ─────────────────────────────────────────────
# Логирование
# ─────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Конфигурация из переменных окружения
# ─────────────────────────────────────────────
TELEGRAM_TOKEN    = os.environ["TELEGRAM_BOT_TOKEN"]
OPENAI_API_KEY    = os.environ["OPENAI_API_KEY"]
GOOGLE_SHEETS_ID  = os.environ["GOOGLE_SHEETS_ID"]
GOOGLE_CREDS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]  # весь JSON одной строкой

openai_client = openai.OpenAI(api_key=OPENAI_API_KEY)

# ─────────────────────────────────────────────
# Категории из таблицы
# ─────────────────────────────────────────────
CATEGORIES = {
    "Расходы":    ["Еда", "Личная жизнь", "Транспорт", "Домашние расходы",
                   "Одежда", "Уход и красота", "Здоровье", "Образование",
                   "Подарки", "Домашние животные", "Саморазвитие"],
    "Доходы":     ["Зарплата", "Бизнес", "Подработка", "Дивиденды",
                   "Процент по вкладам"],
    "Счета":      ["Интернет", "Электричество", "Вода", "Мобильная связь",
                   "Газ", "Отопление"],
    "Долги":      ["Кредитка", "Ипотека", "Автокредит"],
    "Сбережения": ["Путешествие", "Свадьба", "Машина", "Акции", "Криптовалюта"],
}

EMOJI = {
    "Расходы":    "💸",
    "Доходы":     "💰",
    "Счета":      "📄",
    "Долги":      "💳",
    "Сбережения": "🏦",
}


# ─────────────────────────────────────────────
# Google Sheets
# ─────────────────────────────────────────────
def get_sheet():
    creds_dict = json.loads(GOOGLE_CREDS_JSON)
    creds = Credentials.from_service_account_info(
        creds_dict,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(GOOGLE_SHEETS_ID)
    return spreadsheet.worksheet("Финансы")


def write_transaction(transaction: dict):
    sheet = get_sheet()

    # Ищем заголовок таблицы транзакций по ячейке "ДАТА"
    date_cell = sheet.find("ДАТА")
    if date_cell is None:
        raise ValueError("Не нашёл ячейку 'ДАТА' на листе 'Финансы'.")

    header_row = date_cell.row
    header_values = sheet.row_values(header_row)

    # Карта: название → номер колонки (1-based)
    col_map = {}
    for idx, val in enumerate(header_values, start=1):
        clean = val.strip()
        if clean in ("ДАТА", "ОПЕРАЦИЯ", "КАТЕГОРИЯ", "СУММА", "ОПИСАНИЕ"):
            col_map[clean] = idx

    missing = {"ДАТА", "ОПЕРАЦИЯ", "КАТЕГОРИЯ", "СУММА", "ОПИСАНИЕ"} - col_map.keys()
    if missing:
        raise ValueError(f"Не нашёл колонки: {missing}")

    # Первая пустая строка после заголовка
    date_col_vals = sheet.col_values(col_map["ДАТА"])
    first_empty = len(date_col_vals) + 1
    for i in range(header_row, len(date_col_vals)):
        if not date_col_vals[i]:
            first_empty = i + 1
            break

    # Батч-запись пяти ячеек
    today = datetime.now().strftime("%d.%m.%Y")
    cells = [
        gspread.Cell(first_empty, col_map["ДАТА"],      today),
        gspread.Cell(first_empty, col_map["ОПЕРАЦИЯ"],  transaction["type"]),
        gspread.Cell(first_empty, col_map["КАТЕГОРИЯ"], transaction["category"]),
        gspread.Cell(first_empty, col_map["СУММА"],     transaction["amount"]),
        gspread.Cell(first_empty, col_map["ОПИСАНИЕ"],  transaction["description"]),
    ]
    sheet.update_cells(cells)
    logger.info("Записал строку %d: %s", first_empty, transaction)


# ─────────────────────────────────────────────
# Whisper: расшифровка голоса
# ─────────────────────────────────────────────
def transcribe_voice(file_path: str) -> str:
    with open(file_path, "rb") as audio:
        response = openai_client.audio.transcriptions.create(
            model="whisper-1",
            file=audio,
            language="ru",
        )
    return response.text.strip()


# ─────────────────────────────────────────────
# GPT: парсинг транзакции
# ─────────────────────────────────────────────
def parse_transaction(text: str) -> dict:
    categories_block = "\n".join(
        f"  Тип «{t}»: {', '.join(cats)}"
        for t, cats in CATEGORIES.items()
    )
    system_prompt = f"""Ты — помощник для ведения личного бюджета.
Из сообщения пользователя извлеки данные о финансовой транзакции.

Доступные типы и категории:
{categories_block}

Верни строго JSON (без markdown) в формате:
{{
  "type": "тип из списка",
  "category": "категория из списка",
  "amount": числовое_значение_без_знака,
  "description": "краткое описание 2-4 слова"
}}

Правила:
- amount всегда положительное число
- Если тип не указан: трата/покупка = Расходы, получил/заработал = Доходы, счёт/услуга = Счета, долг/кредит = Долги, откладываю/инвестирую = Сбережения
- description по-русски, без суммы, 2-4 слова"""

    response = openai_client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": text},
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    data = json.loads(response.choices[0].message.content)
    data["amount"] = float(data["amount"])
    return data


# ─────────────────────────────────────────────
# Handlers
# ─────────────────────────────────────────────
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 Привет! Я бот-бухгалтер.\n\n"
        "Напиши или надиктуй голосом:\n\n"
        "• «Кофе 350»\n"
        "• «Продукты 3200»\n"
        "• «Зарплата 150000»\n"
        "• «Заплатил за интернет 590»\n"
        "• «Отложил на отпуск 10000»\n\n"
        "Всё запишу в таблицу 🎯\n\n"
        "/help — список категорий"
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["📋 *Доступные категории:*\n"]
    for t, cats in CATEGORIES.items():
        lines.append(f"*{t}:* {', '.join(cats)}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🎙 Распознаю голос…")
    voice_file = await context.bot.get_file(update.message.voice.file_id)

    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
        await voice_file.download_to_drive(tmp.name)
        recognized = transcribe_voice(tmp.name)

    await msg.edit_text(
        f"📝 Распознал: _{recognized}_\n⚙️ Записываю…",
        parse_mode="Markdown",
    )
    await _process_and_reply(recognized, msg)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("⚙️ Записываю…")
    await _process_and_reply(update.message.text.strip(), msg)


async def _process_and_reply(text: str, status_msg):
    try:
        t = parse_transaction(text)
        write_transaction(t)
        emoji = EMOJI.get(t["type"], "✅")
        await status_msg.edit_text(
            f"{emoji} *Записал!*\n\n"
            f"Тип: {t['type']}\n"
            f"Категория: {t['category']}\n"
            f"Сумма: {t['amount']:,.0f} ₽\n"
            f"Описание: {t['description']}",
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.exception("Ошибка")
        await status_msg.edit_text(
            f"❌ Ошибка:\n`{exc}`\n\nПопробуй ещё раз.",
            parse_mode="Markdown",
        )


# ─────────────────────────────────────────────
# Запуск
# ─────────────────────────────────────────────
def main():
    logger.info("Запуск бота…")
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help",  cmd_help))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    logger.info("Бот работает. Polling…")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
