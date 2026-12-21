import asyncio
import json
import logging
import secrets
from html import escape, unescape
from urllib.parse import urlencode
from uuid import uuid4

from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, TelegramError

from bot.config import BOT_PAGE_URL
from common.ai.item_parser import ItemParsingError, parse_item
from counters import counters
from geo.models import GeoCity, GeoCountry
from items.forms import ItemForm
from items.models import Item
from notifications import notification
from notifications.telegram.common import render_html_message
from search import search
from users.models import User

log = logging.getLogger(__name__)

DRAFT_TIMEOUT = 60 * 60 * 24
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
PARSING_SLOTS = asyncio.Semaphore(4)
OFF_TOPIC = "🤷 Тут ни объявления, ни запроса. В Базу мемов пока не принимаю."


def prepare_listing(author, text, mode=None, requester_id=None):
    close_old_connections()
    try:
        try:
            fields = parse_item(text, author, mode=mode)
        except ItemParsingError as error:
            return None, OFF_TOPIC if mode else str(error)
        except Exception:
            log.exception("item parse failed")
            return None, "Не получилось разобрать сообщение. Попробуйте ещё раз."

        close_old_connections()

        if "query" in fields:
            if mode == "add":
                return None, "В группе «Ищу» не публикую. Ответьте на вопрос командой /search или напишите мне в личку."

            country = GeoCountry.objects.filter(id=fields["country"]).first() if fields["country"] else None
            city_name = (fields["city"] or "").strip()
            if not country and not city_name:
                requester = author
                if requester_id and str(requester_id) != author.telegram_id:
                    requester = User.objects.filter(telegram_id=str(requester_id)).first() or author
                if requester.country:
                    country = GeoCountry.objects.filter(name__iexact=requester.country).first()
                city_name = requester.city or ""

            city = None
            if city_name:
                cities = GeoCity.objects.filter(Q(name__iexact=city_name) | Q(id__iexact=city_name))
                if country:
                    cities = cities.filter(country=country)
                city = cities.first()
                if city:
                    country = city.country

            category = fields["category"]
            subcategory = fields["subcategory"]
            offers = Item.visible_objects().exclude(prefix=Item.PREFIX_ASK)
            if country:
                offers = offers.filter(country=country)
            if city:
                offers = offers.filter(Q(city=city) | Q(city__isnull=True))
            if category:
                offers = offers.filter(category=category)
            if subcategory:
                offers = offers.filter(subcategory=subcategory)

            results = search.filter_items(offers, fields["query"]).order_by("-search_rank", "-rating", "-published_at")
            html = render_html_message(
                "notifications/telegram/messages/search.html",
                items=list(results[:5]),
                country=country,
                city=city,
                category=category,
                subcategory=subcategory,
            )
            return {"html": html}, ""

        missing = fields.pop("missing", "")
        data = {
            name.removesuffix("_id"): value if value is not None else ""
            for name, value in fields.items()
        }
        form = ItemForm(data, instance=Item(author=author))
        errors = []
        if not form.is_valid():
            errors = [str(error) for messages in form.errors.values() for error in messages]

        token = secrets.token_hex(8)
        cache.set(f"bot-item-draft:{token}", {
            "telegram_id": str(author.telegram_id),
            "user_id": str(author.id),
            "item_id": str(uuid4()),
            "fields": fields,
            "missing": missing,
        }, DRAFT_TIMEOUT)
        item = Item(author=author, **fields)
        params = {}
        for name, value in fields.items():
            if name == "contacts":
                value = json.dumps(value, ensure_ascii=False)
            params[name.removesuffix("_id")] = value if value is not None else ""
        edit_url = settings.APP_HOST.rstrip("/") + reverse("item_create") + "?" + urlencode(params)
        html = render_html_message(
            "notifications/telegram/messages/item_full.html",
            item=item,
        )
        return {
            "html": html,
            "token": token,
            "edit_url": edit_url,
            "missing": missing,
            "errors": errors,
        }, ""
    finally:
        close_old_connections()


