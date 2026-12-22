#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram-бот для поиска поддоменов через dnsdumpster.

Токен берётся (в порядке приоритета):
    1. переменная окружения TELEGRAM_BOT_TOKEN
    2. переменная окружения BOT_TOKEN
    3. файл config.json (ключ "token")

Ограничение доступа (опционально):
    TELEGRAM_ALLOWED_IDS / config.json["allowed_ids"] — список telegram user id,
    которым разрешено пользоваться ботом. Если пусто — доступ открыт всем.

Запуск:
    python3 bot.py
"""

import os
import re
import json
import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor

try:
    # v20-21
    from telegram import Update, ChatAction
    from telegram.ext import (
        Application,
        ApplicationBuilder,
        CommandHandler,
        MessageHandler,
        ContextTypes,
        filters,
    )
except ImportError:
    try:
        # v22+ compatibility shim
        from telegram import Update
        from telegram.ext import (
            Application,
            ApplicationBuilder,
            CommandHandler,
            MessageHandler,
            ContextTypes,
            filters,
        )
        # В v22 ChatAction удалён, используем аналоги
        class ChatAction:
            TYPING = "typing"
            UPLOAD_PHOTO = "upload_photo"
            UPLOAD_DOCUMENT = "upload_document"
            FIND_LOCATION = "find_location"
            RECORD_VIDEO_NOTE = "record_video_note"
            UPLOAD_VIDEO_NOTE = "upload_video_note"
            RECORD_AUDIO = "record_audio"
            UPLOAD_AUDIO = "upload_audio"
            RECORD_VIDEO = "record_video"
            UPLOAD_VIDEO = "upload_video"
            CHOOSE_STICKER = "choose_sticker"
    except ImportError as e:
        raise SystemExit(
            "Не установлен python-telegram-bot. Выполни:\n"
            "    pip3 install -r requirements.txt\n"
            f"Оригинальная ошибка: {e}"
        )

import dnsdumpster

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("dnsdumpster-bot")

MAX_MSG_LEN = 4000
DOMAIN_RE = re.compile(
    r"^(https?://)?[a-zA-Z0-9]+([-\.]{1}[a-zA-Z0-9]+)*\.[a-zA-Z]{2,}$"
)


def load_token():
    """Читает токен из окружения или config.json."""
    for env_key in ("TELEGRAM_BOT_TOKEN", "BOT_TOKEN"):
        val = os.environ.get(env_key)
        if val:
            return val
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        return cfg.get("token")
    return None


def load_allowed_ids():
    """Читает список разрешённых telegram user id (пустой список = всем разрешено)."""
    env = os.environ.get("TELEGRAM_ALLOWED_IDS", "")
    ids = []
    if env:
        ids = [int(x.strip()) for x in env.replace(",", " ").split() if x.strip()]
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        for v in cfg.get("allowed_ids") or []:
            try:
                ids.append(int(v))
            except (TypeError, ValueError):
                pass
    return ids


def is_allowed(user_id):
    allowed = load_allowed_ids()
    return not allowed or user_id in allowed


def validate_domain(domain):
    """Возвращает очищенный домен или None, если невалиден."""
    if not domain:
        return None
    domain = domain.strip().strip("/").lower()
    if not DOMAIN_RE.match(domain):
        return None
    # убираем схему, если её передали
    domain = re.sub(r"^https?://", "", domain)
    return domain


def format_result(domain, data):
    """Собирает красивый текстовый отчёт из результата dnsdumpster.main()."""
    if not isinstance(data, dict):
        return "❌ Неожиданный результат от dnsdumpster. Посмотри логи."

    host = data.get("host", domain)
    server = data.get("server") or "—"
    mx = ", ".join(data.get("mx") or []) or "—"
    ns = ", ".join(data.get("ns") or []) or "—"
    txt = ", ".join(data.get("txt") or []) or "—"
    asn = data.get("asn") or {}
    asn_str = ""
    if isinstance(asn, dict) and asn.get("asn"):
        asn_str = "{} ({})".format(asn.get("asn", ""), asn.get("asn_description", "") or asn.get("asn_country_code", ""))
    if not asn_str.strip():
        asn_str = "—"

    subdomains = data.get("subdomains") or []
    total = len(subdomains)

    lines = []
    lines.append("🔎 *Поддомены для* `{}`".format(host))
    lines.append("")
    lines.append("📊 Найдено поддоменов: *{}*".format(total))
    lines.append("🖥 Server: `{}`".format(server))
    lines.append("🌐 ASN: `{}`".format(asn_str))
    lines.append("📧 MX: `{}`".format(mx))
    lines.append("🔗 NS: `{}`".format(ns))
    lines.append("📝 TXT: `{}`".format(txt))
    lines.append("")

    if total == 0:
        lines.append("😕 Ничего не нашлось. Возможные причины:")
        lines.append("  • домен введён с ошибкой;")
        lists_block = (
            "  • у домена действительно нет публичных поддоменов;\n"
            "  • источник (DNSdumpster/Netcraft/crt.sh) временно недоступен или заблокировал запрос."
        )
        lines.append(lists_block)
        return "\n".join(lines)

    lines.append("─── Список поддоменов ───")
    out = "\n".join(lines)
    chunks = [out]

    for idx, sub in enumerate(subdomains, start=1):
        if not isinstance(sub, dict):
            continue
        name = sub.get("subdomain", "").strip() or "—"
        ip = (sub.get("subdomain_ip") or "").strip() or "—"
        srv = (sub.get("server") or "").strip() or "—"
        sub_asn = sub.get("asn") or {}
        asn_info = ""
        if isinstance(sub_asn, dict):
            desc = sub_asn.get("asn_description") or sub_asn.get("asn_country_code") or ""
            asn_num = sub_asn.get("asn") or ""
            if desc or asn_num:
                asn_info = "{} {}".format(asn_num, desc).strip()
        block = "\n{idx}. `{name}` — {ip}".format(idx=idx, name=name, ip=ip)
        if asn_info:
            block += "  [{}]".format(asn_info)
        if srv and srv != "—":
            block += "  (server: {})".format(srv)
        candidate = chunks[-1] + block
        if len(candidate) > MAX_MSG_LEN:
            chunks.append(block)
        else:
            chunks[-1] = candidate

    return "\n".join(chunks if chunks else "")


async def run_enumeration(domain):
    """Запускает блокирующий dnsdumpster.main(domain) в отдельном потоке."""
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(pool, dnsdumpster.main, domain),
                timeout=600,
            )
        except asyncio.TimeoutError:
            log.warning("Таймаут перечисления для %s", domain)
            return None


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        await update.message.reply_text("⛔️ Доступ запрещён.")
        return
    await update.message.reply_text(
        "👋 Привет! Я нахожу поддомены для заданного домена через DNSdumpster, "
        "Netcraft, crt.sh и VirusTotal.\n\n"
        "Пришли мне домен (например `example.com`) — и я начну.\n"
        "Команда /cancel отменяет текущий запрос."
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        return
    context.user_data.pop("awaiting_domain", None)
    await update.message.reply_text("❌ Отменено. Жду новый домен — просто пришли его.")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_allowed(update.effective_user.id):
        await update.message.reply_text("⛔️ Доступ запрещён.")
        return

    text = (update.message.text or "").strip()
    if not text:
        return

    domain = validate_domain(text)
    if not domain:
        await update.message.reply_text(
            "⚠️ Это не похоже на домен. Пришли, пожалуйста, просто домен вида `example.com` "
            "(без путей и протокола можно, `https://example.com` тоже приму)."
        )
        return

    status_msg = await update.message.reply_text(
        "🔄 Ищу поддомены для `{}`…\nЭто может занять до пары минут — не отменяй.".format(domain),
        parse_mode="Markdown",
    )

    try:
        data = await run_enumeration(domain)
    except Exception as e:  # pragma: no cover
        log.exception("Ошибка перечисления для %s", domain)
        # Отправляем ошибку админу (тебе) в чат
        error_msg = f"❌ #Error\nОшибка при поиске для `{domain}`:\n```\n{str(e)[:1000]}\n```"
        try:
            await update.message.reply_text(error_msg, parse_mode="Markdown")
        except Exception:
            # Если не удалось отправить (например, бот не знает id пользователя), пишем в лог
            pass
        await status_msg.edit_text("❌ Ошибка при поиске. Администратор уведомлён.", parse_mode="Markdown")
        return

    if data is None:
        await status_msg.edit_text(
            "⏱ Поиск для `{}` занял больше 10 минут и был остановлен. Попробуй ещё раз позже.".format(domain),
            parse_mode="Markdown",
        )
        return

    report = format_result(domain, data)

    # Если отчёт слишком большой — отправим файлом, а в чат — краткую сводку.
    if isinstance(report, str) and len(report) > MAX_MSG_LEN * 2:
        await status_msg.delete()
        summary = "🔎 Поддомены для `{}`: *{}* шт. Полный отчёт — файлом ниже.".format(
            domain, len(data.get("subdomains") or []))
        await update.message.reply_text(summary, parse_mode="Markdown")
        import io
        bio = io.BytesIO(report.encode("utf-8"))
        bio.name = "subdomains_{}.txt".format(domain)
        await update.message.reply_document(document=bio, filename="subdomains_{}.txt".format(domain))
        return

    # Иначе — чанками по сообщениям.
    await status_msg.delete()
    if isinstance(report, str):
        parts = [report[i:i + MAX_MSG_LEN] for i in range(0, len(report), MAX_MSG_LEN)]
    else:
        parts = [str(report)]
    for i, part in enumerate(parts):
        is_last = (i == len(parts) - 1)
        # В v22 send_message не принимает parse_mode напрямую, используем kwargs
    send_kwargs = {"parse_mode": "Markdown", "disable_web_page_preview": True}
    await update.message.reply_text(
        part,
        **send_kwargs,
    )
    if not is_last:
        await asyncio.sleep(0.3)


def main():
    token = load_token()
    if not token:
        raise SystemExit(
            "\n❌ Не найден токен Telegram-бота.\n"
            "Положи его в переменную окружения TELEGRAM_BOT_TOKEN / BOT_TOKEN\n"
            "или в файл config.json рядом с bot.py:\n"
            '    {"token": "123456:ABC-DEF...", "allowed_ids": []}\n'
            "\nКак получить токен: напиши @BotFather в Telegram → /newbot.\n"
        )

    app = ApplicationBuilder().token(token).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    log.info("Бот запущен. Нажми Ctrl+C для остановки.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()