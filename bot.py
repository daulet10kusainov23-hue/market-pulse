import telebot
import requests
import json
import os
import threading
import time
import traceback
import sys
from telebot import apihelper, types
from tinydb import TinyDB, Query
from tinydb.storages import Storage, JSONStorage
from urllib.parse import urlparse, parse_qs, unquote
import ssl
from datetime import datetime, timedelta
import shutil
from http.server import HTTPServer, BaseHTTPRequestHandler
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from io import BytesIO

# ─── НАСТРОЙКИ ──────────────────────────────────────────
TOKEN = os.getenv("TOKEN", "")
MASTER_KEY = os.getenv("MASTER_KEY", "default123")
DEEPSEEK_KEY = os.getenv("DEEPSEEK_KEY", "")
OWNER_ID = int(os.getenv("OWNER_ID", "453561961"))
OWNER_USERNAME = "@Kusainov10"
CARD_NUMBER = "2200 7001 5852 1475"
USDT_ADDRESS = "0x0AC33B189ef7CAa33a8e4655A19318ACADD057a5"
TON_ADDRESS = "UQBpNSeDQ79erS--C-2L3YcMxCMPdB6kp2--gS-hwRM-l8B7"
FREE_DAYS = 7
FREE_SIGNALS_PER_DAY = 3
FIRST_PAYMENT_DISCOUNT = 20

bot = telebot.TeleBot(TOKEN)

# ─── ХРАНИЛИЩЕ ──────────────────────────────────────────
# Если задан DATABASE_URL (PostgreSQL: Render / Neon / Supabase), вся база TinyDB
# хранится одной JSON-строкой в таблице Postgres и переживает редеплои Render.
# Если DATABASE_URL не задан или Postgres недоступен — используется локальный JSON-файл.
DB_PATH = os.getenv("DB_PATH", "users.json")
PG_TABLE = "market_pulse_tinydb"
PG_ROW_KEY = "tinydb"


def parse_database_url(url):
    """Разбирает postgres:// / postgresql:// URL в параметры подключения pg8000."""
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("postgres", "postgresql", "postgresql+pg8000"):
        raise ValueError(f"Unsupported DATABASE_URL scheme: {parsed.scheme!r}")
    query = parse_qs(parsed.query)
    host = parsed.hostname or "localhost"
    database = unquote(parsed.path.lstrip("/")) or None
    params = {
        "user": unquote(parsed.username) if parsed.username else None,
        "password": unquote(parsed.password) if parsed.password is not None else None,
        "host": host,
        "port": parsed.port or 5432,
        "database": database,
    }
    sslmode = (query.get("sslmode") or [None])[0]
    if sslmode is None and "ssl" in query:
        sslmode = "require" if query["ssl"][0].lower() in ("true", "1", "require") else "disable"
    params["sslmode"] = (sslmode or "").lower() or None
    return params


def _ssl_context_for(sslmode):
    if sslmode in (None, "", "disable", "allow"):
        return None
    ctx = ssl.create_default_context()
    if sslmode in ("require", "prefer"):
        # Как libpq sslmode=require: шифруем, но не проверяем сертификат
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def connect_postgres(url, timeout=10):
    import pg8000.dbapi  # pure-Python драйвер, ставится на Python 3.14 без компиляции
    p = parse_database_url(url)
    sslmode = p.pop("sslmode")
    kwargs = dict(p, timeout=timeout, ssl_context=_ssl_context_for(sslmode))
    try:
        conn = pg8000.dbapi.connect(**kwargs)
    except Exception as e:
        msg = str(e).lower()
        # Провайдер требует SSL, а sslmode не указан — повторяем с SSL
        if sslmode in (None, "", "prefer", "allow") and ("ssl" in msg or "encrypt" in msg):
            kwargs["ssl_context"] = _ssl_context_for("require")
            conn = pg8000.dbapi.connect(**kwargs)
        else:
            raise
    conn.autocommit = False
    return conn


def _is_connection_error(exc):
    if isinstance(exc, (OSError, ConnectionError)):
        return True
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if "interface" in name:
        return True
    markers = ("connection", "closed", "broken pipe", "terminat", "network", "socket", "eof", "not connected", "ssl", "timeout")
    return any(m in msg for m in markers)


class PostgresStorage(Storage):
    """Потокобезопасное хранилище TinyDB поверх PostgreSQL (одна строка с JSON)."""

    def __init__(self, database_url, connector=None, table_name=PG_TABLE, row_key=PG_ROW_KEY):
        self._url = database_url
        self._connector = connector or connect_postgres
        self._table = table_name
        self._key = row_key
        self._lock = threading.RLock()
        self._conn = None
        with self._lock:
            self._connect()
            self._ensure_table()

    def _connect(self):
        self._close_conn()
        self._conn = self._connector(self._url)

    def _close_conn(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _run(self, fn):
        """Выполняет fn(conn); при любой ошибке соединения переподключается и повторяет один раз."""
        with self._lock:
            try:
                if self._conn is None:
                    self._connect()
                return fn(self._conn)
            except Exception as first:
                try:
                    if self._conn is not None:
                        self._conn.rollback()
                except Exception:
                    pass
                if not _is_connection_error(first):
                    raise
                print(f"Postgres connection error ({first!r}); reconnecting...")
                self._connect()
                self._ensure_table_raw()
                return fn(self._conn)

    def _ensure_table_raw(self):
        cur = self._conn.cursor()
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table} ("
            "key TEXT PRIMARY KEY, data TEXT NOT NULL, updated_at TIMESTAMPTZ DEFAULT NOW())"
        )
        self._conn.commit()

    def _ensure_table(self):
        with self._lock:
            self._run(lambda conn: self._ensure_table_raw())

    def read(self):
        def op(conn):
            cur = conn.cursor()
            cur.execute(f"SELECT data FROM {self._table} WHERE key = %s", (self._key,))
            row = cur.fetchone()
            conn.commit()
            return row
        with self._lock:
            row = self._run(op)
            if not row or row[0] is None:
                return None
            data = row[0]
            if isinstance(data, (bytes, bytearray, memoryview)):
                data = bytes(data).decode("utf-8")
            if isinstance(data, str):
                data = json.loads(data) if data.strip() else None
            return data

    def write(self, data):
        payload = json.dumps(data, ensure_ascii=False)
        def op(conn):
            cur = conn.cursor()
            cur.execute(
                f"INSERT INTO {self._table} (key, data, updated_at) VALUES (%s, %s, NOW()) "
                "ON CONFLICT (key) DO UPDATE SET data = EXCLUDED.data, updated_at = NOW()",
                (self._key, payload),
            )
            conn.commit()
        with self._lock:
            self._run(op)

    def close(self):
        with self._lock:
            self._close_conn()


def _seed_from_local_file(storage, path):
    """При первом подключении к пустой Postgres переносит существующий локальный users.json."""
    try:
        if storage.read() is None and os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and data:
                storage.write(data)
                print(f"Seeded PostgreSQL storage from local {path}")
    except Exception as e:
        print(f"Could not seed PostgreSQL from {path}: {e}")


def create_database():
    global DB_PATH
    DB_PATH = os.getenv("DB_PATH", "users.json")
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        try:
            storage = PostgresStorage(database_url)
            _seed_from_local_file(storage, DB_PATH)
            print("Storage: PostgreSQL (DATABASE_URL) — data persists across redeploys")
            # TinyDB вызывает storage(...) как фабрику, поэтому отдаём готовый экземпляр через обёртку
            return TinyDB(storage=lambda *a, **k: storage)
        except Exception as e:
            print(f"WARNING: DATABASE_URL is set but PostgreSQL connection failed: {e!r}. "
                  f"Falling back to local file {DB_PATH} (data will be lost on Render redeploy).")
            return TinyDB(DB_PATH, storage=JSONStorage)
    print(f"WARNING: DATABASE_URL is not set; using local JSON storage at {DB_PATH}. "
          "On Render this file is wiped on every redeploy/restart — set DATABASE_URL to a PostgreSQL database to keep users and subscriptions.")
    return TinyDB(DB_PATH, storage=JSONStorage)


DB = create_database()
USERS_DB = DB.table("users")
LANG_DB = DB.table("languages")
SIGNALS_DB = DB.table("signals")

LAST_PING_FILE = "/opt/render/project/src/last_ping.txt"
ERROR_LOG_FILE = "/opt/render/project/src/error.log"
BOT_START_TIME = time.time()

def save_ping():
    try:
        with open(LAST_PING_FILE, "w") as f:
            f.write(str(time.time()))
    except: pass

def log_error(error_text):
    try:
        with open(ERROR_LOG_FILE, "a") as f:
            f.write(f"\n{'='*50}\n{datetime.now().isoformat()}\n{error_text}\n")
    except: pass

def get_uptime():
    uptime_seconds = int(time.time() - BOT_START_TIME)
    days = uptime_seconds // 86400; hours = (uptime_seconds % 86400) // 3600
    minutes = (uptime_seconds % 3600) // 60; seconds = uptime_seconds % 60
    parts = []
    if days > 0: parts.append(f"{days} дн")
    if hours > 0: parts.append(f"{hours} ч")
    if minutes > 0: parts.append(f"{minutes} мин")
    parts.append(f"{seconds} сек")
    return " ".join(parts)

def get_last_ping():
    try:
        if os.path.exists(LAST_PING_FILE):
            with open(LAST_PING_FILE) as f:
                return float(f.read().strip())
    except:
        pass
    return time.time()

def get_bot_status():
    last_ping = get_last_ping()
    time_since_ping = time.time() - last_ping
    if time_since_ping < 60: status = "🟢 Онлайн"
    elif time_since_ping < 120: status = "🟡 Замедление"
    elif time_since_ping < 300: status = "🟠 Проблемы"
    else: status = "🔴 Офлайн"
    return {"status": status, "uptime": get_uptime(), "last_ping_seconds": int(time_since_ping)}

