import argparse
import base64
import datetime
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.parse
import urllib.request

from indicators import (
    calc_indicators,
    fetch_daily_klines,
    fetch_live_news,
    fetch_realtime_quotes,
    fetch_us_overnight,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
SECRETS_PATH = os.path.join(BASE_DIR, "secrets.local.json")
LOG_PATH = os.path.join(BASE_DIR, "watcher.log")
BJ_TZ = datetime.timezone(datetime.timedelta(hours=8))


def now_bj() -> datetime.datetime:
    return datetime.datetime.now(BJ_TZ)


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    push = cfg.setdefault("push", {})
    # 1. Load local secrets file if present (gitignored)
    if os.path.exists(SECRETS_PATH):
        try:
            with open(SECRETS_PATH, "r", encoding="utf-8") as sf:
                sec = json.load(sf)
            for k in ("dingtalk_webhook", "dingtalk_secret", "pushplus_token", "serverchan_key"):
                if sec.get(k) and not push.get(k):
                    push[k] = sec[k]
        except Exception:
            pass
    # 2. Override with environment variables (for GitHub Actions Secrets)
    env_map = {
        "DINGTALK_WEBHOOK": "dingtalk_webhook",
        "DINGTALK_SECRET": "dingtalk_secret",
        "PUSHPLUS_TOKEN": "pushplus_token",
        "SERVERCHAN_KEY": "serverchan_key",
    }
    for env_k, cfg_k in env_map.items():
        val = os.environ.get(env_k, "").strip()
        if val:
            push[cfg_k] = val
    return cfg


def log(msg: str):
    ts = now_bj().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def send_wechat(cfg: dict, title: str, content_md: str) -> bool:
    push = cfg.get("push", {})
    provider = push.get("provider", "dingtalk")
    ding_url = push.get("dingtalk_webhook", "").strip()
    pp_token = push.get("pushplus_token", "").strip()
    sc_key = push.get("serverchan_key", "").strip()

    if provider == "dingtalk" and ding_url:
        secret = push.get("dingtalk_secret", "").strip()
        post_url = ding_url
        if secret:
            timestamp = str(round(time.time() * 1000))
            string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
            hmac_code = hmac.new(secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
            sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
            sep = "&" if "?" in post_url else "?"
            post_url = f"{post_url}{sep}timestamp={timestamp}&sign={sign}"
        payload = json.dumps({
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": content_md,
            },
        }).encode("utf-8")
        req = urllib.request.Request(
            post_url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="ignore"))
            ok = res.get("errcode") == 0
            log(f"DingTalk result: {res}")
            return ok

    if provider == "pushplus" and pp_token:
        url = "https://www.pushplus.plus/send"
        payload = json.dumps({
            "token": pp_token,
            "title": title,
            "content": content_md,
            "template": "markdown",
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="ignore"))
            ok = res.get("code") == 200
            log(f"PushPlus result: {res.get('msg', res)}")
            return ok

    if sc_key:
        url = f"https://sctapi.ftqq.com/{sc_key}.send"
        data = urllib.parse.urlencode({"title": title, "desp": content_md}).encode("utf-8")
        req = urllib.request.Request(url, data=data)
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="ignore"))
            ok = res.get("code") == 0
            log(f"ServerChan result: {res}")
            return ok

    log("[DRY-RUN] 未配置 PushPlus/Server酱 Token，仅在终端输出报告。")
    return False


def is_trading_day(now: datetime.datetime) -> bool:
    return now.weekday() < 5


def in_trading_hours(now: datetime.datetime) -> bool:
    hm = now.hour * 100 + now.minute
    return (925 <= hm <= 1131) or (1300 <= hm <= 1505)


def in_early_noise_window(now: datetime.datetime) -> bool:
    """v4.0 iron rule: 9:30~9:45 block intraday stop-loss alerts to avoid morning washouts."""
    hm = now.hour * 100 + now.minute
    return 930 <= hm < 945


