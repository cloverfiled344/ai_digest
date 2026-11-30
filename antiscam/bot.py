#!/usr/bin/env python3
"""Бот-разборщик новостей о мошенничестве для Telegram-канала.

Каждый запуск (по расписанию GitHub Actions, до 15 раз в день) бот:
  1) собирает свежие новости о мошенничестве из RSS (СНГ и весь мир, на разных языках);
  2) выбирает рубрику по плану дня (по умолчанию 3 × СНГ и 12 × остальной мир);
  3) с помощью ИИ отбирает лучшую историю этой рубрики и пишет разбор,
     в начале — жирным, где это произошло;
  4) публикует пост в канал и запоминает его, чтобы не повторяться.

Запуск:
  python bot.py                 — опубликовать следующий пост дня
  python bot.py --loop          — работать несколько часов подряд: пост каждый час по плану,
                                  а если посты отстали от плана — догнать (так работает расписание)
  python bot.py --find-chat     — показать chat_id чатов, где есть бот
  python bot.py --test-message  — отправить тестовое сообщение в канал

Переменные окружения:
  TELEGRAM_BOT_TOKEN  токен бота от @BotFather
  TELEGRAM_CHAT_ID    @username канала или числовой id (-100...)
  ANTHROPIC_API_KEY   ключ Claude API (или GEMINI_API_KEY — ключ Gemini API)
  CATEGORY            auto / CIS / WORLD — принудительно выбрать рубрику (для тестов)
  DRY_RUN             1 — только показать пост в логах, ничего не отправлять
  BOT_CTA             строка-призыв в конце поста (например «🔍 Проверить ссылку: @mybot»)
  ADD_KYRGYZ          true — добавлять краткий пересказ на кыргызском
  STATE_PATH          где хранить память бота (по умолчанию state/posted.json рядом со скриптом)
"""

import base64
import calendar
import difflib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote_plus, urlparse

import feedparser
import requests
import yaml
from bs4 import BeautifulSoup

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.yaml")
STATE_PATH = os.environ.get("STATE_PATH") or os.path.join(ROOT, "state", "posted.json")

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
    "Accept-Language": "ru,en;q=0.8",
})

LEGACY_CATEGORIES = {"USA": "WORLD"}  # раньше США были отдельной рубрикой — теперь это часть «мира»
PRIORITY_BOOST = {"KG": 3, "UZ": 1.5, "KZ": 1.5}
TELEGRAM_LIMIT = 4000  # у Telegram лимит 4096 символов, оставляем запас
FLAG_RE = re.compile(r"^[\U0001F1E6-\U0001F1FF]{2}$")
CONFIG = {}
MANUAL_DIR = os.path.join(ROOT, "manual")  # готовые посты, которые выходят первыми, по порядку имён файлов


# ───────────────────────── утилиты ─────────────────────────

def log(*args):
    print(*args, flush=True)


def env(name, default=""):
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def env_flag(name):
    return env(name).lower() in ("1", "true", "yes", "да")


def load_config(path=None):
    with open(path or CONFIG_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def now_utc():
    return datetime.now(timezone.utc)


def local_tz():
    return timezone(timedelta(hours=CONFIG.get("utc_offset_hours", 6)))


def local_now():
    return now_utc().astimezone(local_tz())


def clean_html(raw):
    if not raw:
        return ""
    text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def normalize_title(title):
    t = title.lower().replace("ё", "е")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def similar(a, b):
    """Похожи ли два нормализованных заголовка (одна и та же история)."""
    if not a or not b:
        return False
    if difflib.SequenceMatcher(None, a, b).ratio() > 0.72:
        return True
    wa, wb = set(a.split()), set(b.split())
    if len(wa) < 4 or len(wb) < 4:
        return False
    return len(wa & wb) / len(wa | wb) > 0.6


def domain_of(url):
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def esc(text):
    return html.escape(text or "", quote=False)


# ───────────────────────── «обезвреживание» ссылок ─────────────────────────

_URL_RE = re.compile(r"(?i)\b(?:https?://|www\.)[^\s<>\"']+")
_DOMAIN_RE = re.compile(
    r"(?i)\b(?:[a-z0-9-]+\.)+(?:com|net|org|info|site|online|top|xyz|shop|store|click|link|live|"
    r"app|io|me|cc|tk|pro|biz|ru|kz|uz|kg|su|icu|vip|club|space|website|tech|cfd|sbs)\b"
)


def defang(text, safe_domains=()):
    """Делает ссылки в тексте некликабельными: https://evil.site → hxxps://evil[.]site.

    Домены из safe_domains (СМИ, госорганы) не трогаем."""
    if not text:
        return text
    safe = {d.lower() for d in safe_domains}

    def is_safe(token):
        host = domain_of(token if "://" in token else "http://" + token).split("/")[0]
        return any(host == d or host.endswith("." + d) for d in safe)

    def fix_url(m):
        token = m.group(0)
        if is_safe(token):
            return token
        token = re.sub(r"(?i)^http", "hxxp", token)
        return token.replace(".", "[.]")

    text = _URL_RE.sub(fix_url, text)

    def fix_domain(m):
        token = m.group(0)
        if "[.]" in token or is_safe(token):
            return token
        return token.replace(".", "[.]")

    return _DOMAIN_RE.sub(fix_domain, text)


# ───────────────────────── состояние (что уже публиковали) ─────────────────────────

def load_state(path=None):
    try:
        with open(path or STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("posted", [])
    state.setdefault("evergreen_index", 0)
    return state


def save_state(state, path=None):
    path = path or STATE_PATH
    cutoff = (now_utc() - timedelta(days=30)).isoformat()
    state["posted"] = [p for p in state["posted"] if p.get("ts", "") >= cutoff][-3000:]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def mark_posted(state, items, category, meta=None):
    """Первая запись — опубликованная история (считается в дневной лимит), остальные — её дубли.

    meta: {"scheme": вид схемы, "country": страна} — для лимитов разнообразия."""
    ts, day = now_utc().isoformat(), local_now().date().isoformat()
    for i, it in enumerate(items):
        rec = {"url": it["link"], "title": it["title"], "ts": ts, "date": day,
               "category": category, "counted": i == 0}
        if i == 0 and meta:
            rec.update({k: v for k, v in meta.items() if v})
        state["posted"].append(rec)


def todays_posts(state):
    day = local_now().date().isoformat()
    return [p for p in state["posted"] if p.get("date") == day and p.get("counted")]


def today_stats(state):
    return Counter(LEGACY_CATEGORIES.get(p.get("category"), p.get("category")) for p in todays_posts(state))


def today_mix(state):
    """Сколько раз сегодня уже были каждая страна и каждый вид схемы."""
    posts = todays_posts(state)
    countries = Counter(p["country"] for p in posts if p.get("country"))
    schemes = Counter(p["scheme"] for p in posts if p.get("scheme"))
    return countries, schemes


def cname(category):
    """Название рубрики для логов."""
    if category == "TIP":
        return "напоминание"
    return (CONFIG.get("categories", {}).get(category) or {}).get("name", category)


def already_posted(item, state):
    norm = normalize_title(item["title"])
    for p in state["posted"]:
        if p.get("url") == item["link"]:
            return True
        if similar(norm, normalize_title(p.get("title", ""))):
            return True
    return False


# ───────────────────────── план дня ─────────────────────────

def category_order(cfg, stats):
    """Какую рубрику публиковать сейчас (и запасные), исходя из плана и уже вышедших постов."""
    all_cats = list(cfg["categories"])  # порядок в config.yaml = приоритет запасных рубрик
    used = Counter({k: v for k, v in stats.items() if k in all_cats})
    remaining = []
    for cat in cfg.get("plan", all_cats):
        if used[cat] > 0:
            used[cat] -= 1
        else:
            remaining.append(cat)
    if not remaining:  # план выполнен, а лимит ещё нет — берём что найдётся
        return all_cats
    order = [remaining[0]]
    order += [c for c in all_cats if c in remaining and c not in order]
    return order


# ───────────────────────── сбор новостей ─────────────────────────

def feed_url(src, cfg):
    kind = src.get("type", "rss")
    if kind == "google":
        q = f'{src["query"]} when:{cfg.get("google_when", "2d")}'
        params = src.get("google_params") or cfg.get("google_params", "hl=ru&gl=RU&ceid=RU:ru")
        return f"https://news.google.com/rss/search?q={quote_plus(q)}&{params}"
    if kind == "bing":
        params = src.get("bing_params", "setlang=ru")
        return f"https://www.bing.com/news/search?q={quote_plus(src['query'])}&format=rss&{params}"
    return src["url"]


def decode_bing_link(link):
    """Bing оборачивает ссылку: .../apiclick.aspx?...&url=<настоящий адрес>."""
    try:
        qs = parse_qs(urlparse(link).query)
        if "url" in qs:
            return qs["url"][0]
    except Exception:
        pass
    return link


def decode_google_link(link):
    """Пытается достать настоящий адрес из ссылки Google Новостей (работает для старого формата)."""
    try:
        if "news.google.com" not in link:
            return link
        token = urlparse(link).path.rstrip("/").split("/")[-1]
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        m = re.search(rb"https?://[\x21-\x7e]+", raw)
        if m:
            url = m.group(0).decode("ascii", "ignore")
            if "news.google.com" not in url and len(url) > 12:
                return url
    except Exception:
        pass
    return link


def entry_time(entry):
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return datetime.fromtimestamp(calendar.timegm(t), tz=timezone.utc)
    return None


def parse_feed(src, content):
    feed = feedparser.parse(content)
    kind = src.get("type", "rss")
    items = []
    for e in feed.entries:
        title = clean_html(e.get("title", ""))
        link = e.get("link", "")
        summary = clean_html(e.get("summary", "") or e.get("description", ""))
        source_name = src["name"]

        if kind == "google":
            src_info = e.get("source") or {}
            src_title = src_info.get("title") if hasattr(src_info, "get") else None
            if src_title and title.endswith(" - " + src_title):
                title = title[: -(len(src_title) + 3)]
            source_name = src_title or domain_of(src_info.get("href", "")) or "Google Новости"
            link = decode_google_link(link)
            summary = ""  # у Google в описании только повтор заголовка
        elif kind == "bing":
            link = decode_bing_link(link)
            source_name = e.get("news_source") or domain_of(link) or src["name"]
        else:
            feed_host, link_host = domain_of(src.get("url", "")), domain_of(link)
            if feed_host and link_host and not (link_host.endswith(feed_host) or feed_host.endswith(link_host)):
                source_name = link_host  # лента ссылается на чужой сайт — показываем его адрес

        if not title or not link:
            continue
        items.append({
            "title": title,
            "link": link,
            "summary": summary[:600],
            "published": entry_time(e),
            "source": source_name,
            "kind": kind,
            "src_category": src.get("category"),
        })
    return items


def fetch_source(src, cfg):
    url = feed_url(src, cfg)
    try:
        r = SESSION.get(url, timeout=20)
        r.raise_for_status()
        items = parse_feed(src, r.content)
        log(f"  ✓ {src['name']}: {len(items)} записей")
        return items
    except Exception as ex:
        log(f"  ✗ {src['name']}: {type(ex).__name__}: {str(ex)[:120]}")
        return []


def collect(cfg):
    log("Собираю новости:")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda s: fetch_source(s, cfg), cfg["sources"]))
    return [it for batch in results for it in batch]


