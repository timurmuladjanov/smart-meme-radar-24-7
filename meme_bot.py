import os
import json
import time
from datetime import datetime, timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BOT_TOKEN = os.environ.get("BOT_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID")
ETHERSCAN_API_KEY = os.environ.get("ETHERSCAN_API_KEY")

# Сети для поиска новых мемкоинов (ETH, BNB, SOL)
DEX_NETWORKS = {
    "eth": "Ethereum",
    "bsc": "BNB Chain",
    "solana": "Solana"
}

# Сети для прямой слежки за инсайдерскими кошельками (ETH, BNB, Base)
EVM_CHAINS = {
    1: ("Ethereum", "eth"),
    56: ("BNB Chain", "bsc"),
    8453: ("Base", "base")
}

# Критерии отбора мемкоинов "максимально похожих на PEPE"
MIN_AGE_MINUTES = 20          # Прошел первые 20 мин без мгновенного рагпула
MAX_AGE_HOURS = 24            # Свежий запуск до 24 часов
MIN_LIQUIDITY_USD = 15000     # Ликвидность от $15,000
MAX_LIQUIDITY_USD = 1000000   # До $1M (еще ранняя стадия до листингов на CEX)
MIN_VOL_1H_USD = 12000        # Высокий оборот за 1 час (от $12,000)
MIN_VOL_TO_LIQ_RATIO = 0.5    # Объем за 1ч >= 50% от ликвидности (признак виральности)
MIN_BUYS_1H = 60              # Высокая активность толпы (от 60 покупок за час)

# Слова-исключения (отсеиваем утилити, стейблы и обертки, оставляем чистые мемы)
NON_MEME_KEYWORDS = (
    "usdt", "usdc", "dai", "weth", "wbnb", "wsol", "wbtc", "wrapped",
    "staked", "bridge", "protocol", "finance", "swap", "yield", "vault", "dao"
)

SENT_FILE = "sent_memes.json"
WALLETS_FILE = "smart_wallets.json"

TG_BASE = "https://" + "api.telegram.org" + "/bot"
GECKO_BASE = "https://" + "api.geckoterminal.com" + "/api/v2/networks"
ETHERSCAN_V2 = "https://" + "api.etherscan.io" + "/v2/api"
DEX_WEB = "https://" + "dexscreener.com"
GECKO_WEB = "https://" + "www.geckoterminal.com"

def create_resilient_session():
    """Создает отказоустойчивую сессию с авто-повторами при сетевых сбоях"""
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"]
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "Mozilla/5.0"})
    return session

HTTP = create_resilient_session()

def load_sent():
    if os.path.exists(SENT_FILE):
        try:
            with open(SENT_FILE, "r", encoding="utf-8") as f:
                return set(x.lower() for x in json.load(f))
        except Exception:
            return set()
    return set()

def save_sent(sent_set):
    recent = list(sent_set)[-4000:]
    with open(SENT_FILE, "w", encoding="utf-8") as f:
        json.dump(recent, f, indent=2)

def load_wallets_map():
    """Загружает словарь {адрес: метка_инсайдера}"""
    if not os.path.exists(WALLETS_FILE):
        return {}
    try:
        with open(WALLETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return {k.lower().strip(): v for k, v in data.items()}
            elif isinstance(data, list):
                return {x.lower().strip(): "SMART INSIDER" for x in data}
    except Exception as e:
        print(f"Ошибка чтения {WALLETS_FILE}: {e}")
    return {}

def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        print("Не заданы BOT_TOKEN или CHAT_ID")
        return
    url = f"{TG_BASE}{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True
    }
    try:
        HTTP.post(url, json=payload, timeout=15)
    except Exception as e:
        print(f"Ошибка отправки в Telegram: {e}")

def parse_age_minutes(created_at_str):
    if not created_at_str:
        return None
    try:
        dt = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        return (now - dt).total_seconds() / 60.0
    except Exception:
        return None

def is_pure_meme_name(name_str):
    lower_name = name_str.lower()
    return not any(word in lower_name for word in NON_MEME_KEYWORDS)

def get_token_usd_price(network_slug, contract_address):
    """Пробует получить текущую цену токена в USD через GeckoTerminal для оценки суммы покупки"""
    try:
        url = f"{GECKO_BASE}/{network_slug}/tokens/{contract_address}"
        resp = HTTP.get(url, headers={"Accept": "application/json;version=20230302"}, timeout=10)
        if resp.status_code == 200:
            attrs = (resp.json().get("data") or {}).get("attributes") or {}
            price = float(attrs.get("price_usd") or 0)
            return price
    except Exception:
        pass
    return 0.0

