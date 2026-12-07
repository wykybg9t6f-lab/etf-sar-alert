"""41 只 ETF 的小时线 / 5 分钟线 SAR 信号提醒。

双路行情（新浪 + 腾讯）互校，东财作为备用线路；仅用已收盘 K 线判定，
方向翻转时通过 Bark 推送。状态写入 state.json，由 GitHub Actions 提交回仓库，
因此延迟运行也能补发、不会重复提醒。

用法：
    python etf_sar.py                # 正常扫描
    python etf_sar.py --force        # 忽略交易时段限制
    python etf_sar.py --dry-run      # 只打印，不推送、不写状态
    python etf_sar.py --test-push    # 发一条 Bark 测试
    python etf_sar.py --no-state     # 不更新状态（用于预演）
"""

import argparse
import json
import os
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import providers
from sar import sar_series

CST = timezone(timedelta(hours=8))
ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
STATE_PATH = os.path.join(ROOT, "state.json")


def log(msg=""):
    print(msg, flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return default


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def parse_hm(text):
    h, m = text.split(":")
    return int(h), int(m)


def in_session(now, cfg):
    """仅在 A 股开盘时段运行：周一至周五 09:30-11:30、13:00-15:00，
    仅收盘时段（最后一个 session）后保留 post_close_grace_minutes 用于处理收盘 K 线。"""
    if now.weekday() >= 5:
        return False
    cur = now.hour * 60 + now.minute + now.second / 60
    sessions = cfg.get("sessions") or [[cfg.get("session_start"), cfg.get("session_end")]]
    grace = cfg.get("post_close_grace_minutes", 0)
    # 仅对收盘最晚的时段应用盘后宽限，午休不宽限
    last_idx = max(
        range(len(sessions)),
        key=lambda i: parse_hm(sessions[i][1])[0] * 60 + parse_hm(sessions[i][1])[1],
    )
    for i, (s, e) in enumerate(sessions):
        sh, sm = parse_hm(s)
        eh, em = parse_hm(e)
        end = eh * 60 + em + (grace if i == last_idx else 0)
        if sh * 60 + sm <= cur <= end:
            return True
    return False


def bar_time(t):
    return datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=CST)


def closed_bars(bars, now, buffer_seconds):
    cutoff = now - timedelta(seconds=buffer_seconds)
    return [b for b in bars if bar_time(b["t"]) <= cutoff]


def bars_agree(bars_a, bars_b, abs_tol, rel_tol):
    """比较两路最近 3 根共同 K 线的 OHLC，并检查最后一根 K 线是否对齐。"""
    map_b = {b["t"]: b for b in bars_b}
    common = [b for b in bars_a if b["t"] in map_b]
    if len(common) < 3:
        return False, "共同K线不足3根"
    if abs(bar_time(common[-1]["t"]) - bar_time(bars_b[-1]["t"])) > timedelta(minutes=5):
        return False, f"最后一根K线不对齐({common[-1]['t'][11:]} vs {bars_b[-1]['t'][11:]})"
    worst = 0.0
    for ba in common[-3:]:
        bb = map_b[ba["t"]]
        for key in ("open", "high", "low", "close"):
            diff = abs(ba[key] - bb[key])
            limit = max(abs_tol, rel_tol * max(abs(ba[key]), abs(bb[key])))
            if diff > limit:
                return False, f"{key}偏差 {diff:.4f} > {limit:.4f} @ {ba['t'][11:]}"
            worst = max(worst, diff)
    return True, f"最大价差 {worst:.4f}"


def truncate(bars, last_t):
    return [b for b in bars if b["t"] <= last_t]