def guess_category(item, cfg):
    """Предварительная рубрика по словам в тексте. None — непонятно, решит ИИ."""
    text = f" {item['title']} {item['summary']} ".lower()
    cats = cfg.get("categories", {})
    found = {LEGACY_CATEGORIES.get(cat, cat) for cat, words in (cfg.get("regions") or {}).items()
             if any(w.lower() in text for w in words)} & set(cats)
    src = LEGACY_CATEGORIES.get(item.get("src_category"), item.get("src_category"))
    if len(found) == 1:
        return found.pop()
    if not found and src == "CIS":
        return None  # СНГ-издание, но страна не названа — например, новость про другую страну; решит ИИ
    if src in found or not found:
        return src
    return None


def priority_country(item, cfg):
    text = f" {item['title']} {item['summary']} ".lower()
    for code, words in (cfg.get("priority") or {}).items():
        if any(w.lower() in text for w in words):
            return code
    return None


def select_candidates(items, state, cfg):
    """Фильтр по ключевым словам, свежести и повторам; склейка дублей. Возвращает все уникальные истории."""
    keywords = [k.lower() for k in cfg["keywords"]]
    cutoff = now_utc() - timedelta(hours=cfg.get("lookback_hours", 36))
    kind_rank = {"rss": 0, "bing": 1, "google": 2}  # при дублях оставляем прямую ссылку на СМИ

    fresh = []
    for it in items:
        text = f"{it['title']} {it['summary']}".lower()
        hits = sum(1 for k in keywords if k in text)
        if not hits:
            continue
        if it["published"] and it["published"] < cutoff:
            continue
        if already_posted(it, state):
            continue
        it["category"] = guess_category(it, cfg)
        it["country"] = priority_country(it, cfg)
        it["norm"] = normalize_title(it["title"])
        age_h = (now_utc() - it["published"]).total_seconds() / 3600 if it["published"] else 24
        it["score"] = hits + PRIORITY_BOOST.get(it["country"], 0) - age_h / 24
        fresh.append(it)

    fresh.sort(key=lambda x: (kind_rank.get(x["kind"], 3), -x["score"]))
    unique = []
    for it in fresh:
        dup = next((u for u in unique if similar(u["norm"], it["norm"])), None)
        if dup:
            dup.setdefault("dups", []).append(it)
            if dup["category"] is None:
                dup["category"] = it["category"]
        else:
            unique.append(it)

    unique.sort(key=lambda x: -x["score"])
    for i, it in enumerate(unique, 1):
        it["id"] = f"n{i}"
    counts = Counter(c["category"] or "?" for c in unique)
    log(f"Свежих историй: {len(unique)} " + ", ".join(f"{cname(k) if k != '?' else '?'}: {v}" for k, v in counts.items()))
    return unique


def candidates_for(cands, category, limit=30):
    return [c for c in cands if c["category"] in (category, None)][:limit]


def resolve_google_news(url, title=""):
    """Ссылка Google News → настоящая ссылка на статью (иначе текст не прочитать). "" — если не вышло.
    Сначала googlenewsdecoder, если Google не отдал — ищем ту же новость по заголовку в Bing News."""
    try:
        from googlenewsdecoder import gnewsdecoder
        res = gnewsdecoder(url, interval=None, timeout=10)
        if isinstance(res, dict) and res.get("status") and res.get("decoded_url"):
            return res["decoded_url"]
        log(f"  (Google News не раскрылся: {str((res or {}).get('message', ''))[:120]})")
    except Exception as ex:
        log(f"  (Google News не раскрылся: {type(ex).__name__})")
    if not title:
        return ""
    try:  # та же новость в Bing News — там ссылки прямые
        q = re.sub(r"\s+-\s+[^-]+$", "", title)[:150]  # без « - Название СМИ» в конце
        r = SESSION.get(f"https://www.bing.com/news/search?q={quote_plus(q)}&format=rss&setlang=ru", timeout=15)
        feed = feedparser.parse(r.content)
        want = set(normalize_title(q).split())
        for e in feed.entries[:5]:
            got = set(normalize_title(e.get("title", "")).split())
            if want and len(want & got) / len(want) >= 0.6:
                link = decode_bing_link(e.get("link", ""))
                if link and "bing.com" not in link:
                    log(f"  (нашёл статью через Bing: {domain_of(link)})")
                    return link
    except Exception as ex:
        log(f"  (поиск в Bing не удался: {type(ex).__name__})")
    return ""


def fetch_via_reader(url, limit=3500):
    """Запасной способ прочитать статью: сервис r.jina.ai отдаёт текст страницы (в т.ч. с JS и редиректами)."""
    try:
        headers = {"X-Return-Format": "text", "Accept": "text/plain"}
        if env("JINA_API_KEY"):  # без ключа читалка быстро упирается в лимит (401/429)
            headers["Authorization"] = f"Bearer {env('JINA_API_KEY')}"
        r = SESSION.get("https://r.jina.ai/" + url, timeout=40, headers=headers)
        if r.status_code != 200:
            log(f"  (читалка: {r.status_code})")
            return ""
        lines = [ln.strip() for ln in r.text.splitlines()]
        text = "\n".join(ln for ln in lines if len(ln) > 60 and not ln.startswith(("http", "![", "[", "Title:", "URL Source:")))
        return text[:limit]
    except Exception as ex:
        log(f"  (читалка: {type(ex).__name__})")
        return ""


def fetch_article_text(url, limit=3500, title=""):
    """Достаёт основной текст статьи (для точного пересказа). Не страшно, если не вышло."""
    min_chars = CONFIG.get("min_article_chars", 600)
    if "news.google.com" in url:
        real = resolve_google_news(url, title)
        if not real:  # Google не раскрылся и в Bing не нашлось — пусть читалка сама пройдёт по редиректу
            text = fetch_via_reader(url, limit)
            if len(text) >= min_chars:
                log(f"  (прочитал через читалку: {len(text)} симв.)")
            return text
        url = real
    text = _fetch_direct(url, limit)
    if len(text) < min_chars:
        alt = fetch_via_reader(url, limit)
        if len(alt) > len(text):
            log(f"  (прочитал {domain_of(url)} через читалку: {len(alt)} симв.)")
            text = alt
    return text


def _fetch_direct(url, limit=3500):
    try:
        r = SESSION.get(url, timeout=15)
        r.raise_for_status()
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "noscript", "header", "footer", "nav", "aside", "form", "figure"]):
            tag.decompose()
        container = soup.find("article") or soup.find("main") or soup
        paras = [p.get_text(" ", strip=True) for p in container.find_all("p")]
        text = "\n".join(p for p in paras if len(p) > 40)
        return text[:limit]
    except Exception as ex:
        log(f"  (не удалось прочитать статью {domain_of(url)}: {type(ex).__name__})")
        return ""


def attach_texts(cands):
    with ThreadPoolExecutor(max_workers=5) as pool:
        texts = list(pool.map(lambda c: fetch_article_text(c["link"], title=c.get("title", "")), cands))
    for c, t in zip(cands, texts):
        c["text"] = t


# ───────────────────────── ИИ ─────────────────────────

SYSTEM_PROMPT = """Ты редактор русскоязычного Telegram-канала, который учит читателей из СНГ (прежде всего Кыргызстана, Узбекистана и Казахстана) распознавать мошенников на реальных историях со всего мира.
Строгие правила:
1. Только факты из присланных материалов. Не придумывай цифры, даты, суммы и детали. Если текста мало — пиши коротко и только то, что следует из заголовка.
2. Пиши по-русски и своими словами. Если материал на английском — перескажи, а не переводи дословно. Не копируй фразы и не используй цитаты.
3. Никаких имён и фамилий, фото, телефонов, номеров карт и адресов подозреваемых и потерпевших. Можно: возраст, город, род занятий («25-летний житель Бишкека»).
4. Про конкретного человека, чья вина не установлена судом, пиши «подозреваемый» или «задержан по подозрению», а не «мошенник».
5. Если в материале есть адрес фишингового сайта, пиши его только в обезвреженном виде: hxxps://example[.]com. Названия СМИ в тексте не упоминай — ссылка на источник добавится отдельно.
6. Что важнее всего: новые или необычные схемы и официальные предупреждения → случаи с понятным уроком для читателя → статистика. Отсеивай всё, что не про мошенничество против людей и бизнеса, а также политику и рекламу.
7. Пиши ОЧЕНЬ просто, как другу или маме: на «ты», фразы до 12 слов, без канцелярита и без паники.
   Никаких терминов: вместо «фишинг» — «поддельная ссылка» или «поддельный сайт», вместо «вредоносная программа» — «программа, которая крадёт деньги», вместо «социальная инженерия», «компрометация», «верификация» — обычные слова.
   Один главный совет важнее пяти.
Отвечай только JSON без пояснений."""


def call_anthropic(system, user, key):
    model = env("ANTHROPIC_MODEL", "claude-haiku-5-5")
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": model, "max_tokens": 2500, "system": system,  # temperature у моделей 5.5 не поддерживается
              "messages": [{"role": "user", "content": user}]},
        timeout=90,
    )
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json().get("content", []))


def call_gemini(system, user, key):
    model = env("GEMINI_MODEL", "gemini-flash-latest")
    r = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        headers={"x-goog-api-key": key, "content-type": "application/json"},
        json={"system_instruction": {"parts": [{"text": system}]},
              "contents": [{"role": "user", "parts": [{"text": user}]}],
              "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"}},
        timeout=90,
    )
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def llm_available():
    return bool(env("ANTHROPIC_API_KEY") or env("GEMINI_API_KEY"))


def parse_json(text):
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("в ответе нет JSON")
    return json.loads(text[start:end + 1])


LLM_ERRORS = []  # ошибки ИИ за этот запуск: если ничего не опубликовано из-за них, запуск падает и GitHub пришлёт письмо


