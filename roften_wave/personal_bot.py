from __future__ import annotations

import logging
from contextlib import aclosing
import os
import re
from urllib.parse import urlsplit

from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
import httpx

from .config import Config
from .personal import Audio, PersonalStations, Station, StationError, stream_key
from .personal_azura import AzuraPersonal

log = logging.getLogger(__name__)
ADMIN_ACTION = re.compile(r"^ps:a:(approve|reject|stop|enable):([0-9]+):([0-9]+)$")
TRACK_ACTION = re.compile(r"^ps:t:(now|queue|remove):([a-f0-9]{24})$")


class Application(StatesGroup):
    nickname = State()


def button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


def audio_keyboard(audio: Audio) -> InlineKeyboardMarkup:
    return keyboard(
        [button("Играть сейчас", f"ps:t:now:{audio.id}"), button("В очередь", f"ps:t:queue:{audio.id}")],
        [button("Удалить трек", f"ps:t:remove:{audio.id}")],
    )


def admin_card(station: Station) -> tuple[str, InlineKeyboardMarkup]:
    profile = f"@{station.handle}" if station.handle else "без @username"
    status = {"pending": "Новая заявка", "active": "Станция включена", "disabled": "Станция отключена"}
    text = f"{status[station.status]}\nНик Minecraft: {station.nickname}\nTelegram: {profile} · {station.owner}"
    suffix = f"{station.owner}:{station.revision}"
    if station.status == "pending":
        controls = [button("Одобрить", f"ps:a:approve:{suffix}"), button("Отклонить", f"ps:a:reject:{suffix}")]
    else:
        controls = ([button("Отключить", f"ps:a:stop:{suffix}")] if station.status == "active"
                    else [button("Включить", f"ps:a:enable:{suffix}")])
    return text, keyboard(controls)


def provider_url(text: str) -> str | None:
    try:
        url = urlsplit(text)
        if url.scheme != "https" or url.netloc != url.hostname:
            return None
        if url.hostname == "open.spotify.com":
            track = re.fullmatch(r"/(?:intl-[a-zA-Z-]+/)?track/([A-Za-z0-9]{22})/?", url.path)
            if track:
                return f"https://open.spotify.com/track/{track[1]}"
        if url.hostname in {"music.yandex.ru", "music.yandex.com"}:
            track = re.fullmatch(r"/(?:album/[0-9]+/)?track/([0-9]{1,20})/?", url.path)
            if track:
                return f"https://music.yandex.ru/track/{track[1]}"
    except ValueError:
        pass
    return None


