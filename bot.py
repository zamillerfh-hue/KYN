# -*- coding: utf-8 -*-
"""
Threads → Telegram: ищет посты, где ищут корпоративные подарки (Алматы),
и присылает ссылки в Telegram.

Запуск:
    python bot.py            — один проход (так работает GitHub Actions)
    python bot.py --loop 60  — крутиться самому, проход каждые 60 минут (для своего сервера)
    python bot.py --dry-run  — найти и показать в консоли, ничего не отправляя
    python bot.py --chat-id  — подсказать ваш chat_id (сначала напишите боту /start)

Переменные окружения:
    APIFY_TOKEN          — токен Apify (console.apify.com → Settings → API & Integrations)
    TELEGRAM_BOT_TOKEN   — токен бота от @BotFather
    TELEGRAM_CHAT_ID     — куда слать (ваш личный id или id группы)
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import config

ACTOR = "lergassy~threads-search-scraper"
STATE_FILE = Path(__file__).parent / "state" / "seen.json"
ALMATY_TZ = timezone(timedelta(hours=5))


def rx(pattern):
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


CATS = [
    dict(c, topic_rx=rx(c["topic"]), near_rx=rx(c["near"]) if c.get("near") else None)
    for c in config.CATEGORIES
]
BUYER = rx(config.BUYER_WORDS)
SELLER = rx(config.SELLER_WORDS)
ALMATY = rx(config.ALMATY_WORDS)
JUNK = rx(config.JUNK_WORDS)
OTHER_CITY = rx(config.OTHER_CITY_WORDS)


# ---------------------------------------------------------------------------
# Хранилище уже отправленных постов
# ---------------------------------------------------------------------------
def load_seen():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text("utf-8"))
        except Exception:
            pass
    return []


def save_seen(seen):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(seen[-config.SEEN_LIMIT:], ensure_ascii=False, indent=0), "utf-8"
    )


# ---------------------------------------------------------------------------
# Поиск в Threads через Apify
# ---------------------------------------------------------------------------
def fetch_posts(apify_token):
    payload = {
        "mode": "search",
        "keywords": config.SEARCH_KEYWORDS,
        "searchTypes": ["top", "recent", "tags"],
        "expandQueries": config.EXPAND_QUERIES,
        "maxPosts": config.MAX_POSTS_PER_KEYWORD,
        "lastDays": config.LAST_DAYS,
        "includeViews": False,
        "includeProfile": False,
        "filterKeywords": config.PREFILTER_WORDS,
        "concurrency": 8,
        "maxItems": 2000,
    }
    # Запускаем поиск и ждём, пока он закончится (обычно 2–8 минут)
    api = "https://api.apify.com/v2"
    auth = {"token": apify_token}
    r = requests.post(f"{api}/acts/{ACTOR}/runs", params=auth, json=payload, timeout=60)
    r.raise_for_status()
    run = r.json()["data"]
    deadline = time.time() + 22 * 60
    while run["status"] in ("READY", "RUNNING") and time.time() < deadline:
        time.sleep(15)
        run = requests.get(
            f"{api}/actor-runs/{run['id']}", params={**auth, "waitForFinish": 45}, timeout=90
        ).json()["data"]
    print(f"Поиск в Threads: {run['status']}")
    if run["status"] in ("READY", "RUNNING"):
        requests.post(f"{api}/actor-runs/{run['id']}/abort", params=auth, timeout=30)

    r = requests.get(
        f"{api}/datasets/{run['defaultDatasetId']}/items",
        params={**auth, "clean": "true", "format": "json"},
        timeout=120,
    )
    r.raise_for_status()
    items = r.json()
    return [i for i in items if i.get("type") == "post" or i.get("rowType") == "post"]


# ---------------------------------------------------------------------------
# Классификация поста
# ---------------------------------------------------------------------------
def match_category(text):
    """Первая категория, чьи слова есть в тексте (и стоят рядом, если задано near)."""
    for c in CATS:
        for m in c["topic_rx"].finditer(text):
            if c["near_rx"] is None:
                return c
            lo = max(0, m.start() - config.PROXIMITY_CHARS)
            hi = m.end() + config.PROXIMITY_CHARS
            if c["near_rx"].search(text[lo:hi]):
                return c
    return None


def classify(post):
    """Возвращает (город, категория) или None. Город: 'almaty' или 'unknown'."""
    text = (post.get("text") or "").strip()
    if not text or post.get("isReply") or post.get("isRepost"):
        return None
    if JUNK.search(text):
        return None
    cat = match_category(text)
    if not cat:
        return None

    buyer = len(BUYER.findall(text))
    seller = len(SELLER.findall(text))
    if len(re.findall(r"#\w", text)) >= config.MAX_HASHTAGS:
        seller += 2
    if buyer == 0:
        return None
    if seller > 1 or (seller == 1 and buyer < 2):
        return None

    loc = json.dumps(post.get("location") or "", ensure_ascii=False)
    where = text + " " + loc
    if ALMATY.search(where):
        return ("almaty", cat)
    if OTHER_CITY.search(where):
        return None
    if cat["almaty_only"] or config.ONLY_EXPLICIT_ALMATY:
        return None
    return ("unknown", cat)


def post_id(post):
    return str(post.get("id") or post.get("code") or post.get("url"))


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def format_message(post, kind, cat):
    city = "🔥 Алматы" if kind == "almaty" else "❔ город не указан"
    head = f"{cat['emoji']} <b>{html.escape(cat['name'])}</b> · {city}"
    user = post.get("username") or "?"
    created = post.get("createdAt") or post.get("timestamp")
    when = ""
    if created:
        try:
            if isinstance(created, (int, float)):
                dt = datetime.fromtimestamp(created, tz=timezone.utc)
            else:
                dt = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
            when = dt.astimezone(ALMATY_TZ).strftime("%d.%m %H:%M")
        except Exception:
            pass
    text = (post.get("text") or "").strip()
    if len(text) > 600:
        text = text[:600].rstrip() + "…"
    url = (post.get("url") or "").replace("threads.net", "threads.com")
    return (
        f"{head}\n"
        f"👤 <a href=\"https://www.threads.com/@{html.escape(user)}\">@{html.escape(user)}</a>"
        f"{' · ' + when if when else ''}\n\n"
        f"{html.escape(text)}\n\n"
        f"👉 <a href=\"{html.escape(url)}\">Открыть пост в Threads</a>"
    )


def send_telegram(token, chat_id, message):
    for attempt in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=30,
        )
        if r.status_code == 429:  # слишком часто — ждём
            time.sleep(r.json().get("parameters", {}).get("retry_after", 5) + 1)
            continue
        r.raise_for_status()
        return
    raise RuntimeError("Telegram не принял сообщение")


def print_chat_id(token):
    r = requests.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30)
    r.raise_for_status()
    chats = {}
    for upd in r.json().get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        chat = msg.get("chat") or {}
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("first_name") or chat.get("username")
    if not chats:
        print("Не вижу сообщений. Напишите боту /start в Telegram и запустите ещё раз.")
    for cid, name in chats.items():
        print(f"chat_id = {cid}   ({name})")


# ---------------------------------------------------------------------------
# Один проход
# ---------------------------------------------------------------------------
def run_once(dry_run=False):
    apify_token = os.environ["APIFY_TOKEN"]
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    seen = load_seen()
    seen_set = set(seen)

    posts = fetch_posts(apify_token)
    print(f"Получено постов из Threads: {len(posts)}")

    found = []
    for p in posts:
        pid = post_id(p)
        if pid in seen_set:
            continue
        res = classify(p)
        seen_set.add(pid)
        seen.append(pid)  # запоминаем и неподходящие, чтобы не проверять заново
        if res:
            found.append((res[0], res[1], p))

    # Сначала Алматы, потом остальные; внутри — от старых к новым
    found.sort(key=lambda x: (x[0] != "almaty", str(x[2].get("createdAt") or "")))
    print(f"Подходящих новых постов: {len(found)}")

    for kind, cat, p in found:
        msg = format_message(p, kind, cat)
        if dry_run:
            print("-" * 60)
            print(msg)
        else:
            send_telegram(tg_token, chat_id, msg)
            time.sleep(1)

    if not dry_run:
        save_seen(seen)
    return len(found)


def main():
    args = sys.argv[1:]
    if "--chat-id" in args:
        print_chat_id(os.environ["TELEGRAM_BOT_TOKEN"])
        return
    dry = "--dry-run" in args
    if "--loop" in args:
        i = args.index("--loop")
        minutes = int(args[i + 1]) if len(args) > i + 1 else 60
        while True:
            try:
                run_once(dry)
            except Exception as e:
                print("Ошибка:", e)
            time.sleep(minutes * 60)
    else:
        run_once(dry)


if __name__ == "__main__":
    main()