def ask_llm(user_prompt):
    """Возвращает dict из ответа ИИ или None. Одна повторная попытка при сбое."""
    for attempt in (1, 2):
        try:
            if env("ANTHROPIC_API_KEY"):
                raw = call_anthropic(SYSTEM_PROMPT, user_prompt, env("ANTHROPIC_API_KEY"))
            elif env("GEMINI_API_KEY"):
                raw = call_gemini(SYSTEM_PROMPT, user_prompt, env("GEMINI_API_KEY"))
            else:
                return None
            return parse_json(raw)
        except Exception as ex:
            detail = ""
            if isinstance(ex, requests.HTTPError) and ex.response is not None:
                detail = ex.response.text[:300]
            log(f"  ИИ: попытка {attempt} не удалась: {type(ex).__name__}: {ex} {detail}")
            if attempt == 2:
                LLM_ERRORS.append(f"{type(ex).__name__}: {detail or ex}"[:300])
            time.sleep(3)
    return None


def format_candidates(cands, with_text=False):
    lines = []
    for c in cands:
        date = c["published"].astimezone(local_tz()).strftime("%d.%m %H:%M") if c["published"] else "дата ?"
        lines.append(f"[{c['id']}] {date} | {c['source']} | {c['title']}")
        body = c.get("text") if with_text and c.get("text") else c.get("summary")
        if body:
            lines.append(f"    {body[:3500 if with_text else 300]}")
    return "\n".join(lines)


def kyrgyz_instruction():
    if env_flag("ADD_KYRGYZ"):
        return 'Заполни поле "ky": одно-два коротких предложения на кыргызском языке с главным советом из поста.'
    return 'Поле "ky" оставь пустой строкой.'


STORY_FIELDS = """"title": "заголовок своими словами до 90 символов",
"how_it_works": "3–4 коротких предложения по шагам: что делают мошенники, что пишут или говорят, на какие чувства давят (страх, срочность, жадность, сочувствие)",
"red_flags": ["3–4 коротких признака, по которым можно распознать такую схему"],
"what_to_do": ["2–3 конкретных действия для читателя из СНГ: как защититься и что делать, если деньги уже переведены (звонок в банк по номеру на карте, блокировка карты, заявление в полицию/милицию — 102)"],
"ky": \"\""""


def schemes_text(cfg):
    return "\n".join(f"- {key}: {v['describe']}" for key, v in (cfg.get("schemes") or {}).items())


def mix_text(cfg, mix):
    countries, schemes = mix
    names = cfg.get("schemes") or {}
    parts = []
    if countries:
        parts.append("страны — " + ", ".join(f"{c} ×{n}" for c, n in countries.most_common()))
    if schemes:
        parts.append("виды схем — " + ", ".join(f"{names.get(s, {}).get('hashtag', s)} ×{n}" for s, n in schemes.most_common()))
    return "; ".join(parts) or "пока ничего"


def llm_pick(cands, category, cfg, mix=(Counter(), Counter())):
    describe = cfg["categories"][category]["describe"]
    max_c, max_s = cfg.get("max_per_country", 3), cfg.get("max_per_scheme", 3)
    prompt = f"""Сейчас {local_now().strftime('%d.%m.%Y %H:%M')}. Ниже свежие новости на разных языках.
Выбери до 3 лучших историй о мошенничестве, которые произошли {describe}. Важно, где пострадали люди или где действовали мошенники, а не где вышла новость.

Постов в день мало, поэтому бери только по-настоящему полезные истории. Отбирай по качеству, а не по свежести:
- лучше всего: новая или необычная схема с понятной механикой (что писали или говорили мошенники, по шагам), официальное предупреждение полиции, банка или регулятора с деталями, история с ясным уроком для обычного человека;
- пропускай: сухие сводки о задержаниях и приговорах без описания схемы, хищения и коррупцию чиновников и компаний, споры бизнеса, отмены рейсов и банкротства турфирм, новости без деталей о том, как обманывали.
Если подходящих по качеству нет — лучше верни пустой список.

Канал хочет разнообразия. Сегодня уже опубликовано: {mix_text(cfg, mix)}.
Не бери историю, если её страна сегодня уже была {max_c} раза или её вид схемы — {max_s} раза. При прочих равных выбирай страны и виды схем, которых сегодня ещё не было.
Виды схем:
{schemes_text(cfg)}

Одна и та же история в разных СМИ — дубликат: выбирай одну, остальные укажи в duplicates.
Верни JSON: {{"ids": ["n3", "n1", "n8"], "duplicates": ["n7"]}} — ids в порядке качества. Если подходящих нет — {{"ids": [], "duplicates": []}}.

Новости:
{format_candidates(cands)}"""
    data = ask_llm(prompt)
    if data is None:
        return None, []
    by_id = {c["id"]: c for c in cands}
    chosen = [by_id[i] for i in data.get("ids", []) if i in by_id][:3]
    dups = [by_id[i] for i in data.get("duplicates", []) if i in by_id and by_id[i] not in chosen]
    log(f"  ИИ выбрал: {[c['id'] for c in chosen]}, дубликаты: {[c['id'] for c in dups]}")
    return chosen, dups


# Страны СНГ: история о них — рубрика СНГ, даже если пришла из «мировой» ленты (и наоборот)
CIS_COUNTRIES = {"кыргызстан", "киргизия", "казахстан", "узбекистан", "таджикистан", "туркменистан", "туркмения",
                 "россия", "рф", "беларусь", "белоруссия", "армения", "азербайджан", "молдова", "молдавия", "грузия"}


def is_cis_country(name):
    return (name or "").strip().lower().replace("ё", "е") in CIS_COUNTRIES


# Формат текущего поста: "featured" — «Схема дня» (полный разбор + картинка), "flash" — «⚡ Молния»,
# "full" — обычный разбор (если форматы выключены в config.yaml → formats.enabled: false)
FORMAT = "full"

SHOT_FIELD = """"shot": {"contact": "кто пишет жертве (как подписан чат: «Дорожная полиция», «Служба банка», «Айбек»)",
  "sub": "бот или в сети",
  "messages": [2–3 сообщения мошенника, как их видит жертва: {"from":"them","text":"до 70 символов"} или {"from":"them","link":"hxxps://адрес[.]com"} (ссылки только обезвреженные) или {"from":"them","file":"имя.apk"}],
  "flags": [3 выноски-признака: {"msg": номер сообщения с 0, "text": "до 20 символов"}]}"""

FLASH_FIELDS = """"emoji": "один эмодзи по теме: 🚗 📱 💳 📦 🏦 💬 и т.п.",
"title": "заголовок-вердикт до 60 символов: что приходит + «— это обман», например «SMS о штрафе со ссылкой — это обман»",
"what": "что именно пишут или говорят мошенники — их фраза-маркер, как в настоящем сообщении, до 120 символов",
"trap": "в чём обман — одна фраза до 120 символов, без терминов",
"do": "главный совет — одна фраза до 90 символов, начинается с глагола («Не жми на ссылку…»)",
"ky": \"\""""

FULL_FIELDS = """"emoji": "один эмодзи по теме: 🚗 📱 💳 📦 🏦 💬 и т.п.",
"title": "заголовок-вердикт до 70 символов: что приходит + «— это обман»",
"what_happened": "что случилось — 2–3 коротких предложения, до 280 символов",
"says": "что пишут или говорят мошенники — 1–2 фразы от их лица, до 160 символов, без кавычек",
"trap": "в чём подвох — 2–3 коротких предложения, до 280 символов, без терминов",
"flags": ["3 признака обмана до 60 символов: «Просят код из SMS»"],
"todo": ["3 действия до 60 символов, каждое начинается с глагола"],
"ky": \"\""""

SIMPLE_FIELDS = """"emoji": "один эмодзи по теме: 🚗 📱 💳 📦 🏦 💬 и т.п.",
"title": "заголовок-вердикт до 70 символов: что приходит + «— это обман», например «Пишут, что поцарапали машину, и шлют ссылку — это обман»",
"says": "что пишут или говорят мошенники — 1–2 фразы от их лица, как в настоящем сообщении, до 160 символов, без кавычек",
"trap": "в чём подвох — 2–3 коротких предложения, до 260 символов, без терминов",
"todo": ["3 действия до 60 символов, каждое начинается с глагола: «Не открывай ссылку»"],
"ky": \"\""""


# Слова, которых не должно быть в постах: читателю они непонятны (проверка после ИИ)
HARD_WORDS = ("фишинг", "вредонос", "верификац", "компрометац", "социальн инженер", "злоумышленник", "транзакц",
              "аутентификац", "авторизац", "мессенджер-бот", "скам", "кибер", "персональные данные", "реквизит")
TEXT_KEYS = ("title", "says", "trap", "todo", "what", "do", "for_us", "what_happened", "flags")


def readability_issues(data, max_words=14):
    """Что мешает читать: длинные фразы и сложные слова. Пустой список — всё хорошо."""
    issues = []
    for key in TEXT_KEYS:
        val = data.get(key)
        for chunk in (val if isinstance(val, list) else [val] if val else []):
            low = str(chunk).lower()
            for w in HARD_WORDS:
                if w in low:
                    issues.append(f"{key}: слово «{w}…» — замени простым")
            for sent in re.split(r"(?<=[.!?])\s+", str(chunk)):
                if len(sent.split()) > max_words:
                    issues.append(f"{key}: длинная фраза ({len(sent.split())} слов): «{sent[:60]}…»")
    return issues


def llm_simplify(data, issues):
    """Одна попытка переписать проще: те же поля, исправленные замечания."""
    keys = [k for k in TEXT_KEYS if data.get(k)]
    prompt = ("Перепиши эти поля поста ещё проще, как для мамы или подростка: фразы до 12 слов, без терминов.\n"
              "Замечания:\n- " + "\n- ".join(issues[:8]) + "\n\nВерни JSON с теми же ключами: "
              + json.dumps({k: data[k] for k in keys}, ensure_ascii=False))
    fixed = ask_llm(prompt)
    if isinstance(fixed, dict):
        for k in keys:
            if fixed.get(k):
                data[k] = fixed[k]
    return data


def llm_write_story(story, category, cfg):
    abroad = category != "CIS" and FORMAT != "flash"
    body = {"flash": FLASH_FIELDS, "full": FULL_FIELDS}.get(FORMAT, SIMPLE_FIELDS)
    shot = SHOT_FIELD + ",\n" if FORMAT == "featured" else ""
    scheme_keys = " | ".join(cfg.get("schemes") or {"other": None})
    prompt = f"""Сделай разбор истории [{story['id']}]. Материал может быть на любом языке — пиши только по-русски.
Верни JSON:
{{"location": "где это произошло, по-русски: страна и город или область, например «Кыргызстан, Бишкек», «Кыргызстан, Чуйская область» или «США, Техас». Город или область пиши, только если они прямо названы в материале, не угадывай. Если не названы — только страна",
"flag": "эмодзи-флаг этой страны",
"country_tag": "страна по-русски одним словом для хэштега, например Кыргызстан, США, Германия, Бразилия",
"scheme": "вид схемы, ровно один ключ из списка: {scheme_keys}",
{body},
{shot}"enough_details": true или false — false, если в материале нет описания, как именно обманывали (только заголовок или общие слова); тогда остальные поля можно не заполнять,
"for_us": "{'одно предложение до 140 символов: как это может выглядеть у нас, в СНГ' if abroad else ''}"}}
{kyrgyz_instruction()}

Виды схем:
{schemes_text(cfg)}

Материал:
{format_candidates([story], with_text=True)}"""
    return ask_llm(prompt)