def personal_router(config: Config, stations: PersonalStations) -> Router:
    router = Router()
    azura = AzuraPersonal.from_env(stations, config)
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")
    media_hosts = {value.strip().lower() for value in os.getenv("PERSONAL_MEDIA_HOSTS", "").split(",") if value.strip()}

    def player_origin() -> str:
        value = stations.store.get("public_app_url", config.public_app_url).rstrip("/")
        return value if value.startswith("https://") else ""

    async def notify(bot: Bot, user: int, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
        try:
            await bot.send_message(user, text, reply_markup=markup)
        except Exception as exc:
            log.warning("Personal station notification failed: %s", type(exc).__name__)

    async def station_menu(message: Message, owner: int) -> None:
        station = stations.station(owner)
        rows = []
        if not station or station.status == "rejected":
            text = "Чтобы открыть личную станцию, отправь заявку."
            rows.append([button("Запросить станцию", "ps:request")])
        elif station.status == "pending":
            text = f"Заявка на ник {station.nickname} ожидает решения."
        elif station.status == "disabled":
            text = "Твоя станция отключена администратором."
        else:
            size = stations.used(owner)
            text = (
                f"Твоя станция · {station.nickname}\n"
                f"Медиатека: {size / 1e9:.2f} / {stations.quota / 1e9:g} ГБ\n"
                "Отправь аудио или ссылку в этот чат."
            )
            rows.append([button("Медиатека", "ps:library:0"), button("История", "ps:history")])
            rows.append([button("Ссылка на аудиопоток", "ps:key")])
            if azura.ready(owner):
                rows.append([button("Сейчас в эфире", "ps:air")])
                text += "\nВещание через AzuraCast."
        if owner in config.telegram_admin_ids:
            rows.append([button("Управление станциями", "ps:admin")])
        await message.answer(text, reply_markup=keyboard(*rows) if rows else None)

    @router.message(Command("station"))
    @router.message(Command("help"), ~F.from_user.id.in_(config.telegram_admin_ids))
    @router.message(CommandStart(), ~F.from_user.id.in_(config.telegram_admin_ids))
    async def station_command(message: Message, state: FSMContext) -> None:
        await state.clear()
        await station_menu(message, message.from_user.id)

    @router.callback_query(F.data == "ps:request")
    async def request(callback: CallbackQuery, state: FSMContext) -> None:
        current = stations.station(callback.from_user.id)
        if current and current.status != "rejected":
            await callback.answer("Заявка или станция уже есть.", show_alert=True)
            return
        await state.set_state(Application.nickname)
        await callback.answer()
        await callback.message.answer("Введи свой ник Minecraft.")

    @router.message(Application.nickname, F.text)
    async def submit(message: Message, state: FSMContext, bot: Bot) -> None:
        if message.text.startswith("/"):
            await message.answer("Введи ник Minecraft или отправь /station для отмены.")
            return
        try:
            station = stations.request(message.from_user.id, message.text, message.from_user.username or "")
        except StationError as exc:
            await message.answer(str(exc))
            return
        await state.clear()
        await message.answer("Заявка отправлена. Бот сообщит решение.")
        text, controls = admin_card(station)
        for administrator in config.telegram_admin_ids:
            await notify(bot, administrator, text, controls)

    async def administration(message: Message) -> None:
        records = stations.stations()
        if not records:
            await message.answer("Заявок и личных станций пока нет.")
            return
        for station in records:
            text, controls = admin_card(station)
            if station.status == "active" and azura.configured and not azura.ready(station.owner):
                controls.inline_keyboard.append([button("Перенести в AzuraCast", f"ps:migrate:{station.owner}")])
            await message.answer(text, reply_markup=controls)

    @router.message(Command("stations"), F.from_user.id.in_(config.telegram_admin_ids))
    async def manage_command(message: Message) -> None:
        await administration(message)

    @router.callback_query(F.data == "ps:admin", F.from_user.id.in_(config.telegram_admin_ids))
    async def manage(callback: CallbackQuery) -> None:
        await callback.answer()
        await administration(callback.message)

    async def migrate_station(message: Message, owner: int, bot: Bot) -> None:
        try:
            station_id, count = await azura.migrate(owner)
            link = await azura.stream_url(owner)
        except StationError as exc:
            await message.answer(f"Перенос не завершён: {exc}")
            return
        await message.answer(f"Станция AzuraCast #{station_id}: перенесено файлов {count}.")
        await notify(bot, owner, f"Твоя станция перенесена в AzuraCast.\n{link}\nУправление: /station")

    @router.message(Command("azmigrate"), F.from_user.id.in_(config.telegram_admin_ids))
    async def migrate_command(message: Message, bot: Bot) -> None:
        parts = (message.text or "").split()
        if len(parts) != 2 or not parts[1].isdigit():
            await message.answer("Использование: /azmigrate Telegram_ID")
            return
        await message.answer("Начинаю перенос станции в AzuraCast.")
        await migrate_station(message, int(parts[1]), bot)

    @router.callback_query(F.data.regexp(r"^ps:migrate:[0-9]+$"), F.from_user.id.in_(config.telegram_admin_ids))
    async def migrate_button(callback: CallbackQuery, bot: Bot) -> None:
        await callback.answer("Начинаю перенос")
        await migrate_station(callback.message, int(callback.data.rsplit(":", 1)[1]), bot)

    @router.callback_query(F.data.regexp(ADMIN_ACTION), F.from_user.id.in_(config.telegram_admin_ids))
    async def manage_action(callback: CallbackQuery, bot: Bot) -> None:
        action, owner_id, revision = ADMIN_ACTION.fullmatch(callback.data).groups()
        owner = int(owner_id)
        try:
            if action in {"approve", "reject"}:
                result = stations.decide(owner, int(revision), action == "approve")
            else:
                current = stations.station(owner)
                expected = "disabled" if action == "enable" else "active"
                if current is None or current.revision != int(revision) or current.status != expected:
                    raise StationError("Состояние уже изменилось. Открой список станций заново.")
                if azura.mapping(owner):
                    await azura.set_enabled(owner, action == "enable")
                result = stations.set_enabled(owner, int(revision), action == "enable")
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer("Готово")
        decisions = {
            "approve": "Твоя личная станция одобрена. Открой /station.",
            "reject": "Заявка на личную станцию отклонена.",
            "stop": "Твоя станция отключена администратором.",
            "enable": "Твоя станция снова включена. Открой /station.",
        }
        await notify(bot, owner, decisions[action])
        if result.status == "rejected":
            await callback.message.edit_text(f"Заявка отклонена\nНик Minecraft: {result.nickname}\nTelegram ID: {owner}")
        else:
            text, controls = admin_card(result)
            await callback.message.edit_text(text, reply_markup=controls)
        if action == "approve" and azura.configured:
            await migrate_station(callback.message, owner, bot)

    @router.callback_query(F.data.regexp(r"^ps:library:[0-9]{1,5}$"))
    async def show_library(callback: CallbackQuery) -> None:
        owner = callback.from_user.id
        page = int(callback.data.rsplit(":", 1)[1])
        try:
            tracks = stations.library(owner, offset=page * 8)
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer()
        for audio in tracks[:8]:
            await callback.message.answer(f"{audio.title}\nID: {audio.id}", reply_markup=audio_keyboard(audio))
        if not tracks:
            await callback.message.answer("Медиатека пуста. Отправь аудиофайл в этот чат.")
        elif len(tracks) > 8:
            await callback.message.answer(
                "Ещё треки", reply_markup=keyboard([button("Следующая страница", f"ps:library:{page + 1}")])
            )

    @router.callback_query(F.data == "ps:history")
    async def show_history(callback: CallbackQuery) -> None:
        try:
            owner = callback.from_user.id
            if azura.ready(owner):
                stations.active(owner)
                result = await azura.nowplaying(owner)
                titles = [item.get("song", {}).get("text", "") for item in result.get("song_history", [])[:10]]
            else:
                titles = stations.history(owner)
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer()
        await callback.message.answer("\n".join(titles) if titles else "История пока пуста.")

    async def stream_link(owner: int) -> str:
        stations.active(owner)
        if azura.ready(owner):
            url = await azura.stream_url(owner)
            return f"{url}\n\nПрямая ссылка AzuraCast. Можно делиться с друзьями и использовать в AvilixRadio."
        if azura.configured or azura.mapping(owner):
            raise StationError("Станция ещё не перенесена в AzuraCast. Обратись к администратору.")
        origin = player_origin()
        if not origin:
            raise StationError("HTTPS-адрес аудиопотока пока не настроен.")
        station = stations.active(owner)
        key = stream_key(config.session_secret, station, native=True)
        return (
            f"{origin}/personal/stream.mp3?key={key}\n\n"
            "Скопируй ссылку в AvilixRadio или другой MP3-плеер. "
            "Ею можно поделиться. Ссылка действует 30 дней или до отключения станции."
        )

    @router.message(Command("stream"))
    async def stream_command(message: Message) -> None:
        try:
            content = await stream_link(message.from_user.id)
        except StationError as exc:
            await message.answer(str(exc))
            return
        await message.answer(content, disable_web_page_preview=True)

    @router.callback_query(F.data == "ps:key")
    async def access_key(callback: CallbackQuery) -> None:
        try:
            content = await stream_link(callback.from_user.id)
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(content, disable_web_page_preview=True)

    @router.callback_query(F.data == "ps:air")
    async def current_air(callback: CallbackQuery) -> None:
        owner = callback.from_user.id
        try:
            stations.active(owner)
            result = await azura.nowplaying(owner)
            song = result.get("now_playing", {}).get("song", {}).get("text", "Нет данных")
            listeners = result.get("listeners", {}).get("total", 0)
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(f"Сейчас играет: {song}\nСлушателей: {listeners}")

    @router.callback_query(F.data.regexp(TRACK_ACTION))
    async def track_action(callback: CallbackQuery) -> None:
        action, audio_id = TRACK_ACTION.fullmatch(callback.data).groups()
        owner = callback.from_user.id
        try:
            stations.active(owner)
            if azura.ready(owner):
                if action == "remove":
                    await azura.remove(owner, audio_id)
                    answer = "Трек удалён."
                else:
                    audio = stations.audio(owner, audio_id)
                    await azura.enqueue(owner, audio_id, now=action == "now")
                    answer = f"Запрос отправлен в очередь AzuraCast: {audio.title}"
            elif action == "remove":
                stations.remove_audio(owner, audio_id)
                answer = "Трек удалён."
            else:
                audio = stations.enqueue(owner, audio_id, now=action == "now")
                answer = f"{'Следующий трек' if action == 'now' else 'В очереди'}: {audio.title}"
        except StationError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer(answer[:190])

    @router.message(Command("station_link"))
    async def associate(message: Message) -> None:
        parts = (message.text or "").split()
        url = provider_url(parts[2]) if len(parts) == 3 else None
        if not url:
            await message.answer("Использование: /station_link ID_трека ссылка_Яндекс_Музыки_или_Spotify")
            return
        try:
            stations.associate(message.from_user.id, parts[1], url)
        except StationError as exc:
            await message.answer(str(exc))
        else:
            await message.answer("Ссылка сохранена за треком.")

    async def report_upload(message: Message, owner: int, audio: Audio) -> None:
        if azura.ready(owner):
            try:
                async with azura.lock(owner):
                    await azura.upload(owner, audio.id)
            except StationError as exc:
                await message.answer(f"Файл сохранён локально, но ещё не загружен в AzuraCast: {exc}",
                                     reply_markup=audio_keyboard(audio))
                return
        await message.answer(audio.title, reply_markup=audio_keyboard(audio))

    @router.message(F.audio | F.document)
    async def uploaded_file(message: Message, bot: Bot) -> None:
        owner = message.from_user.id
        media = message.audio or message.document
        try:
            stations.active(owner)
            if media.file_size and media.file_size > 20_000_000:
                raise StationError("Через Telegram можно загрузить файл до 20 МБ. Для крупного файла используй прямую ссылку.")
            telegram_file = await bot.get_file(media.file_id)
            title = getattr(media, "title", None) or media.file_name or "Аудио из Telegram"
            url = bot.session.api.file_url(bot.token, telegram_file.file_path)
            async with aclosing(bot.session.stream_content(url)) as chunks:
                audio = await stations.upload(owner, title, chunks, declared_size=media.file_size)
        except StationError as exc:
            await message.answer(str(exc))
        except Exception as exc:
            log.warning("Personal Telegram upload failed: %s", type(exc).__name__)
            await message.answer("Не удалось загрузить аудиофайл.")
        else:
            await report_upload(message, owner, audio)

    @router.message(F.text.startswith("https://"))
    async def linked_file(message: Message) -> None:
        owner = message.from_user.id
        text = message.text.strip()
        try:
            stations.active(owner)
            link = provider_url(text)
            if link:
                audio = stations.find_url(owner, link)
                if not audio:
                    raise StationError("Трек пока не привязан. Отправь аудиофайл и привяжи ссылку через /station_link.")
            else:
                url = urlsplit(text)
                if url.hostname not in media_hosts or url.netloc.lower() != url.hostname or url.fragment:
                    raise StationError("Этот источник не подключён. Отправь аудиофайл в Telegram.")
                async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=15) as client:
                    async with client.stream("GET", text, headers={"Accept-Encoding": "identity"}) as response:
                        response.raise_for_status()
                        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                            raise StationError("Ссылка должна отдавать исходный аудиофайл.")
                        audio = await stations.upload(owner, url.path.rsplit("/", 1)[-1],
                                                      response.aiter_raw(chunk_size=65536))
        except StationError as exc:
            await message.answer(str(exc))
        except Exception as exc:
            log.warning("Personal URL upload failed: %s", type(exc).__name__)
            await message.answer("Не удалось получить аудио по этой ссылке.")
        else:
            await report_upload(message, owner, audio)

    @router.message(F.text.startswith("/"), ~F.from_user.id.in_(config.telegram_admin_ids))
    async def unknown_command(message: Message) -> None:
        await message.answer("Эта команда недоступна. Для личной станции открой /station.")

    @router.callback_query(F.data, ~F.from_user.id.in_(config.telegram_admin_ids))
    async def unavailable_button(callback: CallbackQuery) -> None:
        await callback.answer("Действие недоступно. Открой /station.", show_alert=True)

    return router
