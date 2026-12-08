import json
import math
import time
import urllib.request


def _http_get(url: str, encoding: str = "utf-8", timeout: int = 10, retries: int = 3) -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Referer": "https://gu.qq.com/",
    }
    last_err = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(encoding, errors="ignore")
        except Exception as e:
            last_err = e
            time.sleep(0.5 * (i + 1))
    raise last_err


def fetch_realtime_quotes(codes: list[str]) -> dict:
    """Fetch Tencent real-time quotes for A-share or US indices."""
    if not codes:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    raw = _http_get(url, encoding="gbk")
    out = {}
    for line in raw.strip().split(";"):
        line = line.strip()
        if not line or "=" not in line:
            continue
        key = line.split("=")[0].replace("v_", "").strip()
        p = line.split('"')[1].split("~") if '"' in line else []
        if len(p) < 35:
            continue
        try:
            out[key] = {
                "code": key,
                "name": p[1],
                "price": float(p[3] or 0),
                "prev_close": float(p[4] or 0),
                "open": float(p[5] or 0),
                "volume": float(p[6] or 0),
                "chg": float(p[31] or 0),
                "chg_pct": float(p[32] or 0),
                "high": float(p[33] or 0),
                "low": float(p[34] or 0),
                "amount_wan": float(p[37] or 0) if len(p) > 37 and p[37] else 0.0,
                "turnover": float(p[38] or 0) if len(p) > 38 and p[38] else 0.0,
                "vol_ratio": float(p[49] or 0) if len(p) > 49 and p[49] else 0.0,
                "avg_price": float(p[51] or 0) if len(p) > 51 and p[51] else 0.0,
                "time": p[30] if len(p) > 30 else "",
            }
        except ValueError:
            continue
    return out


def fetch_daily_klines(code: str, count: int = 40) -> list[dict]:
    """Fetch forward-adjusted daily K-lines from Tencent with fallback."""
    urls = [
        f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,,,{count},qfq",
        f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={code},day,,,{count}",
    ]
    data = None
    for url in urls:
        try:
            data = json.loads(_http_get(url, encoding="utf-8", retries=2))
            break
        except Exception:
            continue
    if not data:
        return []
    node = data.get("data", {}).get(code, {})
    rows = node.get("qfqday") or node.get("day") or []
    klines = []
    for x in rows:
        klines.append({
            "date": x[0],
            "open": float(x[1]),
            "close": float(x[2]),
            "high": float(x[3]),
            "low": float(x[4]),
            "vol": float(x[5]),
        })
    return klines


def calc_ema(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2 / (period + 1)
    ema = [values[0]]
    for v in values[1:]:
        ema.append(v * k + ema[-1] * (1 - k))
    return ema


def calc_indicators(klines: list[dict]) -> dict:
    """Calculate MA5/10/20/30, MACD(12,26,9), RSI(6/14), BOLL(20,2)."""
    closes = [k["close"] for k in klines]
    if len(closes) < 20:
        return {}

    def sma(n):
        return sum(closes[-n:]) / n if len(closes) >= n else None

    ma5, ma10, ma20, ma30 = sma(5), sma(10), sma(20), sma(30)

    # MACD (12, 26, 9)
    ema12 = calc_ema(closes, 12)
    ema26 = calc_ema(closes, 26)
    dif_list = [a - b for a, b in zip(ema12, ema26)]
    dea_list = calc_ema(dif_list, 9)
    macd_hist = [(d - e) * 2 for d, e in zip(dif_list, dea_list)]

    dif, dea, hist = dif_list[-1], dea_list[-1], macd_hist[-1]
    prev_hist = macd_hist[-2] if len(macd_hist) >= 2 else hist
    if dif > dea and hist > 0:
        macd_state = "多头(红柱增强)" if hist >= prev_hist else "多头(红柱缩短)"
    elif dif < dea and hist < 0:
        macd_state = "空头(绿柱缩短)" if hist > prev_hist else "空头(绿柱放大)"
    else:
        macd_state = "临界交汇"

    # RSI(6) & RSI(14)
    def calc_rsi(period: int) -> float:
        if len(closes) <= period:
            return 50.0
        gains, losses = [], []
        for i in range(-period, 0):
            diff = closes[i] - closes[i - 1]
            gains.append(max(diff, 0.0))
            losses.append(max(-diff, 0.0))
        avg_g = sum(gains) / period
        avg_l = sum(losses) / period
        if avg_l == 0:
            return 100.0
        rs = avg_g / avg_l
        return 100.0 - (100.0 / (1.0 + rs))

    rsi6 = calc_rsi(6)
    rsi14 = calc_rsi(14)

    # BOLL(20, 2)
    mid = ma20
    var = sum((c - mid) ** 2 for c in closes[-20:]) / 20
    std = math.sqrt(var)
    boll_up = mid + 2 * std
    boll_dn = mid - 2 * std

    bias_ma5 = (closes[-1] / ma5 - 1) * 100 if ma5 else 0.0

    return {
        "ma5": round(ma5, 3) if ma5 else None,
        "ma10": round(ma10, 3) if ma10 else None,
        "ma20": round(ma20, 3) if ma20 else None,
        "ma30": round(ma30, 3) if ma30 else None,
        "bias_ma5": round(bias_ma5, 2),
        "macd_dif": round(dif, 3),
        "macd_dea": round(dea, 3),
        "macd_hist": round(hist, 3),
        "macd_state": macd_state,
        "rsi6": round(rsi6, 1),
        "rsi14": round(rsi14, 1),
        "boll_up": round(boll_up, 3),
        "boll_mid": round(mid, 3),
        "boll_dn": round(boll_dn, 3),
    }


def fetch_us_overnight() -> dict:
    """Fetch US Nasdaq & NVDA overnight quotes for pre-market mapping."""
    return fetch_realtime_quotes(["usIXIC", "usNVDA"])


def fetch_live_news(page_size: int = 25) -> list[dict]:
    """Fetch 7x24 live Chinese financial news flashes from Sina Finance."""
    url = (
        f"https://zhibo.sina.com.cn/api/zhibo/feed?"
        f"page=1&page_size={page_size}&zhibo_id=152&tag_id=0&dire=f&dpc=1"
    )
    try:
        raw = _http_get(url, encoding="utf-8", retries=2)
        data = json.loads(raw)
        items = data.get("result", {}).get("data", {}).get("feed", {}).get("list", [])
        out = []
        for it in items:
            text = (it.get("rich_text") or "").strip()
            if not text:
                continue
            out.append({
                "id": str(it.get("id", "")),
                "time": it.get("create_time", ""),
                "text": text,
            })
        return out
    except Exception:
        return []