def is_pro(user_id):
    if user_id == OWNER_ID: return True
    User = Query()
    user = USERS_DB.get(User.id == user_id)
    if not user: return False
    return user.get("is_pro", False)

def get_signals_today(user_id):
    today = datetime.now().strftime("%Y-%m-%d")
    User = Query()
    entry = SIGNALS_DB.get((User.id == user_id) & (User.date == today))
    return entry.get("count", 0) if entry else 0

def use_signal(user_id):
    today = datetime.now().strftime("%Y-%m-%d")
    User = Query()
    entry = SIGNALS_DB.get((User.id == user_id) & (User.date == today))
    if entry:
        SIGNALS_DB.update({"count": entry["count"] + 1}, (User.id == user_id) & (User.date == today))
    else:
        SIGNALS_DB.insert({"id": user_id, "date": today, "count": 1})

WATCHLIST = ["AAPL", "TSLA", "GOOGL", "MSFT", "AMZN", "META", "NVDA", "NFLX", "AMD", "INTC"]
CRYPTO_LIST = ["bitcoin", "ethereum", "solana", "binancecoin", "ripple", "dogecoin", "cardano", "polkadot"]

US_STOCKS = {"🍎 Apple": "AAPL", "🚗 Tesla": "TSLA", "🔍 Google": "GOOGL", "📦 Amazon": "AMZN", "🪟 Microsoft": "MSFT", "🎮 NVIDIA": "NVDA", "👤 Meta": "META", "🎬 Netflix": "NFLX", "💻 AMD": "AMD", "🔷 Intel": "INTC", "🏦 JPMorgan": "JPM", "💊 Pfizer": "PFE", "🛢 Exxon": "XOM", "📱 Adobe": "ADBE", "☁️ Salesforce": "CRM"}
RU_STOCKS = {"🏦 Сбер": "https://www.tradingview.com/chart/?symbol=MOEX%3ASBER", "⛽️ Газпром": "https://www.tradingview.com/chart/?symbol=MOEX%3AGAZP", "🛢 Лукойл": "https://www.tradingview.com/chart/?symbol=MOEX%3ALKOH", "🔍 Яндекс": "https://www.tradingview.com/chart/?symbol=MOEX%3AYNDX", "💰 ВТБ": "https://www.tradingview.com/chart/?symbol=MOEX%3AVTBR", "🥇 Норникель": "https://www.tradingview.com/chart/?symbol=MOEX%3AGMKN", "🛢 Роснефть": "https://www.tradingview.com/chart/?symbol=MOEX%3AROSN", "🏪 Магнит": "https://www.tradingview.com/chart/?symbol=MOEX%3AMGNT", "⛽️ Сургутнефтегаз": "https://www.tradingview.com/chart/?symbol=MOEX%3ASNGS", "⚡️ Новатэк": "https://www.tradingview.com/chart/?symbol=MOEX%3ANVTK"}
CN_STOCKS = {"🛒 Alibaba": "BABA", "🔍 Baidu": "BIDU", "🚗 NIO": "NIO", "📦 JD.com": "JD", "🛍 Pinduoduo": "PDD", "🎮 Tencent": "TCEHY"}
EU_STOCKS = {"🇪🇺 Европа ETF": "VGK", "🇩🇪 Германия ETF": "EWG", "🇫🇷 Франция ETF": "EWQ", "🇬🇧 Англия ETF": "EWU"}
TOP_CRYPTO = {"₿ Bitcoin": "https://www.tradingview.com/chart/?symbol=BINANCE%3ABTCUSDT", "♦️ Ethereum": "https://www.tradingview.com/chart/?symbol=BINANCE%3AETHUSDT", "💎 Solana": "https://www.tradingview.com/chart/?symbol=BINANCE%3ASOLUSDT", "🟠 BNB": "https://www.tradingview.com/chart/?symbol=BINANCE%3ABNBUSDT", "🔷 XRP": "https://www.tradingview.com/chart/?symbol=BINANCE%3AXRPUSDT", "🐶 Dogecoin": "https://www.tradingview.com/chart/?symbol=BINANCE%3ADOGEUSDT"}
INDICES = {"🇺🇸 S&P 500": "SPY", "📊 NASDAQ": "QQQ", "🏛 Dow Jones": "DIA", "🇷🇺 MOEX": "IMOEX.ME"}