def stream_1_insider_wallets(wallets_map, sent_set):
    """ПОТОК 1: Отслеживание покупок наших 30 кошельков-инсайдеров"""
    if not ETHERSCAN_API_KEY or not wallets_map:
        return 0

    now_ts = int(time.time())
    cutoff_ts = now_ts - 1500  # Проверяем сделки за последние 25 минут (с запасом)
    found = 0

    for wallet, label in sorted(wallets_map.items()):
        for chainid, (net_name, dex_slug) in EVM_CHAINS.items():
            params = {
                "chainid": chainid,
                "module": "account",
                "action": "tokentx",
                "address": wallet,
                "page": 1,
                "offset": 5,
                "sort": "desc",
                "apikey": ETHERSCAN_API_KEY
            }
            try:
                resp = HTTP.get(ETHERSCAN_V2, params=params, timeout=15).json()
                txs = resp.get("result", [])
                if not isinstance(txs, list):
                    continue

                for tx in txs:
                    ts = int(tx.get("timeStamp") or 0)
                    if ts < cutoff_ts:
                        break

                    to_addr = (tx.get("to") or "").lower()
                    tx_hash = (tx.get("hash") or "").lower()
                    symbol = (tx.get("tokenSymbol") or "UNKNOWN").upper()
                    token_name = tx.get("tokenName") or symbol
                    contract = (tx.get("contractAddress") or "").lower()

                    if to_addr == wallet and is_pure_meme_name(symbol) and tx_hash:
                        tx_key = f"insider:{chainid}:{tx_hash}:{contract}"
                        if tx_key in sent_set:
                            continue

                        decimals = int(tx.get("tokenDecimal") or 18)
                        amount = int(tx.get("value") or 0) / (10 ** decimals)

                        price_usd = get_token_usd_price(dex_slug, contract)
                        usd_line = f"💵 <b>Сумма покупки:</b> ~${amount * price_usd:,.0f}\n" if price_usd > 0 else ""

                        dex_link = f"{DEX_WEB}/{dex_slug}/{contract}"
                        short_w = f"{wallet[:6]}...{wallet[-4:]}"

                        # Четкий визуальный формат ПОТОКА 1 (Инсайдер)
                        msg = (
                            f"🚨 <b>[ПОТОК 1: ПОКУПКА ИНСАЙДЕРА]</b> 🚨\n"
                            f"🏷 <b>Статус:</b> <b>{label}</b>\n\n"
                            f"👛 <b>Кошелек:</b> <code>{wallet}</code> ({short_w})\n"
                            f"🌐 <b>Сеть:</b> {net_name}\n"
                            f"🪙 <b>Купил токен:</b> <b>{symbol}</b> ({token_name})\n"
                            f"📦 <b>Количество:</b> {amount:,.2f} {symbol}\n"
                            f"{usd_line}"
                            f"📋 <b>Контракт:</b> <code>{contract}</code>\n\n"
                            f"📊 <a href='{dex_link}'>Открыть график на DexScreener</a>"
                        )

                        send_telegram(msg)
                        sent_set.add(tx_key)
                        found += 1
                        time.sleep(1)
            except Exception as e:
                print(f"Сбой проверки кошелька {wallet} в сети {net_name}: {e}")
            time.sleep(0.22)
    return found

def stream_2_pepe_like_memes(sent_set):
    """ПОТОК 2: Поиск новых мемкоинов в ETH, BNB, SOL максимально похожих на PEPE"""
    headers = {"Accept": "application/json;version=20230302"}
    new_found = 0

    for net_id, net_name in DEX_NETWORKS.items():
        endpoints = [
            f"{GECKO_BASE}/{net_id}/new_pools?page=1",
            f"{GECKO_BASE}/{net_id}/trending_pools?page=1"
        ]
        for url in endpoints:
            try:
                resp = HTTP.get(url, headers=headers, timeout=15)
                if resp.status_code != 200:
                    continue
                pools = resp.json().get("data", [])
            except Exception as e:
                print(f"Сбой GeckoTerminal ({net_id}): {e}")
                continue

            for pool in pools:
                attrs = pool.get("attributes", {})
                pool_address = attrs.get("address", "")
                unique_key = f"meme:{net_id}:{pool_address}"

                if not pool_address or unique_key in sent_set:
                    continue

                name = attrs.get("name", "Unknown")
                if not is_pure_meme_name(name):
                    continue

                age_min = parse_age_minutes(attrs.get("pool_created_at"))
                if age_min is None or age_min < MIN_AGE_MINUTES or age_min > (MAX_AGE_HOURS * 60):
                    continue

                liq = float(attrs.get("reserve_in_usd") or 0)
                if liq < MIN_LIQUIDITY_USD or liq > MAX_LIQUIDITY_USD:
                    continue

                vol_1h = float((attrs.get("volume_usd") or {}).get("h1") or 0)
                if vol_1h < MIN_VOL_1H_USD or (vol_1h / liq) < MIN_VOL_TO_LIQ_RATIO:
                    continue

                tx_1h = (attrs.get("transactions") or {}).get("h1") or {}
                buys_1h = int(tx_1h.get("buys") or 0)
                sells_1h = int(tx_1h.get("sells") or 0)