# ───────────────────────── оформление поста ─────────────────────────

def source_link(item):
    return f'<a href="{html.escape(item["link"], quote=True)}">{esc(item["source"])}</a>'


def hashtag(word):
    word = re.sub(r"[^\w]", "", (word or "").replace(" ", "_"))
    return f"#{word}" if word else ""


def scheme_key(cfg, value):
    """Нормализует вид схемы из ответа ИИ к ключу из config.yaml (иначе other)."""
    schemes = cfg.get("schemes") or {}
    value = (value or "").strip().lower()
    if value in schemes:
        return value
    for key, v in schemes.items():  # ИИ мог ответить хэштегом вместо ключа
        if value and value.lstrip("#") == v.get("hashtag", "").lstrip("#").lower():
            return key
    return "other" if "other" in schemes else None


def footer(cfg, category, country_tag="", scheme=None):
    """2 хэштега: вид схемы и страна (+ призыв из BOT_CTA, если задан)."""
    parts = []
    cta = env("BOT_CTA")
    if cta:
        parts.append(cta)
    tags = []
    if scheme and scheme in (cfg.get("schemes") or {}):
        tags.append(cfg["schemes"][scheme]["hashtag"])
    tag = hashtag(country_tag)
    if tag and tag not in tags:
        tags.append(tag)
    if not tags:
        tags.append(cfg.get("hashtags", "") or "")
    parts.append(" ".join(t for t in tags if t))
    return "\n\n".join(p for p in parts if p)


def build_story(cfg, data, category, item=None):
    safe = cfg.get("safe_domains", [])
    d = lambda s: esc(defang(s or "", safe))  # noqa: E731
    flag = data.get("flag", "").strip()
    if category == "TIP":
        flag = "💡"
    elif not FLAG_RE.match(flag) and not (category == "MANUAL" and flag):
        flag = "🌍"
    location = data.get("location") or ("Напоминание" if not item else cname(category))

    parts = [f"📍 <b>{flag} {d(location)}</b>", f"⚠️ <b>{d(data.get('title'))}</b>"]
    if data.get("what_happened"):
        parts.append(f"<b>Что случилось</b>\n{d(data['what_happened'])}")
    if data.get("intro"):
        parts.append(d(data["intro"]))
    if data.get("how_it_works"):
        parts.append(f"<b>Как работает схема</b>\n{d(data['how_it_works'])}")
    flags = [f for f in data.get("red_flags", []) if f]
    if flags:
        parts.append("<b>🚩 Признаки обмана</b>\n" + "\n".join(f"• {d(f)}" for f in flags[:5]))
    todo = [t for t in data.get("what_to_do", []) if t]
    if todo:
        parts.append("<b>✅ Как защититься</b>\n" + "\n".join(f"• {d(t)}" for t in todo[:4]))
    if category != "CIS" and data.get("for_us"):
        parts.append(f"<b>🌍 Может ли это случиться у нас?</b>\n{d(data['for_us'])}")
    if data.get("ky"):
        parts.append(f"🇰🇬 <i>{d(data['ky'])}</i>")
    if item:
        parts.append(f"📰 Источник: {source_link(item)}")
    parts.append(footer(cfg, category, data.get("country_tag", ""), scheme_key(cfg, data.get("scheme"))))

    text = "\n\n".join(parts)
    if visible_len(text) > TELEGRAM_LIMIT:  # на всякий случай укорачиваем
        text = text[:TELEGRAM_LIMIT - 50].rsplit("\n", 1)[0] + "\n…"
    return text


SHARE_LINE = "{{SHARE}}"  # заменяется на одну из share_lines из config.yaml — по очереди, чтобы не повторяться


def fill_share(text, cfg, state):
    """Подставляет следующую фразу-призыв поделиться и правило канала (по кругу через share_lines и rule_lines)."""
    if RULE_LINE in text:
        rules = cfg.get("rule_lines") or [cfg.get("rule_line", "")]
        j = state.get("rule_idx", 0) % len(rules)
        state["rule_idx"] = j + 1
        text = text.replace(RULE_LINE, rules[j])
    if SHARE_LINE not in text:
        return text
    lines = cfg.get("share_lines") or ["👇 Перешли родителям — пусть тоже знают"]
    i = state.get("share_idx", 0) % len(lines)
    state["share_idx"] = i + 1
    return text.replace(SHARE_LINE, lines[i])


RULE_LINE = "{{RULE}}"  # заменяется на одно из rule_lines — по очереди


def rule_line(cfg):
    """Правило канала в каждом посте (как «Stop · Challenge · Protect» у Take Five): несколько формулировок по кругу."""
    return RULE_LINE if (cfg.get("rule_lines") or cfg.get("rule_line")) else ""


def _d(cfg):
    safe = cfg.get("safe_domains", [])
    return lambda s: esc(defang(s or "", safe))


def _place(data, category):
    flag = data.get("flag", "").strip()
    flag = "💡" if category == "TIP" else (flag if FLAG_RE.match(flag) else "🌍")
    return flag, data.get("location") or ("Напоминание о схеме" if category == "TIP" else cname(category))


def build_simple(cfg, data, category, item=None):
    """Простой разбор («как другу»): что пишут → в чём подвох → что делать. Для «Схемы дня» и напоминаний."""
    d = _d(cfg)
    flag, location = _place(data, category)
    emoji = (data.get("emoji") or "⚠️").strip()[:4]
    parts = [f"📍 <b>{flag} {d(location)}</b>", f"{emoji} <b>{d(data.get('title'))}</b>"]
    if data.get("says"):
        parts.append(f"<b>Что пишут:</b> «{d(data['says'].strip('«»\" '))}»")
    if data.get("trap"):
        parts.append(f"<b>В чём подвох:</b> {d(data['trap'])}")
    todo = [t for t in data.get("todo", []) if t][:3]
    if todo:
        parts.append("<b>Что делать:</b>\n" + "\n".join(f"✅ {d(t)}" for t in todo))
    if category == "WORLD" and data.get("for_us"):
        parts.append(f"🌍 <b>У нас:</b> {d(data['for_us'])}")
    if data.get("ky"):
        parts.append(f"🇰🇬 <i>{d(data['ky'])}</i>")
    if item:
        parts.append(f"📰 Источник: {source_link(item)}")
    parts.append(rule_line(cfg))
    parts.append(SHARE_LINE)
    parts.append(footer(cfg, category, data.get("country_tag", ""), scheme_key(cfg, data.get("scheme"))))
    return "\n\n".join(p for p in parts if p.strip())


def build_full(cfg, data, category, item=None):
    """«🔎 Разбор»: подробнее Схемы дня, но тем же простым языком."""
    d = _d(cfg)
    flag, location = _place(data, category)
    emoji = (data.get("emoji") or "⚠️").strip()[:4]
    parts = ["🔎 <b>РАЗБОР</b>", f"📍 <b>{flag} {d(location)}</b>", f"{emoji} <b>{d(data.get('title'))}</b>"]
    if data.get("what_happened"):
        parts.append(f"<b>Что случилось:</b> {d(data['what_happened'])}")
    if data.get("says"):
        parts.append(f"<b>Что пишут:</b> «{d(data['says'].strip('«»\" '))}»")
    if data.get("trap"):
        parts.append(f"<b>В чём подвох:</b> {d(data['trap'])}")
    flags = [f for f in data.get("flags", []) if f][:3]
    if flags:
        parts.append("<b>Как узнать обман:</b>\n" + "\n".join(f"❌ {d(f)}" for f in flags))
    todo = [t for t in data.get("todo", []) if t][:3]
    if todo:
        parts.append("<b>Что делать:</b>\n" + "\n".join(f"✅ {d(t)}" for t in todo))
    if category == "WORLD" and data.get("for_us"):
        parts.append(f"🌍 <b>У нас:</b> {d(data['for_us'])}")
    if data.get("ky"):
        parts.append(f"🇰🇬 <i>{d(data['ky'])}</i>")
    if item:
        parts.append(f"📰 Источник: {source_link(item)}")
    parts += [rule_line(cfg), SHARE_LINE,
              footer(cfg, category, data.get("country_tag", ""), scheme_key(cfg, data.get("scheme")))]
    return "\n\n".join(p for p in parts if p.strip())


def build_flash(cfg, data, category, item=None):
    """«⚡ Молния» — шпаргалка: понятно за 5 секунд."""
    d = _d(cfg)
    flag, location = _place(data, category)
    emoji = (data.get("emoji") or "⚠️").strip()[:4]
    lines = [f"{emoji} <b>{d(data.get('title'))}</b>"]
    for mark, key in (("📩", "what"), ("❌", "trap"), ("✅", "do")):
        if data.get(key):
            lines.append(f"{mark} {d(data[key])}")
    parts = [f"⚡ <b>Молния · {flag} {d(location)}</b>", "\n".join(lines), rule_line(cfg)]
    if data.get("ky"):
        parts.append(f"🇰🇬 <i>{d(data['ky'])}</i>")
    if item:
        parts.append(f"📰 Источник: {source_link(item)}")
    parts.append(footer(cfg, category, data.get("country_tag", ""), scheme_key(cfg, data.get("scheme"))))
    return "\n\n".join(p for p in parts if p.strip())


def build_headline(cfg, item, category):
    """Запасной вариант без ИИ: заголовок и ссылка."""
    return "\n\n".join([
        f"📍 <b>{cname(category).upper()}</b>",
        f"⚠️ <b>{esc(item['title'])}</b>",
        f"📰 Источник: {source_link(item)}",
        footer(cfg, category),
    ])


def visible_len(text):
    return len(re.sub(r"<[^>]+>", "", html.unescape(text)))


# ───────────────────────── один выпуск ─────────────────────────

def expand_dups(items):
    out = []
    for it in items:
        out.append(it)
        out.extend(it.get("dups", []))
    return out


def over_limit(cfg, meta, mix):
    countries, schemes = mix
    country, scheme = (meta.get("country") or "").lower(), meta.get("scheme")
    if country and countries[country] >= cfg.get("max_per_country", 3):
        return True
    return bool(scheme and scheme != "other" and schemes[scheme] >= cfg.get("max_per_scheme", 3))