LANG = {
    "ru": {
        "name": "🇷🇺 Русский", "choose": "🌐 Выберите язык:", "lang_set": "Язык: Русский",
        "sub_expired": "⛔ Подписка истекла.", "wrong_key": "⛔ Неверный ключ.",
        "welcome_no_access": "👋 *Market Pulse*\n\nДоступ по подписке.\n📱 {owner}",
        "welcome_trial": "👋 *Привет, {name}!*\n🎁 Пробный период: {days} дн.\n🤖 ИИ-сигналов: {sig_limit}/день\n🔓 PRO — безлимит + утренняя сводка + сравнение",
        "welcome_back": "👋 *С возвращением, {name}!*\n💳 Подписка: *{days}* дн.\n{pro_status}",
        "profile": "👤 ID: `{uid}`\nПодписка: *{days}* дн.\nСтатус: {pro_status}\nИИ-сигналов: {sig_today}/{sig_limit}\nВладелец: {owner}",
        "price": "*{name}*\n💰 ${price:.2f} {emoji} {change:+.2f}%",
        "rsi": "📈 *RSI {ticker}*\n💰 ${price:.2f}\n📊 RSI: *{rsi}* {signal}",
        "chart": "📉 *{ticker}*\n💰 ${price:.2f}\n[📊 TradingView]({link})",
        "alert_set": "🔔 {ticker} на ${target:.2f} установлен!",
        "no_alerts": "🔔 Нет алертов.", "alerts_list": "🔔 *Алерты:*\n\n", "del_alert": "✅ {ticker} удалён",
        "stock_list": "📋 *Акции:*\n\n", "crypto_list": "🪙 *Крипта:*\n\n",
        "gainers": "🚀 *Рост:*\n\n", "losers": "📉 *Падение:*\n\n",
        "potential": "🔮 *Потенциал:*\n\n", "crypto_potential": "🔮 *Крипто потенциал:*\n\n",
        "news": "📰 *Новости:*\n\n", "no_news": "😴 Нет движений.", "no_candidates": "🔮 Нет кандидатов.",
        "help": """ℹ️ *Market Pulse — помощь*

🤖 *ИИ-Сигнал* — DeepSeek AI анализ + график + TradingView
🆓 3 сигнала/день | 🔓 PRO — безлимит

🌅 *Утренняя сводка* — сигнал дня, топ-3 роста/падения (🔓 PRO)
📊 *Сравнение* — сравнить несколько тикеров (🔓 PRO)

🔥 *Топ рынка* — сводка рынка, акции США, РФ, Китая, Европы, крипто-топ
📊 *Цена* — текущая цена любого тикера
📋 *Акции* — 10 популярных акций
🚀 *Рост* — топ-5 роста | 📉 *Падение* — топ-5 падения
🔮 *Потенциал* — низкий RSI | 📰 *Новости* — акции на новостях
📈 *RSI* — индикатор | 📉 *График* — TradingView
🪙 *Крипта* — курс, список | 🔔 *Алерты* — уведомления
👤 *Профиль* — ID, подписка | 💳 *Подписка* — тарифы
🌐 *Язык* — RU/EN | 📡 */status* — статус""",
        "enter_ticker": "Введи тикер:", "wrong_ticker": "❌ Неверный тикер",
        "use_buttons": "Используй меню.", "main_menu": "Главное меню", "crypto_menu": "🪙 Крипта",
        "searching_news": "📰 Ищу новости...",
        "activated": "✅ {uid} активирован на {days} дн.", "notify_activated": "✅ Подписка продлена на {days} дней!",
        "users_list": "👥 *Пользователи:*\n\n",
        "subscription_info": "💳 *Подписка Market Pulse*\n\nОсталось: *{days}* дн.\n{pro_status}\n\nВыберите способ оплаты:",
        "market_summary": "📊 *Сводка рынка*\n\n", "hype_of_day": "🚀 *Хайп дня*\n\n",
        "signal_of_day": "🎯 *Сигнал дня*\n\n", "top_market_title": "🔥 *Топ рынка*\n\nВыберите раздел:",
        "bot_status": "📡 *Статус бота*\n\nСтатус: {status}\nАптайм: {uptime}",
        "ai_signal": "🤖 *ИИ-сигнал для {ticker}*\n\nЦена: ${price:.2f} {emoji}\n📊 RSI: {rsi}\n📈 MACD: {macd}\n📰 Новости: {news_count} шт.\n\n🧠 *DeepSeek AI:*\n{analysis}\n\n📉 [TradingView]({link})",
        "ai_analyzing": "🤖 Анализирую {ticker}...",
        "signal_limit": "⚠️ Лимит ИИ-сигналов исчерпан ({limit}/{limit}).\n🔓 PRO — безлимит: /subscribe",
        "compare_title": "📊 *Сравнение тикеров*\n\n",
        "compare_pro_only": "🔓 Сравнение доступно только в PRO-версии.\n/subscribe",
        "morning_digest": """🌅 *Утренняя сводка Market Pulse*

📊 *Индексы:*
{indices}

🚀 *Топ-3 роста:*
{gainers}

📉 *Топ-3 падения:*
{losers}

🎯 *Сигнал дня:* {signal}

💡 *Совет:* следите за RSI ниже 30 — потенциал роста""",
        "morning_digest_pro": "🔓 Утренняя сводка доступна только в PRO-версии.\n/subscribe",
        "reminder_3days": "⏰ Ваш пробный период заканчивается через 3 дня!\n🔓 PRO со скидкой {discount}% при первой оплате!\n/subscribe",
        "btn_top_market": "🔥 Топ рынка", "btn_market_summary": "📊 Сводка рынка",
        "btn_hype_day": "🚀 Хайп дня", "btn_signal_day": "🎯 Сигнал дня",
        "btn_us_stocks": "🇺🇸 Акции США", "btn_ru_stocks": "🇷🇺 Акции РФ",
        "btn_cn_stocks": "🇨🇳 Акции Китая", "btn_eu_stocks": "🇪🇺 Акции Европы", "btn_crypto_top": "🪙 Крипто-топ",
        "btn_price": "📊 Цена", "btn_stocks": "📋 Акции", "btn_gainers": "🚀 Рост", "btn_losers": "📉 Падение",
        "btn_potential": "🔮 Потенциал", "btn_news": "📰 Новости", "btn_rsi": "📈 RSI", "btn_chart": "📉 График",
        "btn_crypto": "🪙 Крипта", "btn_alerts": "🔔 Алерты", "btn_profile": "👤 Профиль",
        "btn_subscribe": "💳 Подписка", "btn_help": "ℹ️ Помощь", "btn_lang": "🌐 Язык",
        "btn_crypto_price": "🪙 Курс", "btn_crypto_list": "📋 Список", "btn_crypto_potential": "🔮 Потенциал",
        "btn_back": "🔙 Назад",
        "btn_morning": "🌅 Утренняя сводка",
        "btn_compare": "📊 Сравнение",
        "btn_tariff_30": "📅 30 дн. — 299₽", "btn_tariff_90": "📅 90 дн. — 699₽",
        "btn_tariff_365": "📅 365 дн. — 1999₽", "btn_card_pay": "💳 Банковская карта (РФ)",
        "btn_crypto_pay": "🪙 Криптовалюта (USDT)", "btn_ton_pay": "💎 Telegram Wallet (TON)",
        "btn_back_sub": "🔙 Назад", "crypto_tariff_30": "🪙 30 дн. — 10 USDT",
        "crypto_tariff_90": "🪙 90 дн. — 25 USDT", "crypto_tariff_365": "🪙 365 дн. — 70 USDT",
        "ton_tariff_30": "💎 30 дн. — 10 TON", "ton_tariff_90": "💎 90 дн. — 25 TON",
        "ton_tariff_365": "💎 365 дн. — 70 TON",
        "tariff_30_card": "📅 *30 дней — 299₽*\n\n💳 Карта: `{card}`\n\n⚠️ Переведите 299₽, комментарий: *«Market Pulse 30 дней»*\nСкриншот + ID → {owner}",
        "tariff_90_card": "📅 *90 дней — 699₽*\n\n💳 Карта: `{card}`\n\n⚠️ Переведите 699₽, комментарий: *«Market Pulse 90 дней»*\nСкриншот + ID → {owner}",
        "tariff_365_card": "📅 *365 дней — 1999₽*\n\n💳 Карта: `{card}`\n\n⚠️ Переведите 1999₽, комментарий: *«Market Pulse 365 дней»*\nСкриншот + ID → {owner}",
        "tariff_30_usdt": "🪙 *30 дней — 10 USDT*\n\n📤 USDT (ERC-20): `{usdt}`\n\n⚠️ Отправьте 10 USDT. Скриншот + ID → {owner}",
        "tariff_90_usdt": "🪙 *90 дней — 25 USDT*\n\n📤 USDT (ERC-20): `{usdt}`\n\n⚠️ Отправьте 25 USDT. Скриншот + ID → {owner}",
        "tariff_365_usdt": "🪙 *365 дней — 70 USDT*\n\n📤 USDT (ERC-20): `{usdt}`\n\n⚠️ Отправьте 70 USDT. Скриншот + ID → {owner}",
        "tariff_30_ton": "💎 *30 дней — 10 TON*\n\n📤 Telegram Wallet: `{ton}`\n\n⚠️ Отправьте 10 TON. Скриншот + ID → {owner}",
        "tariff_90_ton": "💎 *90 дней — 25 TON*\n\n📤 Telegram Wallet: `{ton}`\n\n⚠️ Отправьте 25 TON. Скриншот + ID → {owner}",
        "tariff_365_ton": "💎 *365 дней — 70 TON*\n\n📤 Telegram Wallet: `{ton}`\n\n⚠️ Отправьте 70 TON. Скриншот + ID → {owner}",
    },
    "en": {
        "name": "🇬🇧 English", "choose": "🌐 Choose language:", "lang_set": "Language: English",
        "sub_expired": "⛔ Subscription expired.", "wrong_key": "⛔ Invalid key.",
        "welcome_no_access": "👋 *Market Pulse*\n\nSubscription access.\n📱 {owner}",
        "welcome_trial": "👋 *Hello, {name}!*\n🎁 Trial: {days} days.\n🤖 AI signals: {sig_limit}/day\n🔓 PRO — unlimited + digest + compare",
        "welcome_back": "👋 *Welcome back, {name}!*\n💳 Subscription: *{days}* days\n{pro_status}",
        "profile": "👤 ID: `{uid}`\nSubscription: *{days}* days\nStatus: {pro_status}\nAI signals: {sig_today}/{sig_limit}\nOwner: {owner}",
        "price": "*{name}*\n💰 ${price:.2f} {emoji} {change:+.2f}%",
        "rsi": "📈 *RSI {ticker}*\n💰 ${price:.2f}\n📊 RSI: *{rsi}* {signal}",
        "chart": "📉 *{ticker}*\n💰 ${price:.2f}\n[📊 TradingView]({link})",
        "alert_set": "🔔 {ticker} at ${target:.2f} set!",
        "no_alerts": "🔔 No alerts.", "alerts_list": "🔔 *Alerts:*\n\n", "del_alert": "✅ {ticker} removed",
        "stock_list": "📋 *Stocks:*\n\n", "crypto_list": "🪙 *Crypto:*\n\n",
        "gainers": "🚀 *Gainers:*\n\n", "losers": "📉 *Losers:*\n\n",
        "potential": "🔮 *Potential:*\n\n", "crypto_potential": "🔮 *Crypto Potential:*\n\n",
        "news": "📰 *News:*\n\n", "no_news": "😴 No movements.", "no_candidates": "🔮 No candidates.",
        "help": """ℹ️ *Market Pulse — Help*

🤖 *AI Signal* — DeepSeek AI + chart + TradingView
🆓 3/day | 🔓 PRO — unlimited

🌅 *Morning Digest* — signal + top 3 gainers/losers (🔓 PRO)
📊 *Compare* — compare tickers (🔓 PRO)

🔥 *Top Market* — summary, US/RU/CN/EU stocks, crypto
📊 *Price* — any ticker | 📋 *Stocks* — top 10
🚀 *Gainers* — top 5 | 📉 *Losers* — top 5
🔮 *Potential* — low RSI | 📰 *News* — news movers
📈 *RSI* — indicator | 📉 *Chart* — TradingView
🪙 *Crypto* — rates | 🔔 *Alerts* — notifications
👤 *Profile* — ID, sub | 💳 *Subscribe* — plans
🌐 *Language* — RU/EN | 📡 */status* — bot status""",
        "enter_ticker": "Enter ticker:", "wrong_ticker": "❌ Invalid ticker",
        "use_buttons": "Use menu.", "main_menu": "Main menu", "crypto_menu": "🪙 Crypto",
        "searching_news": "📰 Searching...",
        "activated": "✅ {uid} activated for {days} days.", "notify_activated": "✅ Subscription extended!",
        "users_list": "👥 *Users:*\n\n",
        "subscription_info": "💳 *Subscription*\n\nLeft: *{days}* days\n{pro_status}\n\nChoose payment:",
        "market_summary": "📊 *Market Summary*\n\n", "hype_of_day": "🚀 *Hype of the Day*\n\n",
        "signal_of_day": "🎯 *Signal of the Day*\n\n", "top_market_title": "🔥 *Top Market*\n\nSelect:",
        "bot_status": "📡 *Bot Status*\n\nStatus: {status}\nUptime: {uptime}",
        "ai_signal": "🤖 *AI Signal for {ticker}*\n\nPrice: ${price:.2f} {emoji}\n📊 RSI: {rsi}\n📈 MACD: {macd}\n📰 News: {news_count}\n\n🧠 *DeepSeek AI:*\n{analysis}\n\n📉 [TradingView]({link})",
        "ai_analyzing": "🤖 Analyzing {ticker}...",
        "signal_limit": "⚠️ Signal limit reached ({limit}/{limit}).\n🔓 PRO — unlimited: /subscribe",
        "compare_title": "📊 *Compare Tickers*\n\n",
        "compare_pro_only": "🔓 Compare is PRO only.\n/subscribe",
        "morning_digest": """🌅 *Morning Digest*

📊 *Indices:* {indices}
🚀 *Top 3 Gainers:* {gainers}
📉 *Top 3 Losers:* {losers}
🎯 *Signal of Day:* {signal}""",
        "morning_digest_pro": "🔓 Morning digest is PRO only.\n/subscribe",
        "reminder_3days": "⏰ Trial ends in 3 days!\n🔓 PRO with {discount}% off!\n/subscribe",
        "btn_top_market": "🔥 Top Market", "btn_market_summary": "📊 Summary",
        "btn_hype_day": "🚀 Hype", "btn_signal_day": "🎯 Signal",
        "btn_us_stocks": "🇺🇸 US", "btn_ru_stocks": "🇷🇺 RU", "btn_cn_stocks": "🇨🇳 CN", "btn_eu_stocks": "🇪🇺 EU",
        "btn_crypto_top": "🪙 Crypto", "btn_price": "📊 Price", "btn_stocks": "📋 Stocks",
        "btn_gainers": "🚀 Gainers", "btn_losers": "📉 Losers",
        "btn_potential": "🔮 Potential", "btn_news": "📰 News", "btn_rsi": "📈 RSI", "btn_chart": "📉 Chart",
        "btn_crypto": "🪙 Crypto", "btn_alerts": "🔔 Alerts", "btn_profile": "👤 Profile",
        "btn_subscribe": "💳 Subscribe", "btn_help": "ℹ️ Help", "btn_lang": "🌐 Language",
        "btn_crypto_price": "🪙 Price", "btn_crypto_list": "📋 List", "btn_crypto_potential": "🔮 Potential",
        "btn_back": "🔙 Back", "btn_morning": "🌅 Digest", "btn_compare": "📊 Compare",
        "btn_tariff_30": "📅 30 d. — 299₽", "btn_tariff_90": "📅 90 d. — 699₽",
        "btn_tariff_365": "📅 365 d. — 1999₽", "btn_card_pay": "💳 Card", "btn_crypto_pay": "🪙 USDT",
        "btn_ton_pay": "💎 TON", "btn_back_sub": "🔙 Back",
        "crypto_tariff_30": "🪙 30 d. — 10 USDT", "crypto_tariff_90": "🪙 90 d. — 25 USDT",
        "crypto_tariff_365": "🪙 365 d. — 70 USDT", "ton_tariff_30": "💎 30 d. — 10 TON",
        "ton_tariff_90": "💎 90 d. — 25 TON", "ton_tariff_365": "💎 365 d. — 70 TON",
        "tariff_30_card": "📅 *30 days — 299₽*\n\n💳 Card: `{card}`\n\n⚠️ Transfer 299₽, comment: *«Market Pulse 30 days»*\nScreenshot + ID → {owner}",
        "tariff_90_card": "📅 *90 days — 699₽*\n\n💳 Card: `{card}`\n\n⚠️ Transfer 699₽, comment: *«Market Pulse 90 days»*\nScreenshot + ID → {owner}",
        "tariff_365_card": "📅 *365 days — 1999₽*\n\n💳 Card: `{card}`\n\n⚠️ Transfer 1999₽, comment: *«Market Pulse 365 days»*\nScreenshot + ID → {owner}",
        "tariff_30_usdt": "🪙 *30 days — 10 USDT*\n\n📤 USDT: `{usdt}`\n\n⚠️ Send 10 USDT. Screenshot + ID → {owner}",
        "tariff_90_usdt": "🪙 *90 days — 25 USDT*\n\n📤 USDT: `{usdt}`\n\n⚠️ Send 25 USDT. Screenshot + ID → {owner}",
        "tariff_365_usdt": "🪙 *365 days — 70 USDT*\n\n📤 USDT: `{usdt}`\n\n⚠️ Send 70 USDT. Screenshot + ID → {owner}",
        "tariff_30_ton": "💎 *30 days — 10 TON*\n\n📤 Wallet: `{ton}`\n\n⚠️ Send 10 TON. Screenshot + ID → {owner}",
        "tariff_90_ton": "💎 *90 days — 25 TON*\n\n📤 Wallet: `{ton}`\n\n⚠️ Send 25 TON. Screenshot + ID → {owner}",
        "tariff_365_ton": "💎 *365 days — 70 TON*\n\n📤 Wallet: `{ton}`\n\n⚠️ Send 70 TON. Screenshot + ID → {owner}",
    },
}

