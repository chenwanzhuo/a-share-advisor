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


def build_v4_report(cfg: dict, slot_label: str = "实盘巡检") -> tuple[str, str]:
    now_str = now_bj().strftime("%Y-%m-%d %H:%M")
    idx_codes = ["sh000001", "sz399006", "sh000688"]
    watch_codes = [w["code"] for w in cfg.get("watchlist", [])]
    hold_codes = [h["code"] for h in cfg.get("holdings", [])]
    all_codes = list(dict.fromkeys(idx_codes + watch_codes + hold_codes))

    quotes = fetch_realtime_quotes(all_codes)
    lines = [f"### AI 盯盘员 v4.0 · {slot_label} ({now_str})", ""]

    # 1. Pre-market US overnight mapping
    if "09:26" in slot_label or "盘前" in slot_label:
        us = fetch_us_overnight()
        if us:
            lines.append("**一、隔夜外围映射**")
            for c, q in us.items():
                lines.append(f"- {q['name']}: `{q['price']:.2f}` ({q['chg_pct']:+.2f}%)")
            lines.append("")

    # 2. A-share indices
    lines.append("**大盘与量价风向**")
    for c in idx_codes:
        q = quotes.get(c)
        if not q:
            continue
        pos = "均价上" if q["avg_price"] and q["price"] >= q["avg_price"] else "均价下"
        lines.append(
            f"- **{q['name']}**: `{q['price']:.2f}` ({q['chg_pct']:+.2f}%) | 量比 `{q['vol_ratio']:.2f}` | {pos}"
        )
    lines.append("")

    # 3. Holdings check
    holdings = cfg.get("holdings", [])
    acct = cfg.get("account", {})
    lines.append(f"**持仓体检**（自由现金：`{acct.get('cash', 0):,.0f} 元`）")
    if not holdings:
        lines.append("- 当前 **空仓（100% 现金）**，等待主线高胜率买点。")
    else:
        for h in holdings:
            q = quotes.get(h["code"])
            if not q:
                continue
            pnl = (q["price"] - h["cost"]) * h["shares"]
            pnl_pct = (q["price"] / h["cost"] - 1) * 100
            kl = fetch_daily_klines(h["code"], 40)
            ind = calc_indicators(kl)
            lines.append(
                f"- **{h['name']}** {h['shares']}股 @ {h['cost']} → 现 `{q['price']:.2f}` ({pnl:+.0f}元 / {pnl_pct:+.2f}%) | 止损 `{h['stop_loss']}` | RSI6=`{ind.get('rsi6')}` | {ind.get('macd_state')}"
            )
    lines.append("")

    # 4. Watchlist v4.0 technical scan
    lines.append("**国产替代观察池 · 技术指标体检**")
    action_notes = []
    for w in cfg.get("watchlist", []):
        q = quotes.get(w["code"])
        if not q:
            continue
        kl = fetch_daily_klines(w["code"], 65)
        ind = calc_indicators(kl)
        p = q["price"]
        in_buy = w["buy_low"] <= p <= w["buy_high"]
        above_avg = q["avg_price"] > 0 and p >= q["avg_price"]
        tag = "【已进低吸区】" if in_buy else ("【高于买区】" if p > w["buy_high"] else "【跌破买区下沿】")
        lines.append(
            f"- **{w['name']}({w['code']})** 现 `{p:.3f}` ({q['chg_pct']:+.2f}%) {tag}\n"
            f"  - 均线: MA5=`{ind.get('ma5')}` MA10=`{ind.get('ma10')}` MA20=`{ind.get('ma20')}` (偏MA5 `{ind.get('bias_ma5'):+.1f}%`)\n"
            f"  - 动量: MACD `{ind.get('macd_state')}` | RSI6=`{ind.get('rsi6')}` | BOLL `[ {ind.get('boll_dn')} ~ {ind.get('boll_up')} ]`\n"
            f"  - 计划买区: `{w['buy_low']} ~ {w['buy_high']}` | 止损 `{w['stop_loss']}` | 分时: {'站上均价' if above_avg else '均价下方'}"
        )
        if in_buy and above_avg and (ind.get("rsi6", 50) < 75):
            action_notes.append(
                f"✅ **{w['name']}** 处于低吸区且站稳分时均价，可关注买入 {w['suggest_shares']} 股（止损 {w['stop_loss']}）。"
            )
        elif in_buy and not above_avg:
            action_notes.append(
                f"⏳ **{w['name']}** 已进低吸区但在分时均价下方，**不接飞刀**，等二次回踩不破低点且站上均价再买。"
            )

    lines.append("")
    lines.append("**v4.0 操作建议**")
    if action_notes:
        lines.extend(action_notes)
    else:
        lines.append("- 当前无满足「低吸区 + 分时企稳」共振的标的，**保持耐心，管住手不追高**。")

    # Off-market anchor check
    for anc in cfg.get("off_market_anchors", []):
        q = quotes.get(anc["code"])
        if q:
            status = "安全" if q["price"] >= anc["defense_line"] else "⚠️ 跌破防线！"
            lines.append(f"- 场外锚 **{anc['name']}**：现 `{q['price']:.2f}` vs 防线 `{anc['defense_line']}`（{status}）")

    title = f"AI盯盘员 | {slot_label} ({now_str[5:]})"
    return title, "\n".join(lines)