def make_story(cfg, cands, category, mix=(Counter(), Counter())):
    """Возвращает (text, preview_url, used_items, meta) или None."""
    if not llm_available():
        item = cands[0]
        return build_headline(cfg, item, category), None, expand_dups([item]), {}

    chosen, dups = llm_pick(cands, category, cfg, mix)
    if not chosen:
        return None
    # пустые посты не публикуем: нужен текст статьи (или содержательное описание из ленты),
    # иначе ИИ напишет «подробностей нет» по одному заголовку. Сначала истории, выбранные ИИ,
    # потом следующие из списка; не больше трёх попыток написать разбор.
    min_chars = cfg.get("min_article_chars", 600)
    # запасные: сначала прямые ссылки на СМИ (их текст читается), потом ссылки Google News
    rest = [c for c in cands if c not in chosen and c not in dups]
    pool = chosen + sorted(rest, key=lambda c: "news.google.com" in c["link"])[:6]
    picked = fallback = None
    writes = 0
    for batch in (pool[:3], pool[3:]):
        if picked or writes >= 3 or not batch:
            break
        attach_texts(batch)
        rich = [c for c in batch if len(c.get("text") or "") >= min_chars or len(c.get("summary") or "") >= min_chars]
        for c in batch:
            if c not in rich:
                log(f"  [{c['id']}] пропускаю: не удалось прочитать подробности ({len(c.get('text') or '')} симв.)")
        for story in sorted(rich, key=lambda c: -len(c.get("text") or "")):
            if writes >= 3:
                break
            writes += 1
            data = llm_write_story(story, category, cfg)
            if not data or not data.get("title"):
                continue
            if data.get("enough_details") is False:
                log(f"  [{story['id']}] ИИ: в материале нет описания схемы — пропускаю")
                continue
            issues = readability_issues(data)
            if issues:
                log(f"  проще: {len(issues)} замечаний — переписываю ({issues[0]})")
                data = llm_simplify(data, issues)
            meta = {"scheme": scheme_key(cfg, data.get("scheme")), "country": (data.get("country_tag") or "").strip()}
            if meta["country"] and category in ("CIS", "WORLD") and is_cis_country(meta["country"]) != (category == "CIS"):
                log(f"  [{story['id']}] {meta['country']} — не рубрика «{cname(category)}», пробую следующую историю")
                continue
            if not over_limit(cfg, meta, mix):
                picked = (story, data, meta)
                break
            log(f"  {meta['country']} / {meta['scheme']}: сегодня уже было достаточно, пробую следующую историю")
            fallback = fallback or (story, data, meta)
    picked = picked or fallback
    if not picked:
        return None

    story, data, meta = picked
    preview = story["link"] if "news.google.com" not in story["link"] else (story.get("real_link") or None)
    extra = [c for c in chosen if c is not story and similar(c["norm"], story["norm"])]
    if FORMAT == "flash":
        text = build_flash(cfg, data, category, item=story)
    elif FORMAT == "full":
        text = build_full(cfg, data, category, item=story)
    else:
        text = build_simple(cfg, data, category, item=story)
        if FORMAT == "featured":
            text = "🔥 <b>СХЕМА ДНЯ</b>\n\n" + text
            if isinstance(data.get("shot"), dict) and data["shot"].get("messages"):
                meta["shot"] = data["shot"]
    return text, preview, expand_dups([story] + extra + dups), meta


def make_evergreen(cfg, state):
    schemes = cfg.get("evergreen") or []
    if not schemes or not llm_available():
        return None
    idx = state.get("evergreen_index", 0) % len(schemes)
    scheme = schemes[idx]
    log(f"Подходящих историй не нашлось — напоминание о схеме: {scheme}")
    prompt = f"""Свежих новостей нет. Напиши напоминание о распространённой в СНГ схеме: «{scheme}».
Не приводи цифр, статистики и конкретных случаев — только общеизвестную механику и советы.
Верни JSON:
{{"location": "Напоминание", "flag": "", "country_tag": "",
{SIMPLE_FIELDS}}}
{kyrgyz_instruction()}"""
    data = ask_llm(prompt)
    if not data or not data.get("title"):
        return None
    data["location"] = "Напоминание о схеме"
    state["evergreen_index"] = idx + 1
    item = {"link": f"evergreen:{scheme}", "title": scheme}
    return build_simple(cfg, data, "TIP"), None, [item], {}


def next_manual(state):
    """Первый неопубликованный готовый пост из antiscam/manual/*.yaml: (имя, данные) или None."""
    done = set(state.get("manual_done", []))
    try:
        names = sorted(f for f in os.listdir(MANUAL_DIR) if f.endswith((".yaml", ".yml")))
    except FileNotFoundError:
        return None
    for name in names:
        if name in done:
            continue
        with open(os.path.join(MANUAL_DIR, name), encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if data.get("title"):
            return name, data
    return None


def make_manual(cfg, state):
    found = next_manual(state)
    if not found:
        return None
    name, data = found
    log(f"Готовый пост из manual/{name}")
    item = {"link": data.get("source_url") or f"manual:{name}", "title": data.get("source_title") or data["title"],
            "manual": name}
    text = build_story(cfg, data, "MANUAL", item=item if data.get("source_url") else None)
    meta = {"scheme": scheme_key(cfg, data.get("scheme")), "country": (data.get("country_tag") or "").strip()}
    return text, None, [item], meta, "MANUAL"


def run_once(cfg, state):
    """Публикует следующий пост дня. Возвращает (text, preview, used, meta, category) или None."""
    result = _run_once(cfg, state)
    if result:
        text, *rest = result
        result = (fill_share(text, cfg, state), *rest)
    return result


def _run_once(cfg, state):
    stats = today_stats(state)
    total = sum(stats.values())
    limit = cfg.get("daily_limit", 15)
    mix = today_mix(state)
    mix = (Counter({k.lower(): v for k, v in mix[0].items()}), mix[1])
    log(f"Сегодня уже опубликовано: {total} из {limit} "
        f"({', '.join(f'{cname(k)}: {v}' for k, v in stats.items()) or 'пока ничего'}); {mix_text(cfg, mix)}")
    if total >= limit and not env_flag("DRY_RUN"):  # в тестовом режиме лимит не мешает посмотреть пост
        log("Дневной лимит выполнен.")
        return None

    forced = env("CATEGORY", "auto").upper()
    if forced == "AUTO":
        manual = make_manual(cfg, state)
        if manual:
            return manual
    order = [forced] if forced in cfg["categories"] else category_order(cfg, stats)
    log(f"Рубрика по плану: {cname(order[0])}" + (f", запасные: {[cname(c) for c in order[1:]]}" if len(order) > 1 else ""))

    cands = select_candidates(collect(cfg), state, cfg)
    for category in order:
        subset = candidates_for(cands, category)
        if not subset:
            log(f"  {cname(category)}: свежих историй нет")
            continue
        log(f"Ищу историю для рубрики «{cname(category)}» среди {len(subset)} новостей")
        result = make_story(cfg, subset, category, mix)
        if result:
            return (*result, category)
        log(f"  {cname(category)}: подходящей истории не нашлось")

    if stats.get("TIP", 0) < cfg.get("evergreen_max_per_day", 1):
        result = make_evergreen(cfg, state)
        if result:
            return (*result, "TIP")
    return None


# ───────────────────────── Telegram ─────────────────────────

def tg_call(method, payload=None, token=None):
    token = token or env("TELEGRAM_BOT_TOKEN")
    url = f"https://api.telegram.org/bot{token}/{method}"
    for _ in range(3):
        try:
            r = requests.post(url, json=payload or {}, timeout=30)
        except requests.RequestException as ex:
            # текст ошибки requests содержит адрес с токеном — в лог его не пускаем
            raise SystemExit(f"Telegram недоступен ({type(ex).__name__}), метод {method}") from None
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {"ok": False}
        if r.status_code == 429:
            wait = data.get("parameters", {}).get("retry_after", 5)
            log(f"Telegram просит подождать {wait} с")
            time.sleep(wait)
            continue
        return r.status_code, data
    return r.status_code, data


# ошибки, после которых имеет смысл попробовать другой chat_id
CHAT_ERRORS = ("chat not found", "not a member", "kicked", "not enough rights", "need administrator rights",
               "chat_write_forbidden", "chat_admin_required")


# Telegram запоминает allowed_updates из последнего getUpdates. Если указать список без callback_query,
# нажатия кнопок под роликами перестанут доходить. Поэтому везде передаём полный список.
ALL_UPDATES = ["message", "channel_post", "my_chat_member", "callback_query"]


def chat_candidates(state=None):
    """Куда слать: channel_id из config.yaml, секрет TELEGRAM_CHAT_ID, потом chat_id, с которым последний раз всё получилось."""
    ids = [str(CONFIG.get("channel_id") or ""), env("TELEGRAM_CHAT_ID"), str((state or {}).get("chat_id") or "")]
    return list(dict.fromkeys(i for i in ids if i))


def discover_channels():
    """Каналы, где бот админ (по свежим обновлениям). Берём, только если такой канал один — чтобы не ошибиться."""
    try:
        _, data = tg_call("getUpdates", {"allowed_updates": ALL_UPDATES})
    except SystemExit:
        return []
    found = {}
    for upd in data.get("result", []) if data.get("ok") else []:
        for key in ("channel_post", "my_chat_member", "edited_channel_post"):
            chat = (upd.get(key) or {}).get("chat") or {}
            if chat.get("type") == "channel":
                found[str(chat["id"])] = chat
    return list(found) if len(found) == 1 else []


def _send(chat_id, text, preview_url, silent, large=False):
    if preview_url and large:  # картинка «Схемы дня» — крупно над текстом
        preview = {"url": preview_url, "prefer_large_media": True, "show_above_text": True}
    else:
        preview = {"url": preview_url, "prefer_small_media": True} if preview_url else {"is_disabled": True}
    payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
               "link_preview_options": preview, "disable_notification": silent}
    status, data = tg_call("sendMessage", payload)
    if data.get("ok"):
        log(f"✅ Опубликовано (message_id={data['result']['message_id']}{', без звука' if silent else ''})")
        return data
    desc = data.get("description", "")
    log(f"Telegram ответил ошибкой {status}: {desc}")
    if "parse" in desc.lower() or "entit" in desc.lower():
        log("Пробую отправить без форматирования…")
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        status, data = tg_call("sendMessage", {"chat_id": chat_id, "text": plain, "disable_notification": silent,
                                               "link_preview_options": {"is_disabled": True}})
        if data.get("ok"):
            log("✅ Опубликовано без форматирования")
    return data