def get_user_lang(uid):
    User = Query(); entry = LANG_DB.get(User.id == uid)
    return LANG.get(entry.get("lang"), LANG["ru"]) if entry else None

def set_user_lang(uid, code):
    User = Query(); LANG_DB.upsert({"id": uid, "lang": code}, User.id == uid)

def get_lang(message):
    lang = get_user_lang(message.from_user.id)
    if lang: return lang
    return LANG["ru"] if message.from_user.language_code and message.from_user.language_code.startswith("ru") else LANG["en"]

def lang_menu():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton("🇷🇺 Русский", callback_data="lang_ru"), types.InlineKeyboardButton("🇬🇧 English", callback_data="lang_en"))
    return markup

def is_allowed(user_id):
    if user_id == OWNER_ID: return True
    User = Query(); user = USERS_DB.get(User.id == user_id)
    if not user: return False
    return datetime.fromisoformat(user["expires"]) > datetime.now()

def register_user(user_id):
    User = Query()
    if not USERS_DB.get(User.id == user_id):
        USERS_DB.insert({"id": user_id, "expires": (datetime.now() + timedelta(days=FREE_DAYS)).isoformat(), "is_pro": False, "pending_trial_welcome": True})
        return True
    return False

def days_left(user_id):
    User = Query(); user = USERS_DB.get(User.id == user_id)
    if user: return max(0, (datetime.fromisoformat(user["expires"]) - datetime.now()).days)
    return 0

def extend_user(user_id, days, pro=False):
    User = Query(); user = USERS_DB.get(User.id == user_id)
    if user:
        current = datetime.fromisoformat(user["expires"])
        if current < datetime.now(): current = datetime.now()
        USERS_DB.update({"expires": (current + timedelta(days=days)).isoformat(), "is_pro": pro}, User.id == user_id)
    else:
        USERS_DB.insert({"id": user_id, "expires": (datetime.now() + timedelta(days=days)).isoformat(), "is_pro": pro})

def get_price(ticker):
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, params={"range": "2d", "interval": "1d"}, timeout=5)
        data = r.json()["chart"]["result"][0]; prices = data["indicators"]["quote"][0]["close"]
        current = data["meta"]["regularMarketPrice"]; prev = prices[-2] if len(prices) >= 2 and prices[-2] else current
        return {"price": current, "change": ((current - prev) / prev) * 100 if prev else 0}
    except: return None

def get_price_history(ticker, days=30):
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, params={"range": f"{days}d", "interval": "1d"}, timeout=5)
        data = r.json()["chart"]["result"][0]
        dates = [datetime.fromtimestamp(ts) for ts in data["timestamp"]]
        return dates, data["indicators"]["quote"][0]["close"]
    except: return [], []

def get_crypto_price_coingecko(coin_id):
    try:
        r = requests.get(f"https://api.coingecko.com/api/v3/simple/price?ids={coin_id}&vs_currencies=usd&include_24hr_change=true", timeout=5).json()
        d = r[coin_id]; return {"price": d["usd"], "change": d["usd_24h_change"]}
    except: return None