def push_bark(cfg, title, body, dry_run=False):
    bark = cfg["bark"]
    key = os.environ.get(bark.get("key_env") or "BARK_KEY") or bark.get("key") or ""
    if not key:
        log(f"[push] 缺少 Bark Key，跳过：{title}")
        return False
    url = (
        f"{bark['base_url'].rstrip('/')}/{key}/"
        f"{urllib.parse.quote(title, safe='')}/{urllib.parse.quote(body, safe='')}"
        f"?group={urllib.parse.quote(bark.get('group', 'ETF-SAR'))}"
        f"&sound={urllib.parse.quote(bark.get('sound', 'minuet'))}"
        f"&level={urllib.parse.quote(bark.get('level', 'timeSensitive'))}"
    )
    if dry_run:
        log(f"[push:dry] {title} | {body}")
        return True
    try:
        req = urllib.request.Request(url, headers={"User-Agent": providers.UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        if payload.get("code") == 200:
            log(f"[push] OK {title}")
            return True
        log(f"[push] 失败 {payload}")
    except Exception as exc:  # 网络异常不影响后续信号判定
        log(f"[push] 异常 {exc}")
    return False


def analyze_symbol(etf, period, cfg, provider_names, raw, now):
    """返回 (signal_dict 或 None, 说明文本)。"""
    symbol = etf["symbol"]
    fetched = raw.get((symbol, period), {})
    available = [p for p in provider_names if fetched.get(p)]
    if not available:
        return None, "无行情"

    seq = [p for p in provider_names if p in available]
    primary = seq[0]
    bars = fetched[primary]
    sources_used = [primary]
    note = ""

    if len(seq) >= 2:
        second = seq[1]
        ok, detail = bars_agree(
            bars, fetched[second],
            cfg["validation"]["abs_tolerance"], cfg["validation"]["rel_tolerance"],
        )
        if ok:
            sources_used.append(second)
            note = detail
            map2 = {b["t"]: b for b in fetched[second]}
            last_common = max(t for t in (b["t"] for b in bars) if t in map2)
            bars = truncate(bars, last_common)
            bars2 = truncate(fetched[second], last_common)
            sar1 = sar_series(bars, cfg["sar"]["step"], cfg["sar"]["max_af"])
            sar2 = sar_series(bars2, cfg["sar"]["step"], cfg["sar"]["max_af"])
            if not sar1 or not sar2:
                return None, "K线不足"
            if sar1[-1]["trend"] != sar2[-1]["trend"]:
                return None, f"双源SAR方向冲突({primary}:{sar1[-1]['trend']},{second}:{sar2[-1]['trend']})"
        else:
            # 主备不一致时尝试第三线路裁决
            picked = None
            if len(seq) >= 3:
                third = seq[2]
                ok3, _ = bars_agree(
                    bars, fetched[third],
                    cfg["validation"]["abs_tolerance"], cfg["validation"]["rel_tolerance"],
                )
                ok23, _ = bars_agree(
                    fetched[second], fetched[third],
                    cfg["validation"]["abs_tolerance"], cfg["validation"]["rel_tolerance"],
                )
                if ok3:
                    picked, bars, sources_used = primary, bars, [primary, third]
                elif ok23:
                    picked, bars, sources_used = second, fetched[second], [second, third]
            if not picked:
                return None, f"双源校验失败({primary}/{second}: {detail})"
            note = "第三线路裁决"
    else:
        note = "单源（备用线路缺失）"

    sar = sar_series(bars, cfg["sar"]["step"], cfg["sar"]["max_af"])
    if len(sar) < 60:
        return None, f"K线不足({len(sar)})"

    last = bars[-1]
    last_sar = sar[-1]
    return {
        "symbol": symbol,
        "name": etf["name"],
        "period": period,
        "bar": last["t"],
        "price": last["close"],
        "sar": last_sar["sar"],
        "trend": last_sar["trend"],
        "sources": sources_used,
        "note": note,
        "bars": bars,
        "sar_series": sar,
    }, "ok"


def collect_flips(sig, prev):
    """列出 prev.bar 之后发生的每一次方向反转，用于延迟补发。"""
    flips = []
    trend = prev["trend"]
    for i, s in enumerate(sig["sar_series"]):
        if s["t"] <= prev["bar"]:
            continue
        if s["trend"] != trend:
            flips.append((i, s))
            trend = s["trend"]
    return flips


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="忽略交易时段")
    parser.add_argument("--dry-run", action="store_true", help="只打印不推送")
    parser.add_argument("--no-state", action="store_true", help="不写状态文件")
    parser.add_argument("--test-push", action="store_true", help="发送 Bark 测试消息")
    parser.add_argument("--periods", default="", help="只跑指定周期，如 5 或 60，逗号分隔")
    args = parser.parse_args()

    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        log("config.json 读取失败")
        return 2

    if args.test_push:
        ok = push_bark(cfg, "ETF-SAR 通道测试", "如果你收到这条，Bark 推送链路正常。", dry_run=args.dry_run)
        return 0 if ok else 1

    now = datetime.now(CST)
    log(f"运行时间 {now:%Y-%m-%d %H:%M:%S} (Asia/Shanghai)")
    if not args.force and not in_session(now, cfg["schedule"]):
        log("非交易时段，跳过")
        return 0

    periods = [p.strip() for p in args.periods.split(",") if p.strip()] or cfg["periods"]
    fetch_cfg = cfg["fetch"]
    provider_cfg = sorted([p for p in cfg["providers"] if p.get("enabled", True)], key=lambda p: p.get("priority", 99))
    provider_names = [p["name"] for p in provider_cfg]

    # 备用线路先探测，避免 41 只标的反复超时
    active = []
    for name in provider_names:
        if name in ("sina", "tencent") or providers.probe(name, fetch_cfg):
            active.append(name)
        else:
            log(f"[provider] {name} 探测失败，本次跳过")
    if not active:
        log("所有行情线路不可用")
        return 1
    log(f"启用线路：{', '.join(active)}")

    state = load_json(STATE_PATH, {"version": 1, "signals": {}})
    signals = state.setdefault("signals", {})

    jobs = [(etf, period, name) for etf in cfg["etfs"] for period in periods for name in active]
    raw = {}

    def work(job):
        etf, period, name = job
        try:
            bars = providers.fetch(name, etf["symbol"], period, fetch_cfg["history_bars"], fetch_cfg)
            bars = closed_bars(bars, now, cfg["schedule"]["bar_close_buffer_seconds"])
            return (etf["symbol"], period, name), bars
        except Exception as exc:
            return (etf["symbol"], period, name), exc

    with ThreadPoolExecutor(max_workers=fetch_cfg["workers"]) as pool:
        results = list(pool.map(work, jobs))

    errors = []
    for (symbol, period, name), value in results:
        if isinstance(value, Exception):
            errors.append(f"{symbol}/{period}/{name}: {value}")
            continue
        raw.setdefault((symbol, period), {})[name] = value

    log(f"行情请求 {len(jobs)} 个，失败 {len(errors)} 个")
    for e in errors[:5]:
        log(f"  ! {e}")

    today = f"{now:%Y-%m-%d}"
    any_today = any(
        b["t"].startswith(today)
        for bars_map in raw.values()
        for bars in bars_map.values()
        for b in bars[-1:]
    )
    if not any_today:
        log("今天还没有行情数据（非交易日或尚未开盘），跳过")
        return 0

    alerts = []
    ok_count = 0
    for etf in cfg["etfs"]:
        for period in periods:
            sig, reason = analyze_symbol(etf, period, cfg, active, raw, now)
            if not sig:
                if reason not in ("无行情",):
                    log(f"[skip] {etf['symbol']} {period}m {reason}")
                continue
            ok_count += 1
            key = etf["symbol"]
            prev = signals.get(key, {}).get(period)
            if prev is None:
                signals.setdefault(key, {})[period] = {"trend": sig["trend"], "bar": sig["bar"]}
                log(f"[init] {etf['symbol']} {period}m 方向={'多' if sig['trend'] == 1 else '空'} @ {sig['bar']}")
                continue
            if prev["trend"] == sig["trend"]:
                signals[key][period] = {"trend": sig["trend"], "bar": sig["bar"]}
                continue

            flips = collect_flips(sig, prev)
            for idx, flip in flips[-3:]:
                flip_bar = sig["bars"][idx] if idx < len(sig["bars"]) else sig["bars"][-1]
                alerts.append(
                    {
                        "symbol": etf["symbol"],
                        "code": etf["symbol"][2:],
                        "name": etf["name"],
                        "period": period,
                        "trend": flip["trend"],
                        "bar": flip["t"],
                        "price": flip_bar["close"],
                        "sar": flip["sar"],
                        "latest": sig["bar"],
                        "lagged": flip["t"] != sig["bar"],
                        "sources": sig["sources"],
                    }
                )
            signals.setdefault(key, {})[period] = {"trend": sig["trend"], "bar": sig["bar"]}

    log(f"有效标的 {ok_count}/{len(cfg['etfs']) * len(periods)}，待推送信号 {len(alerts)}")

    for a in sorted(alerts, key=lambda x: (x["period"] != "60", x["symbol"])):
        period_cn = "小时线" if a["period"] == "60" else "5分钟"
        action = "买入" if a["trend"] == 1 else "卖出"
        title = f"ETF {period_cn} SAR {action}"
        src = "+".join(a["sources"])
        body = (
            f"{a['name']}({a['code']}) 现价 {a['price']:.3f}  "
            f"SAR {a['sar']:.4f}  K线 {a['bar'][11:16]}"
            f"  数据源 {src}"
        )
        if a["lagged"]:
            body += f"（补发，最新K线 {a['latest'][5:16]}）"
        if len(a["sources"]) < 2:
            body += " ⚠单源"
        push_bark(cfg, title, body, dry_run=args.dry_run)

    state["updated_at"] = f"{now:%Y-%m-%d %H:%M:%S}"
    if not args.no_state and not args.dry_run:
        save_state(state)
        log("状态已更新")
    return 0


if __name__ == "__main__":
    sys.exit(main())