def publish_draft(token):
    close_old_connections()
    key = f"bot-item-draft:{token}"
    stored = cache.get(key)
    if not stored:
        close_old_connections()
        return None, "Это предложение уже не действует.", "remove"

    try:
        author = User.objects.filter(id=stored["user_id"]).first()
        if author is None:
            return None, "Аккаунт автора больше не существует. Привяжите бота к действующему аккаунту Базы.", "remove"
        if author.is_banned:
            return None, "Ваш аккаунт заблокирован и не может публиковать посты.", "remove"
        if str(author.telegram_id) != stored["telegram_id"]:
            return None, "Привязка Telegram к аккаунту изменилась. Привяжите бота заново и отправьте сообщение ещё раз.", "remove"

        data = {
            name.removesuffix("_id"): value if value is not None else ""
            for name, value in stored["fields"].items()
        }
        form = ItemForm(data, instance=Item(author=author))
        if not form.is_valid():
            errors = []
            for name, messages in form.errors.as_data().items():
                for error in messages:
                    text = "; ".join(error.messages)
                    if name in form.fields:
                        text = f"{form.fields[name].label or name}: {text}"
                    if error.code in {"min_length", "max_length"} and error.params and "limit_value" in error.params:
                        limit = error.params["limit_value"]
                        requirement = "минимум" if error.code == "min_length" else "максимум"
                        text += f" ({requirement} {limit} символов)"
                    errors.append(f"• {text}")
            reason = "\n".join(errors)
            return None, f"Для публикации карточки не хватает данных:\n{reason}\n\nНажмите «Отредактировать руками».", "edit"

        if stored.get("missing"):
            return None, f"Перед публикацией: {stored['missing']}\n\nНажмите «Отредактировать руками».", "edit"

        draft = form.save(commit=False)

        # Keep this handler serialized with cancel; parsing handlers run independently.
        # A stable ID makes retries safe after an ambiguous database failure.
        with transaction.atomic():
            item, created = Item.objects.get_or_create(
                id=stored["item_id"],
                defaults={
                    **{name: getattr(draft, name) for name in form.Meta.fields},
                    "expires_at": draft.expires_at,
                    "author": author,
                    "visibility": Item.VISIBILITY_VISIBLE,
                    "published_at": timezone.now(),
                },
            )
            if created:
                search.update_item_index(item)
                counters.item_created(item)
        if created:
            try:
                notification.item_created(item)
            except Exception:
                log.exception("item %s published, but notifications failed", item.id)
        cache.delete(key)
        return item, "", "remove"
    except Exception as error:
        log.exception("item publish failed")
        cache.set(key, stored, DRAFT_TIMEOUT)
        if isinstance(error, DatabaseError):
            reason = "Ошибка базы данных при публикации карточки"
        else:
            reason = f"Внутренняя ошибка при публикации карточки ({type(error).__name__})"
        return None, f"{reason}. Это технический сбой, а не ошибка заполнения формы. Попробуйте нажать «Постим» ещё раз.", "keep"
    finally:
        close_old_connections()


async def command_add(update, context):
    message = update.message
    if not message or not update.effective_user or update.effective_user.is_bot:
        return

    comment = " ".join(context.args or []).strip()
    source = message.reply_to_message
    if message.chat.type != "private" and source is None and not comment:
        await message.reply_text(
            "Напишите /add и текст рекомендации или ответьте командой /add на сообщение. "
            "После команды можно дописать свой комментарий."
        )
        return

    content = (source.text or source.caption or "").strip() if source else comment
    mode = "add" if message.chat.type != "private" else None
    await answer_listing(message, source or message, content, comment if source else "", mode=mode)