def get_rsi(ticker, period=14):
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        data = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, params={"range": "3mo", "interval": "1d"}, timeout=5).json()
        closes = [c for c in data["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c is not None]
        if len(closes) < period + 1: return 50
        gains, losses = [], []
        for i in range(1, len(closes)):
            diff = closes[i] - closes[i-1]; gains.append(diff if diff > 0 else 0); losses.append(-diff if diff < 0 else 0)
        avg_gain = sum(gains[-period:]) / period; avg_loss = sum(losses[-period:]) / period
        if avg_loss == 0: return 100
        return round(100 - (100 / (1 + avg_gain / avg_loss)), 1)
    except: return 50

def get_macd(ticker):
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
        data = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, params={"range": "3mo", "interval": "1d"}, timeout=5).json()
        closes = [c for c in data["chart"]["result"][0]["indicators"]["quote"][0]["close"] if c is not None]
        if len(closes) < 26: return "нет данных"
        ema12 = sum(closes[-12:]) / 12; ema26 = sum(closes[-26:]) / 26
        return "↑ бычий" if (ema12 - ema26) > ((ema12 - ema26) * 2) / 3 else "↓ медвежий"
    except: return "нет данных"

def get_news(ticker):
    try:
        return requests.get(f"https://query1.finance.yahoo.com/v1/finance/search?q={ticker}", headers={"User-Agent": "Mozilla/5.0"}, timeout=5).json().get("news", [])[:3]
    except: return []

def get_chart_link(ticker):
    return f"https://www.tradingview.com/chart/?symbol=NASDAQ%3A{ticker}"

def generate_signal_chart(ticker, dates, closes, recommendation):
    if not dates or not closes: return None
    valid = [(d, c) for d, c in zip(dates, closes) if c is not None]
    if len(valid) < 5: return None
    dates, closes = zip(*valid)
    plt.figure(figsize=(10, 5))
    plt.plot(dates, closes, color='#38bdf8', linewidth=2, label=ticker)
    if "ПОКУПАТЬ" in recommendation.upper() or "BUY" in recommendation.upper():
        color, arrow, label = '#22c55e', '▲', 'СИГНАЛ: ПОКУПАТЬ'
    elif "ПРОДАВАТЬ" in recommendation.upper() or "SELL" in recommendation.upper():
        color, arrow, label = '#ef4444', '▼', 'СИГНАЛ: ПРОДАВАТЬ'
    else:
        color, arrow, label = '#f59e0b', '◆', 'СИГНАЛ: ДЕРЖАТЬ'
    plt.scatter(dates[-1], closes[-1], color=color, s=200, marker='D', zorder=5, label=label)
    plt.annotate(f'{arrow} {label}', (dates[-1], closes[-1]), textcoords="offset points", xytext=(0, 20), ha='center', fontsize=12, color=color, fontweight='bold')
    plt.title(f'Market Pulse — {ticker}', fontsize=14, color='#e2e8f0'); plt.xlabel('Дата', color='#94a3b8'); plt.ylabel('Цена ($)', color='#94a3b8')
    plt.grid(alpha=0.2, color='#94a3b8'); plt.legend(); plt.gca().set_facecolor('#0f172a'); plt.gcf().set_facecolor('#0f172a')
    for spine in ['top', 'right']: plt.gca().spines[spine].set_visible(False)
    plt.gca().spines['bottom'].set_color('#334155'); plt.gca().spines['left'].set_color('#334155')
    plt.gca().xaxis.set_major_formatter(mdates.DateFormatter('%d.%m')); plt.gca().tick_params(colors='#94a3b8')
    plt.tight_layout(); buf = BytesIO(); plt.savefig(buf, format='png', dpi=100, facecolor='#0f172a'); buf.seek(0); plt.close()
    return buf

def deepseek_analysis(ticker, price, rsi, macd, news_list, extended=False):
    if not DEEPSEEK_KEY: return "⚠️ API не настроен."
    news_text = "".join(f"- {n.get('title', '')[:100]}\n" for n in news_list[:3])
    prompt = f"""Ты — финансовый аналитик. {'Дай расширенный анализ' if extended else 'Дай краткую рекомендацию'} по активу {ticker}.
Цена: ${price:.2f}, RSI: {rsi}, MACD: {macd}, Новости: {news_text or 'Нет'}
Ответь: РЕКОМЕНДАЦИЯ: [ПОКУПАТЬ/ПРОДАВАТЬ/ДЕРЖАТЬ]
ПРИЧИНА: [1-2 предложения]{' ОБЪЁМ: [оценка]' if extended else ''}
РИСК: [низкий/средний/высокий]
ГОРИЗОНТ: [краткосрочный/среднесрочный/долгосрочный]"""
    try:
        r = requests.post("https://api.deepseek.com/v1/chat/completions", headers={"Authorization": f"Bearer {DEEPSEEK_KEY}", "Content-Type": "application/json"}, json={"model": "deepseek-chat", "messages": [{"role": "user", "content": prompt}], "max_tokens": 300 if extended else 200, "temperature": 0.3}, timeout=20)
        data = r.json()
        return data["choices"][0]["message"]["content"].strip() if "choices" in data else "⚠️ Ошибка."
    except: return "⚠️ Сервис недоступен."

# ─── КОМАНДЫ ────────────────────────────────────────────
@bot.message_handler(commands=['status'])
def cmd_status(message):
    lang = get_lang(message); s = get_bot_status()
    bot.reply_to(message, lang["bot_status"].format(status=s["status"], uptime=s["uptime"]), parse_mode="Markdown")

@bot.message_handler(commands=['activate'])
def cmd_activate(message):
    lang = get_lang(message)
    try:
        p = message.text.split()
        if p[1] != MASTER_KEY: bot.reply_to(message, lang["wrong_key"]); return
        uid = int(p[2]); days = int(p[3]) if len(p) > 3 else 30
        extend_user(uid, days, pro=True)
        bot.reply_to(message, lang["activated"].format(uid=uid, days=days))
        bot.send_message(uid, lang["notify_activated"].format(days=days))
    except: bot.reply_to(message, "❌ /activate KEY ID DAYS")

@bot.message_handler(commands=['users'])
def cmd_users(message):
    lang = get_lang(message)
    if message.text.split()[-1] != MASTER_KEY: bot.reply_to(message, "⛔"); return
    users = USERS_DB.all()
    if not users: bot.reply_to(message, "Нет пользователей."); return
    text = lang["users_list"]
    for u in users:
        exp = datetime.fromisoformat(u["expires"]); days = (exp - datetime.now()).days
        text += f"{'✅' if days > 0 else '❌'} `{u['id']}` | {max(0, days)} дн | {'🔓 PRO' if u.get('is_pro') else '🆓 Free'}\n"
    bot.send_message(message.chat.id, text, parse_mode="Markdown")

@bot.message_handler(commands=['signal'])
def cmd_signal(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message); uid = message.from_user.id
    if not is_pro(uid):
        sigs = get_signals_today(uid)
        if sigs >= FREE_SIGNALS_PER_DAY:
            bot.reply_to(message, lang["signal_limit"].format(limit=FREE_SIGNALS_PER_DAY)); return
    try:
        p = message.text.split()
        if len(p) < 2: bot.reply_to(message, "❌ /signal AAPL"); return
        ticker = p[1].upper()
        sm = bot.reply_to(message, lang["ai_analyzing"].format(ticker=ticker), parse_mode="Markdown")
        d = get_price(ticker)
        if d is None: bot.edit_message_text("❌ Неверный тикер", message.chat.id, sm.message_id); return
        rsi = get_rsi(ticker); macd = get_macd(ticker); news = get_news(ticker)
        dates, closes = get_price_history(ticker, 30)
        extended = is_pro(uid)
        analysis = deepseek_analysis(ticker, d["price"], rsi, macd, news, extended)
        buf = generate_signal_chart(ticker, dates, closes, analysis)
        emoji = "📈" if d["change"] >= 0 else "📉"
        text = lang["ai_signal"].format(ticker=ticker, emoji=emoji, price=d["price"], rsi=rsi, macd=macd, news_count=len(news), analysis=analysis, link=get_chart_link(ticker))
        if not is_pro(uid): use_signal(uid)
        if buf: bot.delete_message(message.chat.id, sm.message_id); bot.send_photo(message.chat.id, buf, caption=text, parse_mode="Markdown")
        else: bot.edit_message_text(text, message.chat.id, sm.message_id, parse_mode="Markdown", disable_web_page_preview=True)
    except Exception as e:
        log_error(f"signal: {e}")
        try: bot.edit_message_text("❌ Ошибка", message.chat.id, sm.message_id)
        except: bot.reply_to(message, "❌ Ошибка")

@bot.message_handler(commands=['compare'])
def cmd_compare(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message); uid = message.from_user.id
    if not is_pro(uid): bot.reply_to(message, lang["compare_pro_only"]); return
    try:
        parts = message.text.split()[1:]
        if len(parts) < 2: bot.reply_to(message, "❌ /compare AAPL TSLA MSFT"); return
        text = lang["compare_title"]
        for t in parts[:5]:
            d = get_price(t.upper())
            if d:
                rsi = get_rsi(t.upper()); macd = get_macd(t.upper())
                e = "📈" if d["change"] >= 0 else "📉"
                text += f"*{t.upper()}*: ${d['price']:.2f} {e} {d['change']:+.2f}% | RSI: {rsi} | MACD: {macd}\n"
            else: text += f"*{t.upper()}*: ❌\n"
        text += "━━━━━━━━━━━━━━━"
        bot.reply_to(message, text, parse_mode="Markdown")
    except: bot.reply_to(message, "❌ Ошибка")

@bot.message_handler(commands=['morning'])
def cmd_morning(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    if not is_pro(message.from_user.id): bot.reply_to(message, lang["morning_digest_pro"]); return
    indices = " ".join(f"{n}: ${get_price(t)['price']:.2f}" if get_price(t) else f"{n}: ❌" for n, t in INDICES.items())
    dl = []; 
    for t in WATCHLIST:
        d = get_price(t)
        if d: d["ticker"] = t; dl.append(d)
    dl.sort(key=lambda x: x["change"], reverse=True)
    gainers = "\n".join(f"{i}. *{d['ticker']}*: +{d['change']:.2f}%" for i, d in enumerate(dl[:3], 1))
    losers = "\n".join(f"{i}. *{d['ticker']}*: {d['change']:.2f}%" for i, d in enumerate(sorted(dl, key=lambda x: x["change"])[:3], 1))
    signal_ticker = dl[0]["ticker"] if dl else "AAPL"
    bot.reply_to(message, lang["morning_digest"].format(indices=indices, gainers=gainers, losers=losers, signal=signal_ticker), parse_mode="Markdown")

# ─── СТАРТ ──────────────────────────────────────────────
def consume_trial_welcome(user_id):
    """True один раз — для только что зарегистрированного пользователя (показать welcome_trial)."""
    User = Query(); user = USERS_DB.get(User.id == user_id)
    if user and user.get("pending_trial_welcome"):
        USERS_DB.update({"pending_trial_welcome": False}, User.id == user_id)
        return True
    return False

def send_expired_notice(uid, lang):
    """Истёкший триал/подписка: сообщаем и сразу показываем варианты оплаты."""
    bot.send_message(uid, lang["welcome_no_access"].format(owner=OWNER_USERNAME), parse_mode="Markdown")
    show_payment_options_for(uid, lang)

def send_welcome_state(uid, first_name, lang):
    if not is_allowed(uid):
        send_expired_notice(uid, lang); return
    days = days_left(uid); pro = is_pro(uid)
    if consume_trial_welcome(uid) and not pro:
        text = lang["welcome_trial"].format(name=first_name, days=FREE_DAYS, sig_limit=FREE_SIGNALS_PER_DAY)
    else:
        consume_trial_welcome(uid)
        pro_status = "🔓 PRO — безлимит + утренняя сводка + сравнение" if pro else f"🆓 Бесплатно — {FREE_SIGNALS_PER_DAY} сигналов/день"
        text = lang["welcome_back"].format(name=first_name, days=days, pro_status=pro_status)
    bot.send_message(uid, text, parse_mode="Markdown", reply_markup=main_menu(lang))

@bot.message_handler(commands=['start'])
def send_welcome(message):
    uid = message.from_user.id; save_ping()
    # Любой /start (с invite, реферальным параметром или без) открывает 7-дневный триал новому пользователю
    register_user(uid)
    existing = get_user_lang(uid)
    if not existing:
        bot.send_message(uid, "🌐 Выберите язык / Choose language:", reply_markup=lang_menu())
        return
    send_welcome_state(uid, message.from_user.first_name, existing)

def main_menu(lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton("🤖 ИИ-Сигнал"), types.KeyboardButton(lang["btn_morning"]),
        types.KeyboardButton(lang["btn_top_market"]), types.KeyboardButton(lang["btn_compare"]),
        types.KeyboardButton(lang["btn_stocks"]), types.KeyboardButton(lang["btn_gainers"]),
        types.KeyboardButton(lang["btn_losers"]), types.KeyboardButton(lang["btn_potential"]),
        types.KeyboardButton(lang["btn_news"]), types.KeyboardButton(lang["btn_rsi"]),
        types.KeyboardButton(lang["btn_chart"]), types.KeyboardButton(lang["btn_crypto"]),
        types.KeyboardButton(lang["btn_alerts"]), types.KeyboardButton(lang["btn_profile"]),
        types.KeyboardButton(lang["btn_subscribe"]), types.KeyboardButton(lang["btn_lang"]),
        types.KeyboardButton(lang["btn_help"])
    )
    return markup

def top_market_menu(lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(
        types.KeyboardButton(lang["btn_market_summary"]), types.KeyboardButton(lang["btn_hype_day"]),
        types.KeyboardButton(lang["btn_signal_day"]), types.KeyboardButton(lang["btn_us_stocks"]),
        types.KeyboardButton(lang["btn_ru_stocks"]), types.KeyboardButton(lang["btn_cn_stocks"]),
        types.KeyboardButton(lang["btn_eu_stocks"]), types.KeyboardButton(lang["btn_crypto_top"]),
        types.KeyboardButton(lang["btn_back"])
    )
    return markup

def crypto_menu(lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add(types.KeyboardButton(lang["btn_crypto_price"]), types.KeyboardButton(lang["btn_crypto_list"]), types.KeyboardButton(lang["btn_crypto_potential"]), types.KeyboardButton(lang["btn_back"]))
    return markup

@bot.callback_query_handler(func=lambda call: call.data.startswith("lang_"))
def callback_lang(call):
    uid = call.from_user.id; code = call.data.replace("lang_", "")
    set_user_lang(uid, code); lang = LANG[code]
    bot.answer_callback_query(call.id, lang["lang_set"]); bot.delete_message(uid, call.message.message_id)
    register_user(uid)  # на случай, если язык выбран без предварительного /start
    if not is_allowed(uid):
        send_expired_notice(uid, lang); return
    if consume_trial_welcome(uid) and not is_pro(uid):
        text = lang["welcome_trial"].format(name=call.from_user.first_name, days=FREE_DAYS, sig_limit=FREE_SIGNALS_PER_DAY)
        bot.send_message(uid, text, parse_mode="Markdown", reply_markup=main_menu(lang)); return
    days = days_left(uid); pro = is_pro(uid)
    pro_status = "🔓 PRO" if pro else f"🆓 Free — {FREE_SIGNALS_PER_DAY} сигналов/день"
    bot.send_message(uid, lang["welcome_back"].format(name=call.from_user.first_name, days=days, pro_status=pro_status), parse_mode="Markdown", reply_markup=main_menu(lang))

@bot.message_handler(commands=['me'])
def cmd_me(message):
    if not is_allowed(message.from_user.id):
        lang = get_lang(message)
        bot.reply_to(message, lang["sub_expired"])
        show_payment_options_for(message.from_user.id, lang)
        return
    lang = get_lang(message); uid = message.from_user.id; save_ping()
    days = days_left(uid); pro = is_pro(uid); sig_today = get_signals_today(uid)
    pro_status = "🔓 PRO" if pro else "🆓 Бесплатно"
    sig_limit = "∞" if pro else str(FREE_SIGNALS_PER_DAY)
    bot.send_message(uid, lang["profile"].format(uid=uid, days=days, pro_status=pro_status, sig_today=sig_today, sig_limit=sig_limit, owner=OWNER_USERNAME), parse_mode="Markdown", reply_markup=main_menu(lang))

@bot.message_handler(commands=['alerts'])
def cmd_alerts(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    alerts = json.load(open("alerts.json")) if os.path.exists("alerts.json") else []
    my = [a for a in alerts if a["chat_id"] == message.chat.id]
    if not my: bot.reply_to(message, lang["no_alerts"], reply_markup=main_menu(lang)); return
    text = lang["alerts_list"]
    for i, a in enumerate(my, 1):
        try: text += f"{i}. *{a['ticker']}*: target ${a['target']:.2f} | now ${get_price(a['ticker'])['price']:.2f}\n"
        except: text += f"{i}. *{a['ticker']}*: target ${a['target']:.2f}\n"
    text += "\n/delalert NUMBER"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))

@bot.message_handler(commands=['price'])
def send_price(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    try:
        t = message.text.split()[1].upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"]); return
        e = "📈" if d["change"] >= 0 else "📉"
        bot.send_message(message.chat.id, lang["price"].format(name=t, price=d["price"], emoji=e, change=d["change"]), parse_mode="Markdown", reply_markup=main_menu(lang))
    except: bot.reply_to(message, lang["wrong_ticker"])

@bot.message_handler(commands=['rsi'])
def cmd_rsi(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    try:
        t = message.text.split()[1].upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"]); return
        r = get_rsi(t); s = "🔴" if r>=70 else "🟢" if r<=30 else "⚪" if 40<=r<=60 else "🟠" if r>60 else "🟡"
        bot.send_message(message.chat.id, lang["rsi"].format(ticker=t, price=d["price"], rsi=r, signal=s), parse_mode="Markdown", reply_markup=main_menu(lang))
    except: bot.reply_to(message, lang["wrong_ticker"])

@bot.message_handler(commands=['chart'])
def cmd_chart(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    try:
        t = message.text.split()[1].upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"]); return
        bot.send_message(message.chat.id, lang["chart"].format(ticker=t, price=d["price"], link=get_chart_link(t)), parse_mode="Markdown", reply_markup=main_menu(lang), disable_web_page_preview=False)
    except: bot.reply_to(message, lang["wrong_ticker"])

@bot.message_handler(commands=['alert'])
def cmd_alert(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    try:
        p = message.text.split(); t, target = p[1].upper(), float(p[2])
        alerts = json.load(open("alerts.json")) if os.path.exists("alerts.json") else []
        alerts.append({"chat_id": message.chat.id, "ticker": t, "target": target, "direction": "above" if target > get_price(t)["price"] else "below"})
        json.dump(alerts, open("alerts.json", "w"))
        bot.reply_to(message, lang["alert_set"].format(ticker=t, target=target), reply_markup=main_menu(lang))
    except: bot.reply_to(message, "❌ /alert TICKER PRICE")

@bot.message_handler(commands=['delalert'])
def cmd_delalert(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message)
    try:
        idx = int(message.text.split()[1]) - 1
        alerts = json.load(open("alerts.json")) if os.path.exists("alerts.json") else []
        my = [a for a in alerts if a["chat_id"] == message.chat.id]
        if idx < 0 or idx >= len(my): bot.reply_to(message, "❌"); return
        removed = my[idx]; alerts.remove(removed); json.dump(alerts, open("alerts.json", "w"))
        bot.reply_to(message, lang["del_alert"].format(ticker=removed["ticker"]), reply_markup=main_menu(lang))
    except: bot.reply_to(message, "❌ /delalert NUMBER")

@bot.message_handler(commands=['lang'])
def cmd_lang(message):
    if not is_allowed(message.from_user.id): return
    lang = get_lang(message); save_ping()
    bot.send_message(message.chat.id, lang["choose"], reply_markup=lang_menu())

# ─── КНОПКИ ──────────────────────────────────────────────
@bot.message_handler(func=lambda m: True)
def handle_buttons(message):
    uid = message.from_user.id; lang = get_lang(message); save_ping()
    if message.text == lang["btn_lang"]: bot.send_message(uid, lang["choose"], reply_markup=lang_menu()); return
    if not is_allowed(uid) and not is_payment_button(message.text):
        bot.reply_to(message, lang["sub_expired"])
        show_payment_options_for(uid, lang)
        return
    t = message.text; pro = is_pro(uid)
    
    if t == "🤖 ИИ-Сигнал":
        if not pro:
            sigs = get_signals_today(uid)
            if sigs >= FREE_SIGNALS_PER_DAY: bot.reply_to(message, lang["signal_limit"].format(limit=FREE_SIGNALS_PER_DAY)); return
        msg = bot.reply_to(message, "Введи тикер (например, AAPL):", reply_markup=types.ForceReply(selective=True))
        bot.register_next_step_handler(msg, lambda m: process_signal_button(m, lang)); return
    if t == lang["btn_morning"]:
        if not pro: bot.reply_to(message, lang["morning_digest_pro"]); return
        cmd_morning(message); return
    if t == lang["btn_compare"]:
        if not pro: bot.reply_to(message, lang["compare_pro_only"]); return
        msg = bot.reply_to(message, "Введи тикеры через пробел (например, AAPL TSLA MSFT):", reply_markup=types.ForceReply(selective=True))
        bot.register_next_step_handler(msg, lambda m: process_compare_button(m, lang)); return
    
    if t == lang["btn_top_market"]: bot.send_message(uid, lang["top_market_title"], parse_mode="Markdown", reply_markup=top_market_menu(lang))
    elif t == lang["btn_stocks"]: show_watchlist(message, lang)
    elif t == lang["btn_gainers"]: show_top_gainers(message, lang)
    elif t == lang["btn_losers"]: show_top_losers(message, lang)
    elif t == lang["btn_potential"]: show_potential(message, lang)
    elif t == lang["btn_news"]: show_news_movers(message, lang)
    elif t == lang["btn_rsi"]:
        msg = bot.reply_to(message, lang["enter_ticker"], reply_markup=types.ForceReply(selective=True))
        bot.register_next_step_handler(msg, lambda m: process_rsi(m, lang))
    elif t == lang["btn_chart"]:
        msg = bot.reply_to(message, lang["enter_ticker"], reply_markup=types.ForceReply(selective=True))
        bot.register_next_step_handler(msg, lambda m: process_chart(m, lang))
    elif t == lang["btn_crypto"]: bot.send_message(uid, lang["crypto_menu"], reply_markup=crypto_menu(lang))
    elif t == lang["btn_crypto_price"]:
        msg = bot.reply_to(message, lang["enter_ticker"], reply_markup=types.ForceReply(selective=True))
        bot.register_next_step_handler(msg, lambda m: process_crypto_ticker(m, lang))
    elif t == lang["btn_crypto_list"]: show_crypto_list(message, lang)
    elif t == lang["btn_crypto_potential"]: show_crypto_potential(message, lang)
    elif t == lang["btn_alerts"]: cmd_alerts(message)
    elif t == lang["btn_profile"]: cmd_me(message)
    elif t == lang["btn_subscribe"]: show_payment_options(message, lang)
    elif t == lang["btn_help"]: bot.send_message(uid, lang["help"], parse_mode="Markdown", reply_markup=main_menu(lang))
    elif t == lang["btn_market_summary"]: show_market_summary(message, lang)
    elif t == lang["btn_hype_day"]: show_hype_of_day(message, lang)
    elif t == lang["btn_signal_day"]: show_signal_of_day(message, lang)
    elif t == lang["btn_us_stocks"]: show_stock_group(message, lang, US_STOCKS, "🇺🇸 Акции США")
    elif t == lang["btn_ru_stocks"]: show_links_group(message, lang, RU_STOCKS, "🇷🇺 Акции РФ")
    elif t == lang["btn_cn_stocks"]: show_stock_group(message, lang, CN_STOCKS, "🇨🇳 Акции Китая")
    elif t == lang["btn_eu_stocks"]: show_stock_group(message, lang, EU_STOCKS, "🇪🇺 Акции Европы")
    elif t == lang["btn_crypto_top"]: show_links_group(message, lang, TOP_CRYPTO, "🪙 Крипто-топ")
    elif t == lang["btn_back"]: bot.send_message(uid, lang["main_menu"], reply_markup=main_menu(lang))
    elif t == lang["btn_card_pay"]: show_card_tariffs(message, lang)
    elif t == lang["btn_crypto_pay"]: show_usdt_tariffs(message, lang)
    elif t == lang["btn_ton_pay"]: show_ton_tariffs(message, lang)
    elif t in [lang["btn_tariff_30"], lang["btn_tariff_90"], lang["btn_tariff_365"]]:
        days = 30 if "30" in t else 90 if "90" in t else 365
        price = 299 if days == 30 else 699 if days == 90 else 1999
        show_tariff_card(message, lang, days, price)
    elif t in [lang["crypto_tariff_30"], lang["crypto_tariff_90"], lang["crypto_tariff_365"]]:
        days = 30 if "30" in t else 90 if "90" in t else 365
        show_tariff_usdt(message, lang, days, 10 if days == 30 else 25 if days == 90 else 70)
    elif t in [lang["ton_tariff_30"], lang["ton_tariff_90"], lang["ton_tariff_365"]]:
        days = 30 if "30" in t else 90 if "90" in t else 365
        show_tariff_ton(message, lang, days, 10 if days == 30 else 25 if days == 90 else 70)
    elif t == lang["btn_back_sub"]: bot.send_message(uid, lang["main_menu"], reply_markup=main_menu(lang))
    else:
        try:
            tick = t.upper(); d = get_price(tick)
            if d is None: bot.reply_to(message, lang["use_buttons"], reply_markup=main_menu(lang)); return
            e = "📈" if d["change"]>=0 else "📉"
            bot.send_message(uid, lang["price"].format(name=tick, price=d["price"], emoji=e, change=d["change"]), parse_mode="Markdown", reply_markup=main_menu(lang))
        except: bot.reply_to(message, lang["use_buttons"], reply_markup=main_menu(lang))

def process_signal_button(message, lang):
    uid = message.from_user.id
    if not is_pro(uid):
        sigs = get_signals_today(uid)
        if sigs >= FREE_SIGNALS_PER_DAY: bot.reply_to(message, lang["signal_limit"].format(limit=FREE_SIGNALS_PER_DAY)); return
    try:
        ticker = message.text.upper(); d = get_price(ticker)
        if d is None: bot.reply_to(message, "❌ Неверный тикер", reply_markup=main_menu(lang)); return
        sm = bot.reply_to(message, lang["ai_analyzing"].format(ticker=ticker), parse_mode="Markdown")
        rsi = get_rsi(ticker); macd = get_macd(ticker); news = get_news(ticker)
        dates, closes = get_price_history(ticker, 30)
        extended = is_pro(uid)
        analysis = deepseek_analysis(ticker, d["price"], rsi, macd, news, extended)
        buf = generate_signal_chart(ticker, dates, closes, analysis)
        emoji = "📈" if d["change"] >= 0 else "📉"
        text = lang["ai_signal"].format(ticker=ticker, emoji=emoji, price=d["price"], rsi=rsi, macd=macd, news_count=len(news), analysis=analysis, link=get_chart_link(ticker))
        if not is_pro(uid): use_signal(uid)
        if buf: bot.delete_message(message.chat.id, sm.message_id); bot.send_photo(message.chat.id, buf, caption=text, parse_mode="Markdown")
        else: bot.edit_message_text(text, message.chat.id, sm.message_id, parse_mode="Markdown", disable_web_page_preview=True)
    except: bot.reply_to(message, "❌ Ошибка при анализе.", reply_markup=main_menu(lang))

def process_compare_button(message, lang):
    try:
        parts = message.text.split()
        if len(parts) < 2: bot.reply_to(message, "❌ Нужно минимум 2 тикера"); return
        text = lang["compare_title"]
        for t in parts[:5]:
            d = get_price(t.upper())
            if d:
                rsi = get_rsi(t.upper()); macd = get_macd(t.upper())
                e = "📈" if d["change"] >= 0 else "📉"
                text += f"*{t.upper()}*: ${d['price']:.2f} {e} {d['change']:+.2f}% | RSI: {rsi} | MACD: {macd}\n"
            else: text += f"*{t.upper()}*: ❌\n"
        text += "━━━━━━━━━━━━━━━"
        bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))
    except: bot.reply_to(message, "❌ Ошибка")

# ─── ОСТАЛЬНЫЕ ФУНКЦИИ (сокращённые) ────────────────────
def show_market_summary(message, lang):
    text = lang["market_summary"]
    for n, t in INDICES.items():
        d = get_price(t)
        text += f"{n}: ${d['price']:.2f} {'📈' if d['change']>=0 else '📉'} {d['change']:+.2f}%\n" if d else f"{n}: ❌\n"
    text += "━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=top_market_menu(lang))

def show_hype_of_day(message, lang):
    best = None; best_change = 0
    for t in list(US_STOCKS.values())[:10]:
        d = get_price(t)
        if d and abs(d["change"]) > abs(best_change): best_change = d["change"]; best = {"name": t, "price": d["price"], "change": d["change"]}
    if best:
        e = "📈" if best["change"]>=0 else "📉"
        text = lang["hype_of_day"] + f"*{best['name']}*\n💰 ${best['price']:.2f} {e} {best['change']:+.2f}%"
    else: text = lang["hype_of_day"] + "Рынок спокоен."
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=top_market_menu(lang))

def show_signal_of_day(message, lang):
    best = None; best_rsi = 100
    for t in WATCHLIST:
        rsi = get_rsi(t); d = get_price(t)
        if d and rsi < best_rsi: best_rsi = rsi; best = {"name": t, "price": d["price"], "rsi": rsi}
    if best:
        s = "🟢" if best["rsi"]<=30 else "🟡"
        text = lang["signal_of_day"] + f"*{best['name']}*\n💰 ${best['price']:.2f}\n📊 RSI: *{best['rsi']}* {s}"
    else: text = lang["signal_of_day"] + "Нет данных."
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=top_market_menu(lang))

def show_stock_group(message, lang, stock_dict, title):
    text = f"*{title}*\n\n"
    for name, ticker in stock_dict.items():
        d = get_price(ticker)
        text += f"{name}: ${d['price']:.2f} {'📈' if d['change']>=0 else '📉'} {d['change']:+.2f}%\n" if d else f"{name}: ❌\n"
    text += "━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=top_market_menu(lang))

def show_links_group(message, lang, links_dict, title):
    text = f"*{title}*\n\n"
    for name, link in links_dict.items(): text += f"{name}: [📊 График]({link})\n"
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=top_market_menu(lang), disable_web_page_preview=True)

PAYMENT_BUTTON_KEYS = [
    "btn_subscribe", "btn_card_pay", "btn_crypto_pay", "btn_ton_pay",
    "btn_tariff_30", "btn_tariff_90", "btn_tariff_365",
    "crypto_tariff_30", "crypto_tariff_90", "crypto_tariff_365",
    "ton_tariff_30", "ton_tariff_90", "ton_tariff_365",
    "btn_back_sub", "btn_help",
]

def is_payment_button(text):
    """Кнопки оплаты/подписки доступны даже после окончания триала."""
    for code in LANG:
        if text in {LANG[code].get(k) for k in PAYMENT_BUTTON_KEYS}:
            return True
    return False

def show_payment_options_for(uid, lang):
    days = days_left(uid); pro = is_pro(uid)
    pro_status = "🔓 PRO — безлимит" if pro else "🆓 Бесплатно — 3 сигнала/день"
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    markup.add(types.KeyboardButton(lang["btn_card_pay"]), types.KeyboardButton(lang["btn_crypto_pay"]), types.KeyboardButton(lang["btn_ton_pay"]), types.KeyboardButton(lang["btn_back_sub"]))
    bot.send_message(uid, lang["subscription_info"].format(days=days, pro_status=pro_status), parse_mode="Markdown", reply_markup=markup)

def show_payment_options(message, lang):
    days = days_left(message.from_user.id); pro = is_pro(message.from_user.id)
    pro_status = "🔓 PRO — безлимит" if pro else "🆓 Бесплатно — 3 сигнала/день"
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    markup.add(types.KeyboardButton(lang["btn_card_pay"]), types.KeyboardButton(lang["btn_crypto_pay"]), types.KeyboardButton(lang["btn_ton_pay"]), types.KeyboardButton(lang["btn_back_sub"]))
    bot.send_message(message.chat.id, lang["subscription_info"].format(days=days, pro_status=pro_status), parse_mode="Markdown", reply_markup=markup)

def show_card_tariffs(message, lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    markup.add(types.KeyboardButton(lang["btn_tariff_30"]), types.KeyboardButton(lang["btn_tariff_90"]), types.KeyboardButton(lang["btn_tariff_365"]), types.KeyboardButton(lang["btn_back_sub"]))
    bot.send_message(message.chat.id, "💳 *Оплата картой (РФ)*\n\nВыберите тариф:", parse_mode="Markdown", reply_markup=markup)

def show_usdt_tariffs(message, lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    markup.add(types.KeyboardButton(lang["crypto_tariff_30"]), types.KeyboardButton(lang["crypto_tariff_90"]), types.KeyboardButton(lang["crypto_tariff_365"]), types.KeyboardButton(lang["btn_back_sub"]))
    bot.send_message(message.chat.id, "🪙 *Оплата USDT*\n\nВыберите тариф:", parse_mode="Markdown", reply_markup=markup)

def show_ton_tariffs(message, lang):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=1)
    markup.add(types.KeyboardButton(lang["ton_tariff_30"]), types.KeyboardButton(lang["ton_tariff_90"]), types.KeyboardButton(lang["ton_tariff_365"]), types.KeyboardButton(lang["btn_back_sub"]))
    bot.send_message(message.chat.id, "💎 *Оплата TON*\n\nВыберите тариф:", parse_mode="Markdown", reply_markup=markup)

def show_tariff_card(message, lang, days, price):
    bot.send_message(message.chat.id, lang[f"tariff_{days}_card"].format(card=CARD_NUMBER, owner=OWNER_USERNAME), parse_mode="Markdown", reply_markup=main_menu(lang))

def show_tariff_usdt(message, lang, days, amount):
    bot.send_message(message.chat.id, lang[f"tariff_{days}_usdt"].format(usdt=USDT_ADDRESS, owner=OWNER_USERNAME), parse_mode="Markdown", reply_markup=main_menu(lang))

def show_tariff_ton(message, lang, days, amount):
    bot.send_message(message.chat.id, lang[f"tariff_{days}_ton"].format(ton=TON_ADDRESS, owner=OWNER_USERNAME), parse_mode="Markdown", reply_markup=main_menu(lang))


# ─── ОБРАБОТЧИКИ ────────────────────────────────────────
def process_ticker(message, lang):
    try:
        t = message.text.upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang)); return
        e = "📈" if d["change"]>=0 else "📉"
        bot.send_message(message.chat.id, lang["price"].format(name=t, price=d["price"], emoji=e, change=d["change"]), parse_mode="Markdown", reply_markup=main_menu(lang))
    except: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang))

