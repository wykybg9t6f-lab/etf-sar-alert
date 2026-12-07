"""行情采集：新浪 / 腾讯 / 东方财富（备用）。

统一返回 bar 列表，按时间升序：
    {"t": "YYYY-MM-DD HH:MM", "open": float, "high": float, "low": float,
     "close": float, "volume": float}

K 线时间戳为「该根 K 线的结束时间」：5 分钟线 09:35、09:40 ...；
60 分钟线 10:30、11:30、14:00、15:00。未结束的 K 线由上层过滤。
"""

import gzip
import io
import json
import random
import time
import urllib.error
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


class FetchError(Exception):
    pass


def _http_get(url, headers, timeout, retries):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={**headers, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
                return raw.decode("utf-8", errors="replace")
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(0.5 * (2 ** attempt) + random.random() * 0.3)
    raise FetchError(f"{url} -> {last}")


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _norm_t(t):
    """归一化时间到 YYYY-MM-DD HH:MM。"""
    t = str(t).strip()
    if len(t) == 12 and t.isdigit():  # 202612071500
        return f"{t[0:4]}-{t[4:6]}-{t[6:8]} {t[8:10]}:{t[10:12]}"
    if len(t) == 14 and t.isdigit():  # 20261207150000
        return f"{t[0:4]}-{t[4:6]}-{t[6:8]} {t[8:10]}:{t[10:12]}"
    if len(t) >= 16:
        return t[:16]
    return t


def fetch_sina(symbol, period, count, cfg):
    url = (
        "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
        f"?symbol={symbol}&scale={period}&ma=no&datalen={count}"
    )
    text = _http_get(
        url,
        {"User-Agent": UA, "Referer": "https://finance.sina.com.cn"},
        cfg["timeout_seconds"],
        cfg["retries"],
    )
    start = text.find("[")
    if start < 0:
        raise FetchError(f"sina empty response: {text[:120]}")
    try:
        rows = json.loads(text[start:])
    except json.JSONDecodeError as exc:
        raise FetchError(f"sina bad json: {exc}") from exc
    bars = []
    for r in rows:
        if not isinstance(r, dict) or "day" not in r:
            continue
        bars.append(
            {
                "t": _norm_t(r["day"]),
                "open": _f(r.get("open")),
                "high": _f(r.get("high")),
                "low": _f(r.get("low")),
                "close": _f(r.get("close")),
                "volume": _f(r.get("volume")),
            }
        )
    return bars


def fetch_tencent(symbol, period, count, cfg):
    url = f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={symbol},m{period},,{count}"
    text = _http_get(
        url,
        {"User-Agent": UA, "Referer": "https://gu.qq.com/"},
        cfg["timeout_seconds"],
        cfg["retries"],
    )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FetchError(f"tencent bad json: {exc}") from exc
    node = (data.get("data") or {}).get(symbol) or {}
    rows = node.get(f"m{period}") or []
    bars = []
    for r in rows:
        # [时间, 开, 收, 高, 低, 成交量, ...]
        if not isinstance(r, list) or len(r) < 6:
            continue
        bars.append(
            {
                "t": _norm_t(r[0]),
                "open": _f(r[1]),
                "close": _f(r[2]),
                "high": _f(r[3]),
                "low": _f(r[4]),
                "volume": _f(r[5]),
            }
        )
    return bars


def fetch_eastmoney(symbol, period, count, cfg):
    secid = ("1." if symbol.startswith("sh") else "0.") + symbol[2:]
    url = (
        "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        f"?secid={secid}&klt={period}&fqt=1&lmt={count}"
        "&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56&end=20500101"
    )
    text = _http_get(
        url,
        {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"},
        cfg["timeout_seconds"],
        cfg["retries"],
    )
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise FetchError(f"eastmoney bad json: {exc}") from exc
    rows = ((data.get("data") or {}).get("klines")) or []
    bars = []
    for r in rows:
        p = str(r).split(",")
        if len(p) < 6:
            continue
        # 时间, 开, 收, 高, 低, 成交量, 成交额
        bars.append(
            {
                "t": _norm_t(p[0]),
                "open": _f(p[1]),
                "close": _f(p[2]),
                "high": _f(p[3]),
                "low": _f(p[4]),
                "volume": _f(p[5]),
            }
        )
    return bars


PROVIDERS = {
    "sina": fetch_sina,
    "tencent": fetch_tencent,
    "eastmoney": fetch_eastmoney,
}


def fetch(provider, symbol, period, count, cfg):
    fn = PROVIDERS[provider]
    bars = fn(symbol, period, count, cfg)
    bars = [b for b in bars if b["t"] and b["close"] > 0]
    bars.sort(key=lambda b: b["t"])
    return bars


def probe(provider, cfg, symbol="sh510050"):
    """探测线路是否可用，用于跳过已失效的备用源。"""
    try:
        bars = fetch(provider, symbol, "5", 5, cfg)
        return len(bars) >= 3
    except Exception:
        return False