def check_intraday_alerts(cfg: dict, last_alert: dict, now: datetime.datetime):
    """Minute-by-minute real-time trigger scanner with v4.0 rules."""
    cooldown = cfg.get("alert_cooldown_minutes", 30) * 60
    codes = (
        ["sh000001", "sz399006", "sh000688"]
        + [w["code"] for w in cfg.get("watchlist", [])]
        + [h["code"] for h in cfg.get("holdings", [])]
    )
    quotes = fetch_realtime_quotes(list(dict.fromkeys(codes)))
    now_ts = time.time()

    def can_fire(key: str) -> bool:
        return (now_ts - last_alert.get(key, 0)) >= cooldown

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
    """Single-run mode for GitHub Actions (Beijing timezone aware)."""
    now = now_bj()
    hm = now.hour * 100 + now.minute
    is_manual = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

    slot_label = None
    if 920 <= hm <= 935:
        slot_label = "盘前简报"
    elif 1000 <= hm <= 1015:
        slot_label = "早盘验收"
    elif 1330 <= hm <= 1345:
        slot_label = "午盘巡检"
    elif 1430 <= hm <= 1445:
        slot_label = "尾盘决策"
    elif 1500 <= hm <= 1525:
        slot_label = "盘后复盘"
    elif is_manual:
        slot_label = "手动云端体检"

    if slot_label:
        title, md = build_v4_report(cfg, slot_label)
        log(f"[CLOUD] 发送定时简报: {slot_label}")
        send_wechat(cfg, title, md)
    elif in_trading_hours(now):
        log(f"[CLOUD] 盘中静默巡检触价异动 ({now.strftime('%H:%M')})...")
        check_intraday_alerts(cfg, {}, now)
    else:
        log(f"[CLOUD] 当前北京时间 {now.strftime('%H:%M')} 非交易时段，跳过。")


def main():
    parser = argparse.ArgumentParser(description="A-Share AI Stock Watcher v4.0")
    parser.add_argument("--once", action="store_true", help="Run one v4.0 scan immediately and exit")
    parser.add_argument("--cloud", action="store_true", help="Single-run cloud mode for GitHub Actions")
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

    log("AI 盯盘员 v4.0 已启动，交易日自动巡检 + 实时触价预警运行中...")
    sent_slots = set()
    last_alert = {}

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
                    check_intraday_alerts(cfg, last_alert, now)

            time.sleep(cfg.get("poll_interval_seconds", 60))
        except KeyboardInterrupt:
            log("AI 盯盘员已手动停止。")
            sys.exit(0)
        except Exception as e:
            log(f"巡检异常（自动重试）: {e}")
            time.sleep(30)


if __name__ == "__main__":
    main()