def process_crypto_ticker(message, lang):
    try:
        t = message.text.lower(); d = get_crypto_price_coingecko(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"], reply_markup=crypto_menu(lang)); return
        e = "📈" if d["change"]>=0 else "📉"
        bot.send_message(message.chat.id, lang["price"].format(name=t.upper(), price=d["price"], emoji=e, change=d["change"]), parse_mode="Markdown", reply_markup=crypto_menu(lang))
    except: bot.reply_to(message, lang["wrong_ticker"], reply_markup=crypto_menu(lang))

def process_rsi(message, lang):
    try:
        t = message.text.upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang)); return
        r = get_rsi(t); s = "🔴" if r>=70 else "🟢" if r<=30 else "⚪" if 40<=r<=60 else "🟠" if r>60 else "🟡"
        bot.send_message(message.chat.id, lang["rsi"].format(ticker=t, price=d["price"], rsi=r, signal=s), parse_mode="Markdown", reply_markup=main_menu(lang))
    except: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang))

def process_chart(message, lang):
    try:
        t = message.text.upper(); d = get_price(t)
        if d is None: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang)); return
        bot.send_message(message.chat.id, lang["chart"].format(ticker=t, price=d["price"], link=get_chart_link(t)), parse_mode="Markdown", reply_markup=main_menu(lang), disable_web_page_preview=False)
    except: bot.reply_to(message, lang["wrong_ticker"], reply_markup=main_menu(lang))

