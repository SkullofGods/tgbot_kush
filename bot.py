import json
import logging
import os
from pathlib import Path
from time import time
from urllib.parse import urlparse

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandStart
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, WebAppInfo
from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

from config import BOT_TOKEN, WEB_APP_URL, OWNER_CHAT_ID

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

WEBHOOK_PATH = "/webhook"
HOST = "0.0.0.0"
PORT = int(os.getenv("PORT", "3000"))
WEBAPP_DIR = Path(__file__).parent / "webapp"
MENU = {item["id"]: item for item in json.loads((WEBAPP_DIR / "items.json").read_text(encoding="utf-8"))}

# Базовый URL бота (https://bot-xxx.bothost.tech)
_parsed = urlparse(WEB_APP_URL)
BASE_URL = f"{_parsed.scheme}://{_parsed.netloc}"


def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🍽 Открыть меню", web_app=WebAppInfo(url=WEB_APP_URL))]
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


@dp.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        "Привет! Нажми кнопку ниже, чтобы призвать питание",
        reply_markup=main_keyboard(),
    )


class DeliveryError(Exception):
    pass


async def send_order(data: dict, user_name: str) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list) or not data["items"]:
        raise ValueError("Выбери хотя бы одну позицию.")

    lines = [f"ХОЧУ от {user_name}", "", "Выбрано:"]
    for selection in data["items"]:
        # Older keyboards send the whole item instead of its ID.
        item_id = selection.get("id") if isinstance(selection, dict) else selection
        if type(item_id) is not int or item_id not in MENU:
            raise ValueError("Меню изменилось. Открой его заново.")
        item = MENU[item_id]
        lines.append(f"• {item['title']} — {item['place']}")
    note = data.get("note", "")
    if not isinstance(note, str):
        raise ValueError("Проверь текст комментария.")
    if note.strip():
        lines.extend(["", f"Комментарий: {note.strip()}"])
    text = "\n".join(lines)
    if len(text) > 4096:
        raise ValueError("Сообщение слишком длинное. Сократи комментарий.")

    try:
        await bot.send_message(OWNER_CHAT_ID, text)
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        logger.exception("Telegram rejected the owner notification")
        raise DeliveryError("Бот не смог написать получателю. Проверьте OWNER_CHAT_ID и доступ бота к чату. В личном чате получателю нужно нажать /start.") from exc
    except TelegramAPIError as exc:
        logger.exception("Failed to send owner notification")
        raise DeliveryError("Не удалось подтвердить отправку через Telegram.") from exc


@dp.message(F.web_app_data)
async def handle_web_app_data(message: Message):
    try:
        await send_order(json.loads(message.web_app_data.data), message.from_user.full_name)
    except (ValueError, DeliveryError) as exc:
        await message.answer(str(exc))
        return
    await message.answer("Запрос отправлен")


async def submit_order(request: web.Request) -> web.Response:
    try:
        launch = safe_parse_webapp_init_data(BOT_TOKEN, request.headers.get("X-Telegram-Init-Data", ""))
        if not launch.user or not 0 <= time() - launch.auth_date.timestamp() <= 86400:
            raise ValueError
    except ValueError:
        return web.json_response({"error": "Открой меню заново в Telegram."}, status=401)

    name = " ".join(filter(None, [launch.user.first_name, launch.user.last_name]))
    try:
        await send_order(await request.json(), name)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except DeliveryError as exc:
        return web.json_response({"error": str(exc)}, status=502)
    return web.json_response({"ok": True})


async def health_handler(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "status": "running"})


async def open_menu(request: web.Request) -> web.Response:
    menu_url = request.rel_url.with_path("/webapp/index.html").with_query(request.query)
    raise web.HTTPFound(location=menu_url)


async def on_startup(app: web.Application) -> None:
    webhook_url = f"{BASE_URL}{WEBHOOK_PATH}"
    logger.info(f"Setting webhook: {webhook_url}")
    await bot.set_webhook(webhook_url, allowed_updates=dp.resolve_used_update_types())
    logger.info("Webhook set OK")


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is empty")
    if not WEB_APP_URL:
        raise RuntimeError("WEB_APP_URL is empty")
    if not OWNER_CHAT_ID:
        raise RuntimeError("OWNER_CHAT_ID is empty")

    app = web.Application()

    # Health check
    app.router.add_get("/health", health_handler)
    app.router.add_post("/api/orders", submit_order)

    # Mini App — статические файлы
    for path in ("/", "/webapp", "/webapp/"):
        app.router.add_get(path, open_menu)
    app.router.add_static("/webapp", path=WEBAPP_DIR)

    # Telegram webhook
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    app.on_startup.append(on_startup)

    logger.info(f"Starting server on {HOST}:{PORT}")
    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