def send_post(text, preview_url=None, silent=False, state=None, large=False):
    """Отправляет пост. Если канал из секрета не находится (сменили @адрес и т. п.) — пробует
    запомненный chat_id, а потом единственный канал, где бот админ."""
    candidates, discovered, i, data = chat_candidates(state), False, 0, {}
    while True:
        if i >= len(candidates):
            if discovered:
                break
            discovered = True
            candidates += [c for c in discover_channels() if c not in candidates]
            if i >= len(candidates):
                break
        chat_id = candidates[i]
        i += 1
        data = _send(chat_id, text, preview_url, silent, large)
        if data.get("ok"):
            real_id = (data.get("result", {}).get("chat") or {}).get("id") or chat_id
            if state is not None:
                state["chat_id"] = real_id
            if chat_id not in (env("TELEGRAM_CHAT_ID"), str(CONFIG.get("channel_id") or "")):
                log(f"⚠️ Канал из настроек не найден, отправил в {real_id}. "
                    f"Поставь это число в channel_id (config.yaml).")
            return data.get("result", {}).get("message_id") or True
        if not any(e in (data.get("description") or "").lower() for e in CHAT_ERRORS):
            break
        log(f"Чат {chat_id} недоступен — пробую другой")
    raise SystemExit(f"Не удалось отправить пост: {data.get('description')}")


def find_chat():
    status, data = tg_call("getUpdates", {"allowed_updates": ALL_UPDATES})
    if not data.get("ok"):
        raise SystemExit(f"Ошибка: {data.get('description')} — проверьте TELEGRAM_BOT_TOKEN")
    chats = {}
    for upd in data.get("result", []):
        for key in ("message", "channel_post", "my_chat_member", "edited_message", "edited_channel_post"):
            chat = (upd.get(key) or {}).get("chat")
            if chat:
                chats[chat["id"]] = chat
    if not chats:
        log("Чатов не найдено. Добавьте бота в канал админом, опубликуйте там любое сообщение и запустите снова.")
        return
    log("Найденные чаты (скопируйте нужный id в секрет TELEGRAM_CHAT_ID):")
    for cid, chat in chats.items():
        name = chat.get("title") or chat.get("username") or chat.get("first_name")
        log(f"  {cid}  |  {chat.get('type')}  |  {name}")


def test_message():
    send_post(f"✅ <b>Бот подключён</b>\nТестовое сообщение, {local_now().strftime('%d.%m.%Y %H:%M')}. Его можно удалить.")


# ───────────────────────── main ─────────────────────────

def is_silent(category):
    """Без звука: рубрики из silent_categories и любые посты в тихие часы (GitHub может запустить с опозданием)."""
    if category in CONFIG.get("silent_categories", []):
        return True
    quiet = CONFIG.get("quiet_hours") or {}
    start, end = quiet.get("from"), quiet.get("to")
    if start is None or end is None:
        return False
    hour = local_now().hour
    return hour >= start or hour < end if start > end else start <= hour < end


def pick_format(state):
    """Формат по номеру поста за день: formats.sequence, например [flash, full, featured] —
    Молния, Разбор, Схема дня. Если форматы выключены — обычный разбор."""
    f = CONFIG.get("formats") or {}
    if not f.get("enabled", True):
        return "full"
    if env("FORMAT") in ("featured", "flash", "full"):  # принудительно (для проверки)
        return env("FORMAT")
    seq = f.get("sequence") or ["flash", "full", "featured"]
    n = sum(today_stats(state).values())
    return seq[n] if n < len(seq) else "flash"