def show_watchlist(message, lang):
    text = lang["stock_list"]
    for t in WATCHLIST:
        d = get_price(t)
        text += f"• *{t}*: ${d['price']:.2f} {'📈' if d['change']>=0 else '📉'} {d['change']:+.2f}%\n" if d else f"• *{t}*: ❌\n"
    text += "━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))

def show_top_gainers(message, lang):
    dl = []; 
    for t in WATCHLIST:
        d = get_price(t)
        if d: d["ticker"] = t; dl.append(d)
    dl.sort(key=lambda x: x["change"], reverse=True)
    text = lang["gainers"] + "\n".join(f"{i}. *{d['ticker']}*: +{d['change']:.2f}%" for i, d in enumerate(dl[:5], 1))
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))

def show_top_losers(message, lang):
    dl = []; 
    for t in WATCHLIST:
        d = get_price(t)
        if d: d["ticker"] = t; dl.append(d)
    dl.sort(key=lambda x: x["change"])
    text = lang["losers"] + "\n".join(f"{i}. *{d['ticker']}*: {d['change']:.2f}%" for i, d in enumerate(dl[:5], 1))
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))

def show_potential(message, lang):
    dl = []; 
    for t in WATCHLIST:
        d = get_price(t)
        if d: dl.append({"ticker": t, "rsi": get_rsi(t), "price": d["price"]})
    dl.sort(key=lambda x: x["rsi"]); pot = [d for d in dl if d["rsi"] < 45][:5]
    text = (lang["potential"] + "\n".join(f"{'🟢' if d['rsi']<30 else '🟡'} *{d['ticker']}*: RSI {d['rsi']} | ${d['price']:.2f}" for d in pot)) if pot else lang["no_candidates"]
    text += "\n━━━━━━━━━━━━━━━"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang))