def evaluate_news_sentiment(cfg: dict, now: datetime.datetime) -> tuple[str, list[str]]:
    """Scan recent live news and return overall sentiment ('bull'|'bear'|'neutral') and headlines."""
    nr = cfg.get("news_radar", {})
    if not nr.get("enabled", True):
        return "neutral", []
    keywords = list(nr.get("keywords", []))
    for item in cfg.get("holdings", []) + cfg.get("watchlist", []):
        nm = item.get("name", "").replace("ETF", "").strip()
        if nm and nm not in keywords:
            keywords.append(nm)
    bull_words = ["利好", "大增", "暴增", "突破", "获批", "降息", "降准", "增持", "回购", "超预期", "重磅", "刺激", "国产替代"]
    bear_words = ["利空", "暴跌", "减持", "立案", "调查", "制裁", "出口管制", "加息", "加征关税", "下调", "亏损", "风险警示"]

    bull_hits, bear_hits = [], []
    for it in fetch_live_news(25):
        try:
            nt = datetime.datetime.strptime(it["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
            if (now - nt).total_seconds() > 90 * 60:
                continue
        except Exception:
            pass
        text = it["text"]
        if not any(kw in text for kw in keywords):
            continue
        if any(w in text for w in bear_words):
            bear_hits.append(f"[{it['time'][11:16]}] {text[:70]}")
        elif any(w in text for w in bull_words):
            bull_hits.append(f"[{it['time'][11:16]}] {text[:70]}")

    if bear_hits and len(bear_hits) >= len(bull_hits):
        return "bear", bear_hits[:2]
    if bull_hits:
        return "bull", bull_hits[:2]
    return "neutral", []


def build_v4_report(cfg: dict, slot_label: str = "实盘巡检") -> tuple[str, str]:
    now = now_bj()
    now_str = now.strftime("%Y-%m-%d %H:%M")
    idx_codes = ["sh000001", "sz399006", "sh000688"]
    watch_codes = [w["code"] for w in cfg.get("watchlist", [])]
    hold_codes = [h["code"] for h in cfg.get("holdings", [])]
    all_codes = list(dict.fromkeys(idx_codes + watch_codes + hold_codes))

    quotes = fetch_realtime_quotes(all_codes)
    news_mood, news_headlines = evaluate_news_sentiment(cfg, now)
    lines = [f"### AI 盯盘员 v4.2 · {slot_label} ({now_str})", ""]

    # 1. Pre-market US overnight mapping
    if "09:26" in slot_label or "盘前" in slot_label:
        us = fetch_us_overnight()
        if us:
            lines.append("**隔夜外围映射**")
            for c, q in us.items():
                lines.append(f"- {q['name']}: `{q['price']:.2f}` ({q['chg_pct']:+.2f}%)")
            lines.append("")

    # 1.5 News sentiment impact
    if news_headlines:
        mood_label = "🚨 重大利空压制（已自动收紧买点/防守优先）" if news_mood == "bear" else "🔥 重大利好催化（买点容忍度略上调）"
        lines.append(f"**消息面动态**：{mood_label}")
        for hl in news_headlines:
            lines.append(f"- {hl}")
        lines.append("")

    # 2. A-share indices
    lines.append("**大盘与量价风向**")
    idx_strong = True
    for c in idx_codes:
        q = quotes.get(c)
        if not q:
            continue
        pos = "均价上" if q["avg_price"] and q["price"] >= q["avg_price"] else "均价下"
        if q["chg_pct"] < -1.0:
            idx_strong = False
        lines.append(
            f"- **{q['name']}**: `{q['price']:.2f}` ({q['chg_pct']:+.2f}%) | 量比 `{q['vol_ratio']:.2f}` | {pos}"
        )
    lines.append("")

    # 3. Holdings check & exact sell decision
    holdings = cfg.get("holdings", [])
    acct = cfg.get("account", {})
    exact_actions = []
    lines.append(f"**持仓体检**（自由现金：`{acct.get('cash', 0):,.0f} 元`）")
    if not holdings:
        lines.append("- 当前 **空仓（100% 现金）**，等待高胜率信号。")
    else:
        for h in holdings:
            q = quotes.get(h["code"])
            if not q:
                continue
            p = q["price"]
            pnl = (p - h["cost"]) * h["shares"]
            pnl_pct = (p / h["cost"] - 1) * 100
            kl = fetch_daily_klines(h["code"], 40)
            ind = calc_indicators(kl)
            rsi6 = ind.get("rsi6", 50)
            lines.append(
                f"- **{h['name']}** {h['shares']}股 @ {h['cost']} → 现 `{p:.3f}` ({pnl:+.0f}元 / {pnl_pct:+.2f}%) | 止损 `{h['stop_loss']}` | RSI6=`{rsi6}` | {ind.get('macd_state')}"
            )
            if p <= h["stop_loss"] and not in_early_noise_window(now):
                if q["chg_pct"] <= -7.0 or rsi6 < 25:
                    exact_actions.append(
                        f"⚠️ **{h['name']}** 触止损但已极端超卖(RSI6={rsi6})，**不在针尖市价割**，挂反抽均价 `{q['avg_price']:.3f}` 减仓或等 14:40 尾盘定夺。"
                    )
                else:
                    exact_actions.append(
                        f"🔴 **【执行卖出】{h['name']}** 破止损位，建议挂 **`{p:.3f}`** 卖出 `{h['shares']} 股` 控制回撤。"
                    )
            elif h.get("take_profit") and p >= h["take_profit"]:
                sell_px = round(max(p, q["avg_price"]), 3)
                exact_actions.append(
                    f"🎯 **【执行止盈】{h['name']}** 达目标区，若冲高滞涨建议挂 **`{sell_px:.3f}`** 止盈一半仓位。"
                )
    lines.append("")

    # 4. Watchlist v4.2 dynamic exact buy-price engine
    lines.append("**国产替代观察池 · 技术体检与精确挂单价**")
    for w in cfg.get("watchlist", []):
        q = quotes.get(w["code"])
        if not q:
            continue
        kl = fetch_daily_klines(w["code"], 40)
        ind = calc_indicators(kl)
        p = q["price"]
        avg_p = q["avg_price"] or p
        above_avg = p >= avg_p
        rsi6 = ind.get("rsi6", 50)
        is_etf = "ETF" in w["name"].upper() or w["code"].startswith(("sz159", "sh51", "sh56", "sh58"))
        dec = 3 if is_etf else 2

        # Dynamic buy zone adjusted by major news sentiment
        adj_low, adj_high = w["buy_low"], w["buy_high"]
        if news_mood == "bear":
            adj_high = round(ind.get("ma20") or w["buy_low"], dec)
            adj_low = round(adj_high * 0.985, dec)
        elif news_mood == "bull":
            adj_high = round(w["buy_high"] * 1.012, dec)

        # Compute single high-win-rate exact limit price
        exact_buy_px = round(min(adj_high, max(adj_low, min(p, avg_p))), dec)
        in_buy = adj_low <= p <= adj_high
        tag = "【已进买区】" if in_buy else ("【高于买区】" if p > adj_high else "【低于买区】")

        lines.append(
            f"- **{w['name']}({w['code']})** 现 `{p:.{dec}f}` ({q['chg_pct']:+.2f}%) {tag}\n"
            f"  - 均线: MA5=`{ind.get('ma5')}` MA10=`{ind.get('ma10')}` MA20=`{ind.get('ma20')}` (偏MA5 `{ind.get('bias_ma5'):+.1f}%`)\n"
            f"  - 动量: MACD `{ind.get('macd_state')}` | RSI6=`{rsi6}` | 分时: {'站上均价' if above_avg else '均价下方'}\n"
            f"  - **精确参考买价**：`{exact_buy_px:.{dec}f}`（买 `{w['suggest_shares']} 股` | 止损 `{w['stop_loss']}`）"
        )

        if news_mood == "bear":
            continue
        if in_buy and above_avg and idx_strong and rsi6 < 72 and not in_early_noise_window(now):
            exact_actions.append(
                f"🟢 **【高胜率买点触发】{w['name']}** → 建议限价 **`{exact_buy_px:.{dec}f}`** 买入 `{w['suggest_shares']} 股`，预设止损 **`{w['stop_loss']}`**（最大可控风险 ≤350 元）。"
            )
        elif in_buy and not above_avg:
            exact_actions.append(
                f"⏳ **{w['name']}** 价格已到但仍在均价下方，**不接飞刀**，等站回 `{avg_p:.{dec}f}` 上方再买。"
            )

    lines.append("")
    lines.append("**🎯 本时段唯一明确指令**")
    if exact_actions:
        lines.extend(exact_actions)
    else:
        lines.append("- **动作：观望不动（0 操作）**。当前无高胜率共振信号，管住手保护本金就是赢。")

    for anc in cfg.get("off_market_anchors", []):
        q = quotes.get(anc["code"])
        if q:
            status = "安全" if q["price"] >= anc["defense_line"] else "⚠️ 跌破防线！"
            lines.append(f"- 场外锚 **{anc['name']}**：`{q['price']:.2f}` vs 防线 `{anc['defense_line']}`（{status}）")

    title = f"AI盯盘员 | {slot_label} ({now_str[5:]})"
    return title, "\n".join(lines)


def check_surge_and_drop(cfg: dict, quotes: dict, price_history: dict, last_alert: dict, now_ts: float):
    """Detect rapid surge or sharp drop within a rolling 5-minute window."""
    sd = cfg.get("surge_drop_alert", {})
    win_sec = sd.get("window_minutes", 5) * 60
    cooldown = cfg.get("alert_cooldown_minutes", 15) * 60
    idx_set = {"sh000001", "sz399006", "sh000688"}

    for code, q in quotes.items():
        p = q.get("price", 0)
        if p <= 0:
            continue
        hist = price_history.setdefault(code, [])
        hist.append((now_ts, p))
        # Prune points older than window
        cutoff = now_ts - win_sec
        while len(hist) > 2 and hist[0][0] < cutoff:
            hist.pop(0)
        if len(hist) < 2:
            continue

        base_p = hist[0][1]
        if base_p <= 0:
            continue
        delta_pct = (p / base_p - 1.0) * 100.0

        if code in idx_set:
            thresh = sd.get("index_pct", 0.6)
        elif "ETF" in q.get("name", "").upper() or code.startswith(("sz159", "sh51", "sh56", "sh58")):
            thresh = sd.get("etf_pct", 1.0)
        else:
            thresh = sd.get("stock_pct", 2.0)

        if abs(delta_pct) >= thresh:
            direction = "surge" if delta_pct > 0 else "drop"
            key = f"sd_{direction}_{code}"
            if (now_ts - last_alert.get(key, 0)) >= cooldown:
                last_alert[key] = now_ts
                emoji = "🚀 快速拉升" if delta_pct > 0 else "💥 快速砸盘"
                tip = (
                    "注意观察是否放量突破或远离分时均价（持仓可盯高抛反T，空仓严禁盲目追高）。"
                    if delta_pct > 0
                    else "急杀瞬间严禁接飞刀或恐慌针尖割肉，观察是否二次回踩企稳。"
                )
                msg = (
                    f"{emoji}：**{q['name']}({code})**\n"
                    f"- 短时异动：`{sd.get('window_minutes', 5)} 分钟内 {delta_pct:+.2f}%`（{base_p:.3f} → `{p:.3f}`）\n"
                    f"- 当日涨跌：`{q['chg_pct']:+.2f}%` | 分时均价 `{q['avg_price']:.3f}` | 量比 `{q['vol_ratio']:.2f}`\n"
                    f"- **v4.1 提示**：{tip}"
                )
                send_wechat(cfg, f"{emoji}: {q['name']} {delta_pct:+.2f}%", msg)


def check_live_news_alerts(cfg: dict, seen_news: set, now: datetime.datetime):
    """Scan Sina 7x24 live news for major bullish/bearish flashes."""
    nr = cfg.get("news_radar", {})
    if not nr.get("enabled", True):
        return
    lookback = nr.get("lookback_minutes", 20)
    keywords = list(nr.get("keywords", []))
    # Always include current holdings & watchlist names
    for item in cfg.get("holdings", []) + cfg.get("watchlist", []):
        nm = item.get("name", "").replace("ETF", "").strip()
        if nm and nm not in keywords:
            keywords.append(nm)

    bull_words = ["利好", "大增", "暴增", "突破", "获批", "降息", "降准", "增持", "回购", "超预期", "重磅", "刺激", "国产替代"]
    bear_words = ["利空", "暴跌", "减持", "立案", "调查", "制裁", "出口管制", "加息", "加征关税", "下调", "亏损", "风险警示"]

    items = fetch_live_news(25)
    for it in items:
        nid = it["id"]
        if not nid or nid in seen_news:
            continue
        # Time filter (Beijing time)
        try:
            nt = datetime.datetime.strptime(it["time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
            if (now - nt).total_seconds() > lookback * 60:
                continue
        except Exception:
            pass

        text = it["text"]
        hit_kws = [kw for kw in keywords if kw in text]
        if not hit_kws:
            continue

        is_bull = any(w in text for w in bull_words)
        is_bear = any(w in text for w in bear_words)
        # Only push if it matches a direct holding/watchlist name OR has clear major bullish/bearish sentiment
        direct_names = [x.get("name", "").replace("ETF", "").strip() for x in cfg.get("holdings", []) + cfg.get("watchlist", [])]
        is_direct = any(dn and dn in text for dn in direct_names)
        if not (is_direct or is_bull or is_bear):
            continue

        seen_news.add(nid)
        if is_bull and not is_bear:
            tag = "🔥 重大利好快讯"
        elif is_bear and not is_bull:
            tag = "🚨 重大利空快讯"
        else:
            tag = "📰 核心主线快讯"

        msg = (
            f"**{tag}** ({it['time'][11:]})\n"
            f"- 命中关键词：`{', '.join(hit_kws[:4])}`\n"
            f"- 快讯内容：{text[:260]}"
        )
        send_wechat(cfg, f"{tag} | {hit_kws[0]}", msg)


def check_intraday_alerts(cfg: dict, last_alert: dict, now: datetime.datetime, price_history: dict = None):
    """Minute-by-minute real-time trigger scanner with v4.1 rules."""
    cooldown = cfg.get("alert_cooldown_minutes", 15) * 60
    codes = (
        ["sh000001", "sz399006", "sh000688"]
        + [w["code"] for w in cfg.get("watchlist", [])]
        + [h["code"] for h in cfg.get("holdings", [])]
        + [o["code"] for o in cfg.get("pending_orders", [])]
    )
    quotes = fetch_realtime_quotes(list(dict.fromkeys(codes)))
    now_ts = time.time()

    if price_history is not None:
        check_surge_and_drop(cfg, quotes, price_history, last_alert, now_ts)

    def can_fire(key: str) -> bool:
        return (now_ts - last_alert.get(key, 0)) >= cooldown

    # 0. Pending limit order price-hit alerts
    for o in cfg.get("pending_orders", []):
        q = quotes.get(o["code"])
        if not q or q["price"] <= 0:
            continue
        p = q["price"]
        side = o.get("side", "buy")
        target_p = o["price"]
        hit = (side == "buy" and p <= target_p) or (side == "sell" and p >= target_p)
        if hit:
            k = f"order_{side}_{o['code']}_{target_p}"
            if can_fire(k):
                last_alert[k] = now_ts
                act = "买入挂单" if side == "buy" else "卖出挂单"
                msg = (
                    f"🔔 **挂单到价提醒：{o['name']}({o['code']})**\n"
                    f"- 现价 `{p:.3f}` ({q['chg_pct']:+.2f}%) 已触及你的 **{act}价 `{target_p}`**（{o['shares']} 股）！\n"
                    f"- 请立刻查看券商 APP 确认是否已成交，成交后告诉我更新云端持仓。"
                )
                send_wechat(cfg, f"🔔 挂单到价: {o['name']} {p:.3f}", msg)

    # 1. Holdings stop-loss / take-profit alerts
    for h in cfg.get("holdings", []):
        q = quotes.get(h["code"])
        if not q or q["price"] <= 0:
            continue
        p = q["price"]
        # Stop-loss check (BLOCKED during 9:30~9:45 per v4.0 rule!)
        if p <= h["stop_loss"] and not in_early_noise_window(now):
            k = f"stop_{h['code']}"
            if can_fire(k):
                last_alert[k] = now_ts
                msg = (
                    f"⚠️ **{h['name']}({h['code']})** 现价 `{p:.2f}` ({q['chg_pct']:+.2f}%) 已触及止损线 `{h['stop_loss']}`！\n"
                    f"- 均价 `{q['avg_price']:.2f}` | 量比 `{q['vol_ratio']:.2f}`\n"
                    f"- **v4.0 纪律**：若单日跌幅超 -7% 不在针尖市价割，等反抽均价或 14:45 尾盘确认后执行。"
                )
                send_wechat(cfg, f"⚠️ 止损预警: {h['name']} {p:.2f}", msg)
        # Take-profit check
        tp = h.get("take_profit")
        if tp and p >= tp:
            k = f"tp_{h['code']}"
            if can_fire(k):
                last_alert[k] = now_ts
                msg = (
                    f"🎯 **{h['name']}({h['code']})** 现价 `{p:.2f}` ({q['chg_pct']:+.2f}%) 已到达止盈目标 `{tp}`！\n"
                    f"- 若冲高滞涨或拐头跌破分时均价 `{q['avg_price']:.2f}`，可按计划高抛兑现或做反T。"
                )
                send_wechat(cfg, f"🎯 止盈触发: {h['name']} {p:.2f}", msg)

    # 2. Watchlist buy-zone alerts (only after 9:45)
    if not in_early_noise_window(now):
        for w in cfg.get("watchlist", []):
            q = quotes.get(w["code"])
            if not q or q["price"] <= 0:
                continue
            p = q["price"]
            if w["buy_low"] <= p <= w["buy_high"] and q["avg_price"] > 0 and p >= q["avg_price"]:
                k = f"buy_{w['code']}"
                if can_fire(k):
                    last_alert[k] = now_ts
                    msg = (
                        f"🟢 **低吸共振触发：{w['name']}({w['code']})**\n"
                        f"- 现价 `{p:.3f}` ({q['chg_pct']:+.2f}%) 位于计划低吸区 `{w['buy_low']}~{w['buy_high']}`\n"
                        f"- 已站稳分时均价 `{q['avg_price']:.3f}` | 量比 `{q['vol_ratio']:.2f}`\n"
                        f"- **建议动作**：可关注买入 `{w['suggest_shares']} 股`，预设防守止损 `{w['stop_loss']}`。"
                    )
                    send_wechat(cfg, f"🟢 买点信号: {w['name']} {p:.3f}", msg)

    # 3. Off-market STAR50 defense line alert (afternoon 14:30~14:55)
    hm = now.hour * 100 + now.minute
    if 1430 <= hm <= 1455:
        for anc in cfg.get("off_market_anchors", []):
            q = quotes.get(anc["code"])
            if q and 0 < q["price"] < anc["defense_line"]:
                k = f"anc_{anc['code']}"
                if can_fire(k):
                    last_alert[k] = now_ts
                    msg = f"⚠️ 场外锚 **{anc['name']}** 尾盘现报 `{q['price']:.2f}`，已跌破 `{anc['defense_line']}` 防线，请在 15:00 前评估是否减仓！"
                    send_wechat(cfg, f"⚠️ 科创50破位预警 {q['price']:.2f}", msg)


def run_cloud_once(cfg: dict):
    """Cloud mode for GitHub Actions: strictly silent outside A-share trading hours."""
    now = now_bj()
    hm = now.hour * 100 + now.minute

    # Strict market-hours gate: completely silent on weekends, lunch break, and after 15:18
    if not is_trading_day(now):
        log(f"[CLOUD] 周末休市 ({now.strftime('%Y-%m-%d %H:%M')})，静默退出。")
        return
    if hm < 915 or (1133 <= hm < 1300) or hm > 1518:
        log(f"[CLOUD] 非交易时段 ({now.strftime('%H:%M')})，静默退出，不打扰。")
        return

    # 7 fixed brief slots (non-overlapping 15-min windows so each slot pushes once)
    slot_label = None
    if 920 <= hm <= 934:
        slot_label = "盘前简报"
    elif 1000 <= hm <= 1014:
        slot_label = "早盘验收"
    elif 1040 <= hm <= 1054:
        slot_label = "上午盘中"
    elif 1118 <= hm <= 1132:
        slot_label = "午盘收盘前"
    elif 1320 <= hm <= 1339:
        slot_label = "午后开盘"
    elif 1420 <= hm <= 1439:
        slot_label = "尾盘决策"
    elif 1500 <= hm <= 1518:
        slot_label = "盘后复盘"

    if slot_label:
        title, md = build_v4_report(cfg, slot_label)
        log(f"[CLOUD] 发送定时简报: {slot_label}")
        send_wechat(cfg, title, md)
        if hm >= 1500:
            return

    if not in_trading_hours(now):
        log(f"[CLOUD] 当前北京时间 {now.strftime('%H:%M')} 非盘中交易时段，结束。")
        return

    # Continuous real-time watch for 19.5 minutes (30s polling) to achieve seamless 0-gap relay (Public repo = unlimited free minutes)
    log(f"[CLOUD] 开启 19.5 分钟无缝实时高频盯盘 + 快讯雷达 ({now.strftime('%H:%M')})...")
    end_ts = time.time() + 19 * 60 + 30
    last_alert = {}
    price_history = {}
    seen_news = set()
    news_tick = 0
    poll_sec = cfg.get("poll_interval_seconds", 30)

    while time.time() < end_ts:
        cur = now_bj()
        if not in_trading_hours(cur):
            break
        try:
            check_intraday_alerts(cfg, last_alert, cur, price_history)
            if news_tick % 4 == 0:  # Every ~2 minutes scan live news
                check_live_news_alerts(cfg, seen_news, cur)
            news_tick += 1
        except Exception as e:
            log(f"[CLOUD] 巡检异常: {e}")
        time.sleep(poll_sec)


def main():
    parser = argparse.ArgumentParser(description="A-Share AI Stock Watcher v4.1")
    parser.add_argument("--once", action="store_true", help="Run one v4.1 scan immediately and exit")
    parser.add_argument("--cloud", action="store_true", help="Cloud mode for GitHub Actions")
    args = parser.parse_args()

    cfg = load_config()
    if args.once:
        title, md = build_v4_report(cfg, "即时实盘体检")
        print("\n" + "=" * 50)
        print(title)
        print("=" * 50)
        print(md)
        print("=" * 50 + "\n")
        send_wechat(cfg, title, md)
        return

    if args.cloud:
        run_cloud_once(cfg)
        return

    log("AI 盯盘员 v4.1 已启动（30秒实时异动 + 重大快讯雷达 + 定时简报）...")
    sent_slots = set()
    last_alert = {}
    price_history = {}
    seen_news = set()
    news_tick = 0

    while True:
        try:
            now = now_bj()
            cfg = load_config()
            if is_trading_day(now):
                hm_str = now.strftime("%H:%M")
                today_slot_key = f"{now.strftime('%Y-%m-%d')}_{hm_str}"
                if hm_str in cfg.get("schedule_slots", []) and today_slot_key not in sent_slots:
                    sent_slots.add(today_slot_key)
                    slot_names = {
                        "09:26": "盘前简报",
                        "10:05": "早盘验收",
                        "13:35": "午盘巡检",
                        "14:35": "尾盘决策",
                        "15:05": "盘后复盘",
                    }
                    title, md = build_v4_report(cfg, slot_names.get(hm_str, hm_str))
                    log(f"触发定时节点: {hm_str}")
                    send_wechat(cfg, title, md)

                if in_trading_hours(now):
                    check_intraday_alerts(cfg, last_alert, now, price_history)
                    if news_tick % 4 == 0:
                        check_live_news_alerts(cfg, seen_news, now)
                    news_tick += 1

            time.sleep(cfg.get("poll_interval_seconds", 30))
        except KeyboardInterrupt:
            log("AI 盯盘员已手动停止。")
            sys.exit(0)
        except Exception as e:
            log(f"巡检异常（自动重试）: {e}")
            time.sleep(30)


if __name__ == "__main__":
    main()