def render_shot(shot, variant="flags", footer_text="Пример сообщения · ссылки обезврежены"):
    """Картинка «телефон с перепиской + выноски» (Remotion, шаблон antiscam/video/src/Shot.tsx). Путь к PNG или None."""
    vdir = os.path.join(ROOT, "video")
    try:
        pub = os.path.join(vdir, "public")
        # шаблону роликов при сборке нужны сценарий и тайминги, даже для картинки: подкладываем согласованную пару
        if not os.path.exists(os.path.join(pub, "scenario.json")) or not os.path.exists(os.path.join(pub, "timeline.json")):
            with open(os.path.join(pub, "scenario.example.json"), encoding="utf-8") as f:
                sc = json.load(f)
            lines, cues = [], {"start": 0.0}
            for i, ln in enumerate(sc["lines"]):
                lid = ln.get("id") or f"s{i}"
                lines.append({"i": i, "id": lid, "text": ln["text"], "start": i * 3.0, "dur": 2.5, "words": []})
                cues[lid] = cues[f"L{i}"] = i * 3.0
            cues["end"] = len(lines) * 3.0
            with open(os.path.join(pub, "scenario.json"), "w", encoding="utf-8") as f:
                json.dump(sc, f, ensure_ascii=False)
            with open(os.path.join(pub, "timeline.json"), "w", encoding="utf-8") as f:
                json.dump({"fps": 30, "lang": "ru", "total": cues["end"] + 2, "lines": lines, "cues": cues}, f, ensure_ascii=False)
        msgs = [m for m in shot.get("messages", []) if isinstance(m, dict)][:3]
        data = {"variant": variant, "contact": str(shot.get("contact") or "Неизвестный")[:24],
                "sub": str(shot.get("sub") or "в сети")[:12],
                "messages": [{k: str(v)[:80] for k, v in m.items() if k in ("from", "text", "link", "file")} for m in msgs],
                "flags": [{"msg": int(f.get("msg", 0)), "text": str(f.get("text", ""))[:22]}
                          for f in shot.get("flags", [])[:3] if isinstance(f, dict) and 0 <= int(f.get("msg", 0)) < len(msgs)],
                "footer": footer_text,
                "channel": (CONFIG.get("video") or {}).get("socials", [""])[0].split(": ")[-1] if (CONFIG.get("video") or {}).get("socials") else ""}
        with open(os.path.join(pub, "shot.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        out = os.path.join(vdir, "out", "shot.png")
        cmd = ["npx", "remotion", "still", "Shot", out, "--log=error"]
        if env("CHROME"):
            cmd += ["--browser-executable", env("CHROME")]
        subprocess.run(cmd, cwd=vdir, check=True, timeout=300)
        return out
    except Exception as ex:
        log(f"⚠️ Картинка не собралась: {type(ex).__name__}: {ex}")
        return None


def upload_media(path):
    """Картинку — в ветку media репозитория (один коммит со свежими файлами). Публичная ссылка или None."""
    repo, token = env("GITHUB_REPOSITORY"), env("GITHUB_TOKEN")
    if not (repo and token and path):
        return None
    name = local_now().strftime("%Y%m%d-%H%M%S") + ".png"
    tmp = os.path.join("/tmp", "media-" + name)
    remote = f"https://x-access-token:{token}@github.com/{repo}.git"
    try:
        r = subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", "media", remote, tmp], capture_output=True)
        if r.returncode:
            os.makedirs(tmp, exist_ok=True)
        shutil.rmtree(os.path.join(tmp, ".git"), ignore_errors=True)
        files = sorted(f for f in os.listdir(tmp) if f.endswith(".png"))
        for old in files[:-40]:  # храним 40 последних
            os.remove(os.path.join(tmp, old))
        shutil.copy(path, os.path.join(tmp, name))
        cmds = [["git", "init", "-q", "-b", "media"], ["git", "add", "-A"],
                ["git", "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                 "commit", "-q", "-m", "media"], ["git", "push", "-qf", remote, "media"]]
        for c in cmds:
            subprocess.run(c, cwd=tmp, check=True, capture_output=True)
        return f"https://raw.githubusercontent.com/{repo}/media/{name}"
    except Exception as ex:
        log(f"⚠️ Картинка не загрузилась: {type(ex).__name__}")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def post_one(state, dry):
    """Один пост по плану. True — опубликовано."""
    global FORMAT
    FORMAT = pick_format(state)
    log(f"Формат поста: {dict(featured='Схема дня', flash='Молния', full='разбор')[FORMAT]}")
    result = run_once(CONFIG, state)
    if not result:
        if LLM_ERRORS:
            raise SystemExit("ИИ не ответил, пост не опубликован. Последняя ошибка: " + LLM_ERRORS[-1])
        log("Публиковать нечего — пропускаю этот запуск.")
        return False

    text, preview, used, meta, category = result
    log("\n──────── пост ────────\n" + text + "\n──────────────────────")
    big = None
    if meta.get("shot"):
        log("Картинка: " + json.dumps(meta["shot"], ensure_ascii=False))
        big = upload_media(render_shot(meta["shot"]))
        log(f"Картинка: {big or 'не получилась — пост выйдет без неё'}")
    if dry:
        log("Тестовый режим: пост не отправлен, список опубликованного не изменён.")
        return False
    msg_id = send_post(text, big or preview, silent=is_silent(category), state=state, large=bool(big))
    if FORMAT == "featured" and category in ("CIS", "WORLD"):
        state["featured_day"] = local_now().date().isoformat()
    mark_posted(state, used, category, meta)
    # последние посты целиком (~8 дней) — из них раз в несколько дней выбирается пост для ролика (antiscam/video)
    state.setdefault("recent_posts", []).append({
        "id": local_now().strftime("%Y%m%d-%H%M%S"), "ts": now_utc().isoformat(), "category": category,
        "title": (used[0].get("title") if used else "") or "", "link": (used[0].get("link") if used else "") or "",
        "scheme": meta.get("scheme"), "country": meta.get("country"), "text": text, "format": FORMAT,
        "message_id": msg_id if isinstance(msg_id, int) and not isinstance(msg_id, bool) else None})
    state["recent_posts"] = state["recent_posts"][-60:]
    for it in used:
        if it.get("manual"):
            state.setdefault("manual_done", []).append(it["manual"])
    save_state(state)
    return True


# ───────────────────────── режим --loop ─────────────────────────
# Расписание GitHub ненадёжно: запуски часто пропускаются. Поэтому каждый запуск работает
# несколько часов и публикует посты в моменты из day_slots и night_slots (config.yaml).
# Если слот пропущен, бот догоняет его с паузой catchup_gap_minutes, но только слоты
# за последние catchup_window_hours: старые пропуски (например, ночные утром) не догоняются.

def _slot_times(cfg, day):
    tz = local_tz()
    out = []
    for hhmm in list(cfg.get("day_slots") or []) + list(cfg.get("night_slots") or []):
        h, m = (int(x) for x in str(hhmm).split(":"))
        out.append(datetime(day.year, day.month, day.day, h, m, tzinfo=tz))
    return sorted(out)


# ───────────────────────── ролики: одобрение в личке ─────────────────────────
# Workflow «Antiscam video» присылает ролик админу с кнопками «Опубликовать» / «Пропустить» и
# записывает его в data/antiscam_videos.json со status=pending. Бот в режиме --loop каждые 2 минуты
# смотрит нажатия кнопок и публикует одобренный ролик в канал ответом на исходный пост.
VIDEOS_PATH = os.environ.get("VIDEOS_PATH") or os.path.join(os.path.dirname(ROOT), "data", "antiscam_videos.json")


def load_videos():
    try:
        with open(VIDEOS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_videos(videos):
    os.makedirs(os.path.dirname(VIDEOS_PATH), exist_ok=True)
    with open(VIDEOS_PATH, "w", encoding="utf-8") as f:
        json.dump(videos, f, ensure_ascii=False, indent=1)


def alert_admin(text, key="generic"):
    """Сообщение админу в личку о поломке — не чаще раза в 12 часов на один вид проблемы."""
    admin = admin_id()
    if not admin or not env("TELEGRAM_BOT_TOKEN"):
        return
    state = load_state()
    alerts = state.setdefault("alerts", {})
    last = alerts.get(key)
    if last and now_utc() - datetime.fromisoformat(last) < timedelta(hours=12):
        return
    tg_call("sendMessage", {"chat_id": admin, "text": text})
    alerts[key] = now_utc().isoformat()
    save_state(state)
    git_persist()


def admin_id():
    return str(env("ADMIN_CHAT_ID") or (CONFIG.get("video") or {}).get("admin_chat_id") or "").strip()


def publish_video(v, state):
    """Ролик в канал одним сообщением с текстом поста; исходный текстовый пост удаляется (replace).
    Старые записи с reply_to публикуются по-старому — ответом на пост."""
    chat = chat_candidates(state)[0] if chat_candidates(state) else env("TELEGRAM_CHAT_ID")
    payload = {"chat_id": chat, "video": v["file_id"], "caption": v.get("caption", ""),
               "parse_mode": "HTML", "supports_streaming": True}
    if v.get("reply_to"):
        payload["reply_parameters"] = {"message_id": v["reply_to"], "allow_sending_without_reply": True}
    _, data = tg_call("sendVideo", payload)
    if not data.get("ok") and "parse" in (data.get("description") or "").lower():
        payload["caption"] = html.unescape(re.sub(r"<[^>]+>", "", payload["caption"]))
        payload.pop("parse_mode")
        _, data = tg_call("sendVideo", payload)
    if not data.get("ok"):
        raise SystemExit(f"Ролик не опубликован: {data.get('description')}")
    if v.get("replace"):
        _, d2 = tg_call("deleteMessage", {"chat_id": chat, "message_id": v["replace"]})
        log("Исходный пост удалён — в канале остался пост с роликом" if d2.get("ok")
            else f"⚠️ Исходный пост не удалён: {d2.get('description')}")
    return data["result"]["message_id"]


def poll_approvals(state):
    """Нажатия кнопок под роликами. True — что-то изменилось (нужно сохранить)."""
    videos = load_videos()
    pending = {k: v for k, v in videos.items() if v.get("status") == "pending"}
    admin = admin_id()
    if not pending or not admin or not env("TELEGRAM_BOT_TOKEN"):
        return False
    _, data = tg_call("getUpdates", {"offset": state.get("tg_offset", 0), "timeout": 0,
                                     "allowed_updates": ALL_UPDATES})
    changed = False
    for upd in data.get("result", []) if data.get("ok") else []:
        state["tg_offset"] = upd["update_id"] + 1
        changed = True
        cq = upd.get("callback_query") or {}
        if str((cq.get("from") or {}).get("id")) != admin:
            continue
        action, _, pid = (cq.get("data") or "").partition(":")
        v = videos.get(pid)
        if not v or v.get("status") != "pending" or action not in ("vpub", "vskip"):
            tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": "Уже обработано"})
            continue
        if action == "vpub":
            try:
                v["channel_message_id"] = publish_video(v, state)
                v["status"], note = "published", "✅ Опубликовано в канале"
            except SystemExit as ex:
                note = f"⚠️ {ex}"
        else:
            v["status"], note = "skipped", "❌ Пропущено"
        v["decided_at"] = now_utc().isoformat()
        log(f"Ролик {pid}: {note}")
        tg_call("answerCallbackQuery", {"callback_query_id": cq["id"], "text": note[:190]})
        msg = cq.get("message") or {}
        if msg:
            tg_call("editMessageReplyMarkup", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                               "reply_markup": {"inline_keyboard": [[{"text": note, "callback_data": "noop:"}]]}})
    if changed:
        save_videos(videos)
    return changed


# ───────────────────────── викторина в конце недели ─────────────────────────

QUIZ_PROMPT = """Сделай викторину «Проверь себя» по разборам недели в канале о мошенничестве.
{n} вопросов. Каждый — короткая жизненная ситуация из разборов ниже («Тебе пишут…», «Звонят из банка и…»)
и вопрос, что это / что делать. 3–4 варианта ответа, один верный, неверные — правдоподобные.
Лимиты Telegram: question до 250 символов, каждый вариант до 90, explanation до 190 (почему верно, коротко).
Разные схемы в разных вопросах. Только по фактам из разборов. По-русски, на «ты».
intro — 1–2 предложения перед викториной (до 300 символов), без хэштегов.
Верни JSON: {{"intro": "...", "questions": [{{"question": "...", "options": ["...", "..."], "correct": 0, "explanation": "..."}}]}}

Разборы недели:
{posts}"""


def maybe_weekly_quiz(state, dry=False):
    """В quiz.weekday после quiz.time — викторина по постам недели (один раз в неделю). True — опубликована."""
    q = CONFIG.get("quiz") or {}
    if not q.get("enabled", True):
        return False
    now = local_now()
    hh, mm = (int(x) for x in str(q.get("time", "19:30")).split(":"))
    force = env_flag("FORCE")
    if not force and (now.weekday() != q.get("weekday", 6) or (now.hour, now.minute) < (hh, mm) or now.hour >= 23):
        return False
    week = now.strftime("%G-W%V")
    if state.get("quiz_week") == week and not force:
        return False
    since = (now_utc() - timedelta(days=7)).isoformat()
    posts = [p for p in state.get("recent_posts", []) if p.get("ts", "") >= since and p.get("category") != "TIP"]
    if len(posts) < 3:
        log("Викторина: мало разборов за неделю — пропускаю")
        state["quiz_week"] = week
        return True
    plain = lambda t: html.unescape(re.sub(r"<[^>]+>", "", t or ""))  # noqa: E731
    listing = "\n\n---\n\n".join(plain(p["text"])[:1200] for p in posts[-25:])
    data = ask_llm(QUIZ_PROMPT.format(n=q.get("questions", 3), posts=listing))
    if not data or not data.get("questions"):
        log("Викторина: ИИ не ответил — попробую позже")
        return False
    chat = chat_candidates(state)[0] if chat_candidates(state) else env("TELEGRAM_CHAT_ID")
    intro = "🧠 <b>Проверь себя: схемы недели</b>\n\n" + esc((data.get("intro") or "")[:300])
    if dry:
        log("Тестовый режим, викторина:\n" + json.dumps(data, ensure_ascii=False, indent=1))
        return False
    tg_call("sendMessage", {"chat_id": chat, "text": intro, "parse_mode": "HTML"})
    sent = 0
    for item in data["questions"][: q.get("questions", 3)]:
        opts = [str(o)[:100] for o in (item.get("options") or [])][:10]
        correct = item.get("correct", 0)
        if len(opts) < 2 or not isinstance(correct, int) or not 0 <= correct < len(opts):
            continue
        _, d = tg_call("sendPoll", {"chat_id": chat, "question": str(item.get("question", ""))[:300],
                                    "options": [{"text": o} for o in opts], "type": "quiz", "is_anonymous": True,
                                    "correct_option_id": correct, "explanation": str(item.get("explanation", ""))[:200]})
        sent += bool(d.get("ok"))
        time.sleep(2)
    log(f"Викторина недели: {sent} вопрос(ов)")
    state["quiz_week"] = week
    return True


# ───────────────────────── «Обман или правда?» ─────────────────────────
# Тренировка на примерах (inoculation): картинка-сообщение + опрос. Иногда сообщение настоящее —
# чтобы подписчики учились отличать, а не начинали бояться всего подряд.

FOR_PROMPT = """Сделай задание «Обман или правда?» для канала о мошенничестве (читатели из Кыргызстана и СНГ).
Покажи одно сообщение, которое может прийти человеку в SMS или мессенджер. {kind}
Без названий реальных банков, компаний и госорганов — пиши «Ваш банк», «Служба доставки», «Налоговая».
Ссылки — только обезвреженные (hxxps://адрес[.]com). Суммы — в сомах.
Настоящее сообщение должно выглядеть как настоящее: без ссылок для ввода данных, без просьб назвать код,
с советом позвонить по номеру на карте или зайти в приложение самому.
Объяснение — очень просто, на «ты», до 190 символов: по каким деталям это видно.
Верни JSON: {{"is_scam": true/false, "contact": "как подписан отправитель", "sub": "SMS или бот или в сети",
"messages": [1–3 сообщения: {{"from":"them","text":"до 80 символов"}} или {{"from":"them","link":"hxxps://...[.]com"}}],
"explanation": "..."}}
{recent}"""


def maybe_fake_or_real(state, dry=False):
    """В дни fake_or_real.days после времени — картинка-сообщение и опрос «Обман или правда?». True — опубликовано."""
    q = CONFIG.get("fake_or_real") or {}
    if not q.get("enabled", True):
        return False
    now = local_now()
    hh, mm = (int(x) for x in str(q.get("time", "20:00")).split(":"))
    force = env_flag("FORCE")
    if not force and (now.weekday() not in q.get("days", [1, 4]) or (now.hour, now.minute) < (hh, mm) or now.hour >= 23):
        return False
    key = now.strftime("%G-W%V-") + str(now.weekday())
    if state.get("for_day") == key and not force:
        return False
    import random
    scam = random.random() >= q.get("real_share", 0.35)  # примерно каждое третье — настоящее
    kind = ("Это ОБМАН: возьми одну из схем недели ниже и сделай правдоподобное сообщение мошенника."
            if scam else "Это НАСТОЯЩЕЕ сообщение (банк, доставка, оператор), которое выглядит тревожно, но безопасно.")
    posts = [p for p in state.get("recent_posts", []) if p.get("category") in ("CIS", "WORLD")][-10:]
    plain = lambda t: html.unescape(re.sub(r"<[^>]+>", "", t or ""))  # noqa: E731
    recent = ("Схемы недели:\n" + "\n---\n".join(plain(p["text"])[:400] for p in posts)) if scam and posts else ""
    data = ask_llm(FOR_PROMPT.format(kind=kind, recent=recent))
    if not data or not data.get("messages") or not isinstance(data.get("is_scam"), bool):
        log("«Обман или правда?»: ИИ не ответил — попробую позже")
        return False
    log("«Обман или правда?»: " + json.dumps(data, ensure_ascii=False))
    img = render_shot({"contact": data.get("contact"), "sub": data.get("sub"), "messages": data["messages"]},
                      variant="plain", footer_text="Обман или правда? Ответ — в опросе 👇")
    if dry or not img:
        if not img:
            log("«Обман или правда?»: картинка не собралась — пропускаю")
        return False
    chat = chat_candidates(state)[0] if chat_candidates(state) else env("TELEGRAM_CHAT_ID")
    token = env("TELEGRAM_BOT_TOKEN")
    with open(img, "rb") as f:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendPhoto", timeout=60,
                          data={"chat_id": chat, "parse_mode": "HTML",
                                "caption": "🤔 <b>Обман или правда?</b>\n\nТебе пришло такое сообщение. Что скажешь? Голосуй 👇"},
                          files={"photo": ("message.png", f, "image/png")})
    if not r.json().get("ok"):
        log(f"«Обман или правда?»: фото не отправилось: {r.text[:200]}")
        return False
    tg_call("sendPoll", {"chat_id": chat, "question": "Это сообщение — обман или правда?",
                         "options": [{"text": "🚨 Обман"}, {"text": "✅ Правда, можно доверять"}],
                         "type": "quiz", "is_anonymous": True, "correct_option_id": 0 if data["is_scam"] else 1,
                         "explanation": str(data.get("explanation", ""))[:200]})
    state["for_day"] = key
    return True


# ───────────────────────── дайджест недели ─────────────────────────

DIGEST_PROMPT = """Выбери 5 самых полезных схем недели для поста «Схемы недели» в канале о мошенничестве.
Разные схемы, приоритет — то, что может случиться с читателем из СНГ. Для каждой:
emoji — один подходящий эмодзи; name — короткое название схемы до 40 символов; line — суть в одной строке до 110 символов.
Верни JSON: {{"items": [{{"id": "id поста", "emoji": "📱", "name": "...", "line": "..."}}]}}

Посты недели:
{posts}"""


def maybe_weekly_digest(state, dry=False):
    """В воскресенье после digest.time — «🗓 Схемы недели»: 5 схем со ссылками на разборы. True — опубликован."""
    q = CONFIG.get("digest") or {}
    if not q.get("enabled", True):
        return False
    now = local_now()
    hh, mm = (int(x) for x in str(q.get("time", "19:00")).split(":"))
    force = env_flag("FORCE")
    if not force and (now.weekday() != q.get("weekday", 6) or (now.hour, now.minute) < (hh, mm) or now.hour >= 23):
        return False
    week = now.strftime("%G-W%V")
    if state.get("digest_week") == week and not force:
        return False
    since = (now_utc() - timedelta(days=7)).isoformat()
    posts = [p for p in state.get("recent_posts", []) if p.get("ts", "") >= since and p.get("category") != "TIP"
             and p.get("message_id")]
    if len(posts) < 3:
        log("Дайджест: мало разборов за неделю — пропускаю")
        state["digest_week"] = week
        return True
    plain = lambda t: html.unescape(re.sub(r"<[^>]+>", "", t or ""))  # noqa: E731
    listing = "\n\n".join(f"id: {p['id']}\n{plain(p['text'])[:600]}" for p in posts[-35:])
    data = ask_llm(DIGEST_PROMPT.format(posts=listing))
    by_id = {p["id"]: p for p in posts}
    items = [i for i in (data or {}).get("items", []) if i.get("id") in by_id][:5]
    if len(items) < 3:
        log("Дайджест: ИИ не ответил — попробую позже")
        return False
    user = str(q.get("channel_username") or "").lstrip("@")
    lines = []
    for n, it in enumerate(items, 1):
        mid = by_id[it["id"]]["message_id"]
        link = f' → <a href="https://t.me/{user}/{mid}">разбор</a>' if user else ""
        lines.append(f"{n}. {esc(it.get('emoji', '•'))} <b>{esc(it.get('name', ''))}</b> — {esc(it.get('line', ''))}{link}")
    quiz = CONFIG.get("quiz") or {}
    tail = f"\n\n🧠 В {quiz.get('time', '19:30')} — викторина: проверь, распознаешь ли ты эти схемы." if quiz.get("enabled", True) else ""
    text = "🗓 <b>Схемы недели: " + str(len(items)) + " главных</b>\n\n" + "\n".join(lines) + tail + "\n\n#дайджест #разбор"
    log("\n──────── дайджест ────────\n" + text)
    if dry:
        return False
    chat = chat_candidates(state)[0] if chat_candidates(state) else env("TELEGRAM_CHAT_ID")
    tg_call("sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}})
    state["digest_week"] = week
    return True


def nap(seconds, state_holder):
    """Сон с проверкой одобрений роликов каждые 2 минуты."""
    end = time.time() + seconds
    while True:
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(120, left))
        try:
            if load_videos() or os.path.exists(VIDEOS_PATH):
                git_refresh()  # новые ролики на одобрение приходят коммитом из workflow «Antiscam video»
            if maybe_weekly_digest(state_holder["state"]) | maybe_fake_or_real(state_holder["state"]):
                save_state(state_holder["state"])
                git_persist()
            if maybe_weekly_quiz(state_holder["state"]):
                save_state(state_holder["state"])
                git_persist()
            if poll_approvals(state_holder["state"]):
                save_state(state_holder["state"])
                git_persist()
        except (SystemExit, Exception) as ex:  # сбой проверки не должен ронять публикацию постов
            log(f"Проверка одобрений: {ex}")


def due_count(cfg, now=None):
    """Сколько постов должно выйти к этому моменту сегодня."""
    now = now or local_now()
    passed = [t for t in _slot_times(cfg, now) if t <= now]
    return min(cfg.get("daily_limit", len(passed)), len(passed))


def recent_due(cfg, now=None):
    """Сколько слотов прошло за последние catchup_window_hours — только их имеет смысл догонять."""
    now = now or local_now()
    window = timedelta(hours=cfg.get("catchup_window_hours", 3))
    return sum(1 for t in _slot_times(cfg, now) if now - window < t <= now)


def seconds_to_next_slot(cfg, now=None):
    now = now or local_now()
    future = [t for t in _slot_times(cfg, now) if t > now]
    if not future:
        tomorrow = (now + timedelta(days=1)).date()
        future = _slot_times(cfg, tomorrow)
    return max(60, int((future[0] - now).total_seconds()))


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def git_refresh():
    """Подтянуть свежую память бота (её могли обновить другие запуски)."""
    if env_flag("GIT_PERSIST"):
        r = git("pull", "--rebase", "--autostash", "-q")
        if r.returncode:
            log(f"git pull не удался: {r.stderr.strip()[:200]}")


def git_persist():
    """Сохранить память в репозиторий сразу после поста, а не в конце многочасового запуска."""
    if not env_flag("GIT_PERSIST"):
        return
    git("add", STATE_PATH)
    if os.path.exists(VIDEOS_PATH):
        git("add", VIDEOS_PATH)
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-q", "-m", "antiscam: update memory")
    for _ in range(3):
        if git("pull", "--rebase", "--autostash", "-q").returncode == 0 and git("push", "-q").returncode == 0:
            return
        time.sleep(5)
    log("⚠️ Не удалось сохранить память в репозиторий")


def loop(dry):
    cfg = CONFIG
    deadline = time.time() + int(env("LOOP_MINUTES", "330")) * 60
    gap = cfg.get("catchup_gap_minutes", 40) * 60
    limit = cfg.get("daily_limit", 7)
    published, errors = 0, []
    while True:
        now = local_now()
        git_refresh()
        state = load_state()
        try:  # нажатия кнопок под роликами — сразу при старте и в каждой итерации, не только во сне
            if not dry and (maybe_weekly_digest(state) | maybe_fake_or_real(state)):
                save_state(state)
                git_persist()
            if not dry and maybe_weekly_quiz(state):
                save_state(state)
                git_persist()
            if poll_approvals(state):
                save_state(state)
                git_persist()
        except (SystemExit, Exception) as ex:
            log(f"Проверка одобрений: {ex}")
        posted = sum(today_stats(state).values())
        due = min(due_count(cfg, now), posted + recent_due(cfg, now))  # старые пропуски не догоняем
        log(f"[{now:%H:%M}] опубликовано сегодня {posted}, по плану сейчас {due} (лимит {limit})")
        wait = seconds_to_next_slot(cfg, now)
        if posted < min(due, limit):
            LLM_ERRORS.clear()
            try:
                ok = post_one(state, dry)
            except SystemExit as ex:
                ok = False
                errors.append(str(ex))
                log(f"Ошибка: {ex}")
            except Exception as ex:  # один сбой не должен останавливать весь запуск
                ok = False
                errors.append(f"{type(ex).__name__}: {ex}")
                log(f"Ошибка: {type(ex).__name__}: {ex}")
            if ok:
                published += 1
                git_persist()
                if posted + 1 < min(due, limit):
                    wait = gap  # отстаём от плана — догоняем
            elif errors:
                wait = min(wait, 30 * 60)
        if dry:
            break
        if time.time() + wait > deadline:
            log("Время запуска вышло — дальше продолжит следующий запуск.")
            break
        log(f"Следующая проверка через {wait // 60} мин")
        nap(wait, {"state": state})
    log(f"Итого за запуск: {published} пост(ов)")
    if any("invalid x-api-key" in e or "authentication_error" in e for e in errors):
        alert_admin("⚠️ Бот канала не может писать посты: ключ Claude (секрет ANTHROPIC_API_KEY) недействителен. "
                    "Создай новый ключ на console.anthropic.com и обнови секрет в GitHub.", key="auth")
    if errors and not published:
        raise SystemExit("Ни одного поста, последняя ошибка: " + errors[-1])


def main(argv):
    global CONFIG
    CONFIG = load_config()
    if "--find-chat" in argv:
        return find_chat()
    if "--test-message" in argv:
        return test_message()

    dry = env_flag("DRY_RUN") or not (env("TELEGRAM_BOT_TOKEN") and env("TELEGRAM_CHAT_ID"))
    log(f"Запуск {local_now():%d.%m.%Y %H:%M}{' (тестовый режим — без отправки)' if dry else ''}")
    log(f"ИИ: {'Claude' if env('ANTHROPIC_API_KEY') else 'Gemini' if env('GEMINI_API_KEY') else 'нет ключа'}")

    if "--loop" in argv:
        return loop(dry)
    if "--for" in argv:  # «Обман или правда?» сейчас (DRY_RUN=1 — только картинка в лог)
        state = load_state()
        if maybe_fake_or_real(state, dry) and not dry:
            save_state(state)
        return
    if "--digest" in argv:  # дайджест недели сейчас (DRY_RUN=1 — только показать)
        state = load_state()
        if maybe_weekly_digest(state, dry) and not dry:
            save_state(state)
        return
    if "--quiz" in argv:  # викторина недели сейчас (для проверки: DRY_RUN=1 — только показать)
        state = load_state()
        if maybe_weekly_quiz(state, dry) and not dry:
            save_state(state)
        return
    if "--approvals" in argv:  # только обработать кнопки под роликами
        state = load_state()
        if poll_approvals(state):
            save_state(state)
        return
    post_one(load_state(), dry)


if __name__ == "__main__":
    main(sys.argv[1:])