def show_news_movers(message, lang):
    bot.send_message(message.chat.id, lang["searching_news"])
    mv = []; 
    for t in WATCHLIST:
        d = get_price(t)
        if d and abs(d["change"]) > 1.5: mv.append({"ticker": t, "change": d["change"], "price": d["price"], "news": get_news(t)})
    if not mv: bot.send_message(message.chat.id, lang["no_news"], reply_markup=main_menu(lang)); return
    mv.sort(key=lambda x: abs(x["change"]), reverse=True)
    text = lang["news"]
    for m in mv[:5]:
        text += f"{'📈' if m['change']>=0 else '📉'} *{m['ticker']}*: {m['change']:+.2f}%\n"
        for n in m["news"][:2]: text += f"  📎 [{n.get('title','')[:80]}]({n.get('link','')})\n"
        text += "\n"
    text += "━━━━━━━━━━━━━━━"
    if len(text) > 4000:
        for p in [text[i:i+3800] for i in range(0, len(text), 3800)]:
            bot.send_message(message.chat.id, p, parse_mode="Markdown", disable_web_page_preview=True)
    else: bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=main_menu(lang), disable_web_page_preview=True)

def show_crypto_list(message, lang):
    text = lang["crypto_list"]
    for t in CRYPTO_LIST:
        d = get_crypto_price_coingecko(t)
        text += f"• *{t.capitalize()}*: ${d['price']:.2f} {'📈' if d['change']>=0 else '📉'} {d['change']:+.2f}%\n" if d else f"• *{t}*: ❌\n"
    text += "━━━━━━━━━━━━━━━\n_Данные: CoinGecko_"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=crypto_menu(lang))

def show_crypto_potential(message, lang):
    dl = []; 
    for t in CRYPTO_LIST:
        d = get_crypto_price_coingecko(t)
        if d: dl.append({"ticker": t.capitalize(), "price": d["price"], "change": d["change"]})
    dl.sort(key=lambda x: x["change"]); pot = [d for d in dl if d["change"] < -2][:5]
    text = (lang["crypto_potential"] + "\n".join(f"🟢 *{d['ticker']}*: ${d['price']:.2f} ({d['change']:+.2f}%)" for d in pot)) if pot else lang["no_candidates"]
    text += "\n━━━━━━━━━━━━━━━\n_Данные: CoinGecko_"
    bot.send_message(message.chat.id, text, parse_mode="Markdown", reply_markup=crypto_menu(lang))

class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        save_ping(); self.send_response(200); self.end_headers(); self.wfile.write(b"OK")
    def do_HEAD(self):
        save_ping(); self.send_response(200); self.end_headers()

def run_health_server():
    port = int(os.environ.get("PORT", 10000))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    server.serve_forever()

threading.Thread(target=run_health_server, daemon=True).start()

if __name__ == '__main__':
    print("Market Pulse запущен")
    try:
        bot.delete_webhook(drop_pending_updates=False)
    except Exception as e:
        print(f"delete_webhook failed: {e}")
    try:
        me = bot.get_me()
        print(f"Bot authorized as @{me.username}")
    except Exception as e:
        print(f"get_me failed: {e}")
    bot.infinity_polling()