async def command_search(update, context):
    message = update.message
    if not message or not message.from_user or message.from_user.is_bot:
        return

    content = " ".join(context.args or []).strip()
    source = message if content else message.reply_to_message
    if source and not content:
        content = (source.text or source.caption or "").strip()
    if not content:
        await message.reply_text("Напишите /search репетитор в Берлине или ответьте командой /search на вопрос.")
        return
    await answer_listing(message, source, content, mode="search")


async def group_reply(update, context):
    message = update.message
    if not message or not message.from_user or message.from_user.is_bot:
        return

    source = message.reply_to_message
    if not source:
        return
    if source.from_user and source.from_user.id == context.bot.id:
        await answer_listing(message, message, (message.text or message.caption or "").strip(), mode="auto")
        return

    entities = message.parse_entities() if message.text else message.parse_caption_entities()
    mention = "@" + context.bot.username.lower()
    if not any(entity.type == "mention" and text.lower() == mention for entity, text in entities.items()):
        return

    content = (source.text or source.caption or "").strip()
    await answer_listing(message, source, content, mode="auto")


async def private_message(update, context):
    message = update.message
    if not message or not update.effective_user or update.effective_user.is_bot:
        return
    await answer_listing(message, message, (message.text or message.caption or "").strip())


async def answer_listing(message, source, content, comment="", mode=None):
    if not content and (mode or not comment):
        await message.reply_text(OFF_TOPIC if mode else "В сообщении нет текста, из которого можно собрать объявление.")
        return

    author = await User.objects.filter(telegram_id=str(message.from_user.id)).afirst()
    if author is None:
        await message.reply_text(
            "Сначала привяжите бота к аккаунту Базы, потом повторите запрос.\n"
            f"{BOT_PAGE_URL}"
        )
        return

    if author.is_banned:
        await message.reply_text("Вы забанены и не можете добавлять объявления.")
        return

    if mode:
        text = json.dumps({"message": content, "chat": message.chat.title, "comment": comment}, ensure_ascii=False)
    else:
        chat_names = []
        for candidate in (source, message):
            origin = candidate.forward_origin
            origin_chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
            for chat in (origin_chat, candidate.chat):
                if chat and chat.type != "private" and chat.title and chat.title not in chat_names:
                    chat_names.append(chat.title)

        blocks = []
        if chat_names:
            blocks.append("Чат: " + ", ".join(chat_names))
        if comment:
            blocks.append("Комментарий того, кто добавляет:\n" + comment)
        if content:
            blocks.append("Сообщение:\n" + content)
        text = "\n\n".join(blocks)

    await message.reply_chat_action("typing")
    progress = await message.reply_text("🤔 Посмотрим, парсю сообщение...")

    try:
        async with PARSING_SLOTS:
            requester_id = source.from_user.id if source.from_user else None
            preview, error = await asyncio.to_thread(prepare_listing, author, text, mode, requester_id)
    except Exception:
        log.exception("item preview failed")
        await message.reply_text("Не получилось обработать сообщение. Попробуйте ещё раз.")
        return
    finally:
        try:
            await progress.delete()
        except TelegramError:
            log.warning("Could not delete parsing message")
    if error:
        await message.reply_text(error[:2000])
        return

    if "token" not in preview:
        await message.reply_text(
            preview["html"], parse_mode="HTML", link_preview_options=NO_PREVIEW,
            reply_to_message_id=source.message_id, allow_sending_without_reply=True,
        )
        return

    token = preview["token"]
    rows = []
    if not preview["missing"] and not preview["errors"]:
        rows.append([InlineKeyboardButton("✅ Постим", callback_data=f"add:post:{token}")])
    rows.extend([
        [InlineKeyboardButton("✏️ Отредактировать руками", url=preview["edit_url"])],
        [InlineKeyboardButton("❌ Отменить", callback_data=f"add:cancel:{token}")],
    ])
    keyboard = InlineKeyboardMarkup(rows)
    html = preview["html"]
    if preview["missing"] or preview["errors"]:
        guidance = []
        if preview["missing"]:
            guidance.append(preview["missing"])
        guidance.extend(f"• {error}" for error in preview["errors"])
        html += "\n\n<b>Перед публикацией:</b> " + escape("\n".join(guidance))
        html += "\n\nНажмите «Отредактировать руками»."

    preview_messages = []
    try:
        if len(html.encode("utf-16-le")) // 2 <= 4096:
            sent = await message.reply_text(html, parse_mode="HTML", reply_markup=keyboard, link_preview_options=NO_PREVIEW)
            preview_messages.append(sent.message_id)
        else:
            # Long previews retain every field without cutting HTML tags or entities.
            text = unescape(strip_tags(html))
            chunks = [text[index:index + 2000] for index in range(0, len(text), 2000)]
            for index, chunk in enumerate(chunks):
                sent = await message.reply_text(chunk,
                    reply_markup=keyboard if index == len(chunks) - 1 else None,
                    link_preview_options=NO_PREVIEW,
                )
                preview_messages.append(sent.message_id)
        stored = cache.get(f"bot-item-draft:{token}")
        if stored:
            stored["preview_messages"] = preview_messages
            cache.set(f"bot-item-draft:{token}", stored, DRAFT_TIMEOUT)
    except TelegramError:
        log.exception("item preview delivery failed")
        for message_id in preview_messages:
            try:
                await message.get_bot().delete_message(chat_id=message.chat_id, message_id=message_id)
            except TelegramError:
                log.warning("Could not delete partial preview message=%s", message_id)
        cache.delete(f"bot-item-draft:{token}")
        await message.reply_text("Не получилось отправить предпросмотр. Попробуйте ещё раз.")


async def draft_callback(update, context):
    query = update.callback_query
    action, token = (query.data or "").split(":", 2)[1:]
    stored = cache.get(f"bot-item-draft:{token}")
    if not stored:
        await query.answer("Это предложение уже не действует", show_alert=True)
        if query.message:
            try:
                await query.message.delete()
            except TelegramError:
                log.warning("Could not delete expired draft prompt")
        return
    if not query.from_user or str(query.from_user.id) != str(stored["telegram_id"]):
        await query.answer("Это не ваша карточка", show_alert=True)
        return

    if action == "post" and stored["fields"].get("prefix") == Item.PREFIX_ASK and (
        not query.message or query.message.chat.type != "private"
    ):
        await query.answer("В группе «Ищу» не публикую. Используйте /search.", show_alert=True)
        return

    await query.answer()
    if action == "cancel":
        cache.delete(f"bot-item-draft:{token}")
        for message_id in stored.get("preview_messages", [query.message.message_id]):
            try:
                await context.bot.delete_message(chat_id=query.message.chat_id, message_id=message_id)
            except TelegramError:
                log.warning("Could not delete draft preview message=%s", message_id)
        return
    else:
        item, error, buttons = await asyncio.to_thread(publish_draft, token)
        if error:
            text = error
        else:
            url = settings.APP_HOST.rstrip("/") + item.get_absolute_url()
            text = f"Добавил в Базу: {item.title}\n{url}"

    if buttons == "remove":
        await context.bot.send_message(chat_id=query.message.chat_id, text=text)
        for message_id in stored.get("preview_messages", [query.message.message_id]):
            try:
                await context.bot.delete_message(chat_id=query.message.chat_id, message_id=message_id)
            except TelegramError:
                log.warning("Could not delete draft preview message=%s", message_id)
        return

    if buttons != "keep":
        markup = None
        if buttons == "edit" and query.message and query.message.reply_markup:
            rows = []
            for row in query.message.reply_markup.inline_keyboard:
                kept = [button for button in row if not (button.callback_data or "").startswith("add:post:")]
                if kept:
                    rows.append(kept)
            markup = InlineKeyboardMarkup(rows)

        try:
            await query.edit_message_reply_markup(reply_markup=markup)
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                log.warning("Could not remove draft buttons: %s", error)
        except TelegramError:
            log.exception("Could not remove draft buttons")
    await query.message.reply_text(text)
